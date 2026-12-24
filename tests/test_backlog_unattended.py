"""Unattended backlog handling: what has to hold before nobody is watching.

Three things were measured to be in the way of the triage worker before this
file existed, and each has a test that fails without its fix:

  * its iteration budget was 30, and the three hand-driven triages used 45, 65
    and 76 — running out is silent and was recorded as a TERMINAL verdict;
  * it cut item bodies at 6,000 chars, and the next item on the board is
    12,279;
  * it ran with no session, so no Inner Voice and no transcript.

The fourth thing is not a bug but a gap: nothing turned a `confirmed` verdict
into a round. `autocode` does, behind every gate the loop enforces.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from scripts.automod import backlog as B, owed as O, state as S
from workers.sources import _common as C
from workers.sources import autocode as I
from workers.sources import autotriage as M



def _owed_kinds(item_id: int) -> list[str]:
    """The kinds of the item's owed entries (2026-09-27: what was the
    `needs-human` tag is now the `owed` list the owed-check job settles)."""
    path = next(iter(sorted(B.BACKLOG_DIR.glob(f"{item_id}-*.md"))))
    return [e["kind"] for e in O.entries_of(B._split_frontmatter(path.read_text())[0])]

def write_item(d: Path, item_id, *, status="draft", days_old=100, body="Do the thing.",
               name="A thing", priority="medium", board="lloyd") -> Path:
    created = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
    fm = {"status": status, "priority": priority, "created": created,
          "board": board, "tags": ["backlog"]}
    path = d / f"{item_id}-{name.lower().replace(' ', '-')}.md"
    path.write_text(f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n# {name}\n\n{body}\n",
                    encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    # `new_worker_session` writes through `sessions_io.create_session`
    # now, and conftest's `_isolate_background_records` already points
    # that at a scratch dir for every test.
    return d


class _Item:
    def __init__(self, payload=None):
        self.payload = payload or {}


def _fake_turn(text, *, stop_reason="stop", num_turns=12):
    async def fake(prompt, **kw):
        fake.calls.append({"prompt": prompt, **kw})
        return {"text": text, "session_id": "sess_fake", "stop_reason": stop_reason,
                "num_turns": num_turns, "errors": []}
    fake.calls = []
    return fake


VERDICT_OK = ("...analysis...\n\nVERDICT: stale\nCHECK: grep -n foo\n"
              "EVIDENCE: it moved.\nACCEPTANCE: -\n")


# ===========================================================================
# The budget: running out is not a conclusion
# ===========================================================================

def test_running_out_of_budget_is_recorded_as_incomplete_not_unverifiable(isolated, monkeypatch):
    """`unverifiable` is terminal. Budget exhaustion used to be recorded as
    it, so the hardest items were retired for good on first contact."""
    write_item(isolated, 7)
    fake = _fake_turn("still thinking about it", stop_reason="max_turns", num_turns=90)
    monkeypatch.setattr(C, "run_prompt_in_session", fake)

    out = asyncio.run(M.execute(_Item({"max_turns": 90})))

    assert out["verdict"] == B.INCOMPLETE
    assert out["status"] == "skipped"
    events = S.read_events(path=S.LEDGER_PATH)
    assert events[-1]["verdict"] == B.INCOMPLETE and events[-1]["attempt"] == 1
    # ...and it is NOT terminal: the item is still a candidate.
    assert B.select_candidate(S.LEDGER_PATH).id == 7
    assert B.triaged_ids(S.LEDGER_PATH) == {}


def test_a_second_exhaustion_retires_it_and_says_why(isolated, monkeypatch):
    write_item(isolated, 7)
    S.append_event({"event": "backlog_triage", "item_id": 7, "verdict": B.INCOMPLETE,
                    "attempt": 1}, path=S.LEDGER_PATH)
    fake = _fake_turn("still thinking", stop_reason="max_turns")
    monkeypatch.setattr(C, "run_prompt_in_session", fake)

    out = asyncio.run(M.execute(_Item({"max_turns": 90})))

    assert out["verdict"] == "unverifiable"
    last = S.read_events(path=S.LEDGER_PATH)[-1]
    assert "ran out of iteration budget" in last["evidence"]
    assert "2 consecutive attempts" in last["evidence"]
    assert "sess_fake" in last["evidence"], "the transcript must be named"
    assert B.select_candidate(S.LEDGER_PATH) is None


def _fake_turns(*session_ids, stop_reason="stop", text="I dunno"):
    """Turns with DISTINCT session ids, so a test can tell which turn wrote what.

    `_fake_turn` reuses one id; the bound in #2394 has to name both offenders,
    which is only checkable if the two turns are distinguishable.
    """
    ids = iter(session_ids)

    async def fake(prompt, **kw):
        return {"text": text, "session_id": next(ids), "stop_reason": stop_reason,
                "num_turns": 12, "errors": []}
    return fake


def test_a_non_budget_turn_with_no_verdict_block_is_a_missing_measurement(
        isolated, monkeypatch):
    """#2394 clause 1, re-authored from the node that pinned the old behaviour.

    `test_no_verdict_for_a_reason_other_than_budget_is_terminal` asserted that a
    turn ending `stop` with no block was TERMINAL `unverifiable`. That assertion
    was the bug: nothing rendered that verdict — the finalizer wrote the absence
    of output as a judgement, `triaged_ids` read it as a triaged-out ruling, and
    #2378 has been unreachable ever since, too "triaged" to re-triage and
    triaged-out for promotion. The row is now a non-terminal missing
    measurement, and the item is still the candidate it was before the turn.
    """
    write_item(isolated, 7)
    monkeypatch.setattr(C, "run_prompt_in_session",
                        _fake_turns("sess_a", stop_reason="stop"))

    out = asyncio.run(M.execute(_Item()))

    assert out["verdict"] == B.NO_MEASUREMENT
    assert out["status"] == "skipped", "an instrument failure is not a completed triage"
    row = S.read_events(path=S.LEDGER_PATH)[-1]
    assert row["verdict"] == B.NO_MEASUREMENT
    assert row["verdict_source"] == B.NO_MEASUREMENT_SOURCE
    assert "NOT A VERDICT" in row["evidence"] and "no parseable verdict block" in row["evidence"]
    # NOT terminal: the item is still triageable and still promotable.
    assert B.triaged_ids(S.LEDGER_PATH) == {}
    cand = B.select_candidate(S.LEDGER_PATH)
    assert cand is not None, \
        "a missing measurement must not retire the item it never graded"
    assert cand.id == 7


def test_a_second_consecutive_missing_measurement_is_terminal_and_names_both_turns(
        isolated, monkeypatch):
    """#2394 clause 3: the retry is bounded, and the held-out row is auditable.

    One retry, then the item is held out — a permanently broken item must not
    re-burn a triage turn every pass. `verdict_source` on this row is `retry_cap`
    and NOT `none`, because `triaged_ids` ignores `none`: a cap the reader also
    ignored would be a bound that bound nothing.
    """
    write_item(isolated, 7)
    monkeypatch.setattr(C, "run_prompt_in_session",
                        _fake_turns("sess_first", "sess_second", stop_reason="stop"))

    first = asyncio.run(M.execute(_Item()))
    assert first["status"] == "skipped" and first["verdict"] == B.NO_MEASUREMENT

    second = asyncio.run(M.execute(_Item()))
    assert second["verdict"] == "unverifiable"
    assert second["status"] == "success", "the second one IS a decision, and it is terminal"
    row = S.read_events(path=S.LEDGER_PATH)[-1]
    assert row["verdict_source"] == B.NO_MEASUREMENT_CAP_SOURCE
    for sid in ("sess_first", "sess_second"):
        assert sid in row["evidence"], f"both turns must be named, {sid} missing"
    assert "no parseable verdict block" in row["evidence"], "and what is missing"
    assert B.triaged_ids(S.LEDGER_PATH) == {7: "unverifiable"}
    assert B.select_candidate(S.LEDGER_PATH) is None


def test_a_verdict_a_model_actually_rendered_is_still_terminal(isolated):
    """#2394 clause 4: the fix ignores `verdict_source: "none"` and nothing else.

    A genuine `unverifiable` — one the model rendered, source `structured` or
    `regex` — still parks the item at draft with the same reason, and still costs
    it candidacy. Loosening the missing measurement must not loosen the real
    judgement it sits beside.
    """
    write_item(isolated, 7)
    S.append_event({"event": "backlog_triage", "item_id": 7,
                    "verdict": "unverifiable", "check": "",
                    "verdict_source": "structured"}, path=S.LEDGER_PATH)
    assert B.triaged_ids(S.LEDGER_PATH) == {7: "unverifiable"}
    assert B.select_candidate(S.LEDGER_PATH) is None
    assert B.desired_statuses(S.LEDGER_PATH)[7][1] == \
        "triaged unverifiable; not for the unattended loop"

    S.append_event({"event": "backlog_triage", "item_id": 8,
                    "verdict": "not_code", "check": "",
                    "verdict_source": "regex"}, path=S.LEDGER_PATH)
    write_item(isolated, 8)
    assert B.triaged_ids(S.LEDGER_PATH)[8] == "not_code", \
        "a regex-parsed verdict is as real as a structured one"


def test_the_first_missing_measurement_is_not_reported_as_a_successful_triage(
        isolated, monkeypatch):
    """#2394 clause 5: the worker's own result stops claiming success.

    `status: "success"` on a turn that answered nothing is how this went unseen:
    the queue recorded a completed triage, the ledger recorded a verdict, and
    only the item's route was silently dead. The session id is on the result
    because that transcript is the only surviving evidence of what the turn did.
    """
    write_item(isolated, 7)
    monkeypatch.setattr(C, "run_prompt_in_session",
                        _fake_turns("sess_novers", stop_reason="stop"))

    out = asyncio.run(M.execute(_Item()))

    assert out["status"] != "success"
    assert out["session_id"] == "sess_novers"
    assert "sess_novers" in out["summary"]
    assert "NOT A VERDICT" in out["summary"]


def test_the_budget_travels_in_the_payload(isolated, monkeypatch):
    """Config as it was when queued, not as it is when run."""
    write_item(isolated, 7)
    fake = _fake_turn(VERDICT_OK)
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    asyncio.run(M.execute(_Item({"max_turns": 77})))
    assert fake.calls[0]["max_turns"] == 77


def test_the_default_budget_covers_what_the_hand_driven_runs_needed():
    """45, 65 and 76 iterations. The worker had 30."""
    assert M.DEFAULT_MAX_TURNS >= 76
    cfg = yaml.safe_load((Path(M.__file__).resolve().parent.parent.parent / "config.yaml").read_text())
    assert cfg["workers"]["sources"]["autotriage"]["max_turns"] >= 76
    assert cfg["workers"]["sources"]["autotriage"]["max_duration_seconds"] >= 1800


# ===========================================================================
# The body cut
# ===========================================================================

def test_the_body_cap_keeps_the_oldest_items_intact(isolated, monkeypatch):
    """The next item on the board was 12,279 chars against a 6,000 cut."""
    long_body = "x" * 12_279
    write_item(isolated, 7, body=long_body)
    fake = _fake_turn(VERDICT_OK)
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    asyncio.run(M.execute(_Item()))
    assert long_body in fake.calls[0]["prompt"]
    assert M.DEFAULT_BODY_CHARS >= 21_300, "the largest item on the board"


# ===========================================================================
# The session
# ===========================================================================

def test_triage_runs_in_a_real_session_with_inner_voice(isolated, monkeypatch):
    write_item(isolated, 7)
    fake = _fake_turn(VERDICT_OK)
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    out = asyncio.run(M.execute(_Item()))
    assert fake.calls[0]["source"] == M.NAME
    assert "#7" in fake.calls[0]["title"]
    # The session is how a human finds the transcript later.
    assert out["session_id"] == "sess_fake"
    assert S.read_events(path=S.LEDGER_PATH)[-1]["session_id"] == "sess_fake"


def test_a_worker_session_file_is_inner_voice_enabled_and_recognisable(isolated):
    import app.sessions_io as sio
    sid = C.new_worker_session(title="backlog triage #7", source="autotriage")
    data = json.loads((sio.SESSIONS_DIR / f"{sid}.json").read_text())
    assert data["inner_voice"] is True
    assert data["inner_voice_evaluate_user_turns"] is True
    assert data["platform"] == "worker" and data["source"] == "autotriage"
    # The id carries the source's name (hyphens dropped), so it is
    # recognisable in the session list next to timestamp-named chat sessions.
    assert "autotriage".replace("-", "")[:8] in sid
    # Local time, like every chat session id — the id is a label a human
    # reads, and two conventions in one directory listing is the one thing it
    # must not be. It used to be minted in UTC here and nowhere else.
    assert sid.startswith(datetime.now().strftime("%Y%m%d"))
    # Four parts: what `is_background_session_name` reads without opening the
    # file, and what keeps a listing bounded at ~240 background sessions a day.
    assert sio.is_background_session_name(sid)


def test_a_landing_in_progress_skips_the_run_without_recording_it(isolated, monkeypatch):
    write_item(isolated, 7)

    async def draining(prompt, **kw):
        raise C.DrainActive("Lloyd is landing a code update")
    monkeypatch.setattr(C, "run_prompt_in_session", draining)

    out = asyncio.run(M.execute(_Item()))
    assert out["status"] == "skipped"
    assert S.read_events(path=S.LEDGER_PATH) == [], "a skipped run is not a triage"
    assert B.select_candidate(S.LEDGER_PATH).id == 7


def test_the_sse_parser_carries_the_event_name_across_lines():
    """The first async reader re-parsed each line alone and read every event
    as `message`, so `done` was never seen and the turn never ended."""
    events = list(C._sse_events([
        "event: tool_start\n", 'data: {"name": "Bash"}\n', "\n",
        'data: {"type": "done", "stop_reason": "max_turns", "response": "x"}\n',
    ]))
    assert [e for e, _ in events] == ["tool_start", "done"]
    assert events[1][1]["stop_reason"] == "max_turns"


def test_the_prompt_teaches_what_the_hand_driven_triages_learned():
    for phrase in ("own numbers against the live system", "git log -S",
                   "any traffic", "name the metric", "newer item", "verdict per claim"):
        assert phrase in M.PROMPT, phrase


# ===========================================================================
# Counting a surface's traffic (#940)
#
# The triage prompt told the triager to "Grep `sessions/*.json` for the tool it
# improves", and that grep counts the tool-definition echo and every sentence
# naming the tool, not calls: `mc_navigate` is named in 150 transcripts and has
# never been called, while `http_fetch` has 807 calls. The fix is a note in the
# vault fixing the method (a tree outside this repo) plus a bullet that points at
# it, so these tests cover both halves and the seam between them.
# ===========================================================================

TRAFFIC_NOTE_REL = "knowledge/software/session-tool-traffic-counting.md"


def _note_text() -> str:
    """The note's text, read from the live vault — no skip when it is absent.

    `app.paths.VAULT_ROOT` is `Path.home() / "obsidian"`, so every worktree and
    every candidate tree reads the same live vault; a missing note is a real
    regression, not an artefact of where the test ran. `test_automod_doc_claims`
    guards a vault skill the same way, and
    `test_the_note_guards_cannot_go_quiet_when_the_note_is_absent` proves this
    helper cannot pass on an empty tree.
    """
    from app.paths import VAULT_ROOT

    note = VAULT_ROOT / TRAFFIC_NOTE_REL
    assert note.is_file(), f"#940's subject is absent: {note} does not exist"
    return note.read_text(encoding="utf-8")


def _wrap(text: str) -> str:
    """Reflow only: markdown and backslashes kept, line wraps collapsed.

    The note is hand-wrapped and the prompt is backslash-wrapped, so a pin written
    against raw text would break on a reflow that changed no claim. A wrapped
    sentence and an absent sentence are different findings.
    """
    return re.sub(r"\s+", " ", text)


def _flow(text: str) -> str:
    """`_wrap`, lowercased, with markdown sigils and shell escapes stripped.

    Emphasis markers and backslashes go, globs stay. The invocation shape is
    written two ways in a shell command — `\\"name\\": \\"$t\\"` inside double
    quotes, `'"name": "$t"'` inside single ones — and a pin that matched only one
    spelling would pass on a note that dropped the other, so `**` becomes a space
    and the double-quoted form is un-escaped until both land on one string. A bare
    `*` survives, because it is also the glob in `*.json` and that is part of every
    command being pinned here.
    """
    text = text.replace("#", " ").replace("**", " ").replace("`", " ")
    text = text.replace("\\", "").replace('""', '"')
    return _wrap(text).lower()


def _traffic_bullet(prompt: str) -> str:
    """The one traffic bullet of a triage prompt, up to the next bullet."""
    assert "Ask whether the surface" in prompt, "the traffic bullet is gone"
    rest = prompt[prompt.index("Ask whether the surface"):]
    end = rest.find("\n- ")
    return rest[:end] if end >= 0 else rest


def test_the_traffic_note_fixes_the_method_in_both_error_directions():
    """Clause 1: the valid command and the two invalid ones, verbatim and
    labelled, beside a dated table pairing the two counts."""
    note = _note_text()
    flowed, wrapped = _flow(note), _wrap(note)
    assert 'grep -oh "name": "$t" *.json | wc -l' in flowed, "the valid command is absent"
    assert 'grep -l "$t" *.json *.tool-results | wc -l' in flowed, \
        "the invalid presence command is absent"
    assert 'grep -oh "name":"$t" *.json | wc -l' in flowed, \
        "the invalid no-space command is absent"
    assert "valid — invocation shape" in flowed, "the valid pattern is not labelled valid"
    assert flowed.count("invalid") >= 2, "both invalid patterns must be labelled invalid"
    assert "plain-string presence" in flowed and "no-space" in flowed

    assert "2026-09-17" in note, "the dated table has no date"
    for tool, plain, calls in (("mc_navigate", "105", "0"),
                               ("browser_evaluate", "212", "12"),
                               ("http_fetch", "—", "611")):
        assert re.search(rf"\|\s*`{tool}`\s*\|\s*{plain}\s*\|\s*\*\*{calls}\*\*\s*\|", wrapped), \
            f"the 2026-09-17 row for {tool} is not the pair 940 recorded"


def test_the_traffic_note_validates_the_grep_against_an_independent_parse():
    """Clause 2: the invocation pattern is written down as the text form of the
    structured field, with both figures — the parse and the grep — recorded."""
    wrapped = _wrap(_note_text())
    assert "messages[].tool_calls[].function.name" in wrapped
    assert "136,134" in wrapped, "the 2026-09-22 parse total is not recorded"
    assert "72,486" in wrapped, "the 2026-09-17 parse total is not recorded"
    for tool, n in (("http_fetch", "807"), ("backlog_write_task", "2,819"),
                    ("mc_navigate", "0")):
        assert re.search(rf"`{tool}`\s*\*\*{n}\*\*\s+vs(?:\s+grep)?\s*\*\*{n}\*\*", wrapped), \
            f"{tool}: the parse and grep figures are not both written down"


def test_the_traffic_note_records_both_false_zeros_and_the_definition_echo():
    """Clause 3: the zero that comes from the no-space pattern, the non-zero that
    comes from presence, and a line of what the echo actually looks like."""
    note = _note_text()
    flowed, wrapped = _flow(note), _wrap(note)
    assert 'grep -oh \'"name":"browser_evaluate"\' *.json | wc -l' in flowed, \
        "the no-space false-zero command is absent"
    assert "611" in flowed, "the no-space zero is not paired with a busy tool"
    assert 'grep -l "mc_navigate" *.json *.tool-results' in flowed, \
        "the presence-counting command is absent"
    assert "150" in flowed, "the presence count for a tool with zero calls is not recorded"
    assert 'tool(name=\\"browser_navigate\\"' in wrapped.lower(), \
        "no definition-echo sample line"
    assert "descript" in flowed, "the echo sample is not identified as the definition repr"


def test_the_traffic_note_binds_the_rule_on_both_triage_consumers():
    """Clause 4: the rule is imperative, carries its probe date, and names the two
    places the traffic tie-breaker actually runs."""
    flowed = _flow(_note_text())
    assert "must cite an invocation-shape count" in flowed, "the rule is not imperative"
    assert "never cite a plain-string count" in flowed, "the forbidden pattern is not named"
    assert "probe date" in flowed, "the rule does not bind the date to the count"
    assert "backlog-premise-triage" in flowed, "the triage skill is not named as a consumer"
    assert "autotriage" in flowed, "the unattended triage prompt is not named as a consumer"


def test_the_traffic_bullet_counts_calls_not_mentions():
    """Clause 5: the bullet keeps the phrase its sibling test pins, prescribes the
    invocation-shape count, cites the note, and drops the contaminated grep —
    whose closing sentence is the assertion that fails before this change."""
    bullet = _traffic_bullet(M.PROMPT)
    assert "any traffic" in bullet, "the pinned phrase left the bullet"
    assert '"name": "' in bullet, "the bullet does not prescribe the invocation shape"
    assert TRAFFIC_NOTE_REL in bullet, "the bullet does not cite the note"
    assert "for the tool it improves" not in bullet, \
        "the bullet still tells the triager to grep sessions/*.json for the bare name"
    assert "stale" in bullet and "zero" in bullet, "the tie-breaker itself was dropped"


def test_the_prompt_and_the_note_prescribe_one_counting_method():
    """The seam: the prompt lives in this repo, the note lives in the live vault,
    and a bullet that cites a path which does not resolve, or prescribes a
    different pattern than the one the note fixes, is the gap 940 exists to close."""
    note = _note_text()
    bullet = _traffic_bullet(M.PROMPT)
    assert TRAFFIC_NOTE_REL in bullet
    assert "\"name\": \"" in _wrap(note) and "\"name\": \"" in bullet, \
        "the prompt and the note name different counting patterns"


def test_the_note_guards_cannot_go_quiet_when_the_note_is_absent(tmp_path, monkeypatch):
    """A guard that passes while its subject is missing guards nothing — these
    tests read a tree outside the gated repo, so the absent-file path is asserted
    to raise rather than to be silently skipped."""
    import app.paths as P

    monkeypatch.setattr(P, "VAULT_ROOT", tmp_path)
    with pytest.raises(AssertionError):
        _note_text()


# ===========================================================================
# The stream endpoint's budget
# ===========================================================================

def test_the_turn_budget_is_per_request_and_bounded(monkeypatch):
    from app.routers import messages as R
    monkeypatch.setattr(R, "CONFIG", {"agent": {"max_turns": 60, "max_turns_ceiling": 120}})
    assert R._turn_budget({}) == 60
    assert R._turn_budget({"max_turns": 90}) == 90
    assert R._turn_budget({"max_turns": 500}) == 120, "a tailnet client cannot ask for unbounded"
    assert R._turn_budget({"max_turns": "junk"}) == 60
    assert R._turn_budget({"max_turns": -3}) == 60


# ===========================================================================
# confirmed -> a round
# ===========================================================================

def _confirm(item_id, acceptance="the check no longer reproduces", ts=None):
    S.append_event({"event": "backlog_triage", "item_id": item_id, "verdict": "confirmed",
                    "check": "grep -n x", "evidence": "still there",
                    "acceptance": acceptance}, path=S.LEDGER_PATH)
    # What `record_verdict` does on `confirmed` now: into the implement pool.
    B.set_status(item_id, "up_next", "test: confirmed")


def test_only_confirmed_items_with_an_acceptance_check_are_implementable(isolated):
    write_item(isolated, 1, days_old=50)
    write_item(isolated, 2, days_old=40)
    write_item(isolated, 3, days_old=30)
    _confirm(1, acceptance="-")            # confirmed, but no contract
    _confirm(2)                            # ready
    S.append_event({"event": "backlog_triage", "item_id": 3, "verdict": "stale"},
                   path=S.LEDGER_PATH)
    item, ev = B.select_confirmed(S.LEDGER_PATH)
    assert item.id == 2
    assert ev["acceptance"] == "the check no longer reproduces"


def test_a_placeholder_acceptance_is_no_contract(isolated):
    """#229 was recorded with acceptance `->`: the model copied the prompt
    template's own `else: ->`. The old guard's `.strip("-")` left `>`, which
    is truthy, so a `confirmed` written the same way would have handed the
    implementer `>` as its contract."""
    for value in ("->", ">", "<none>", "none", "N/A", "(none)", "\u2014", "", None):
        assert B.acceptance_text(value) == "", repr(value)
    assert B.acceptance_text("  pytest  tests/test_x.py   passes ") == "pytest tests/test_x.py passes"
    write_item(isolated, 1, days_old=50)
    _confirm(1, acceptance="->")
    assert B.select_confirmed(S.LEDGER_PATH) is None


def test_parse_verdict_never_records_a_placeholder_acceptance():
    from workers.sources import autotriage as _M
    text = "prose\nVERDICT: stale\nCHECK: ls\nEVIDENCE: gone\nACCEPTANCE: ->\n"
    assert _M.parse_verdict(text)["acceptance"] == ""
    assert "else: ->" not in _M.PROMPT, "the template taught the placeholder"
    assert "otherwise the word none" in _M.PROMPT


def test_one_attempt_per_item_unattended(isolated):
    write_item(isolated, 2)
    _confirm(2)
    S.append_event({"event": "backlog_implement", "item_id": 2, "phase": "started"},
                   path=S.LEDGER_PATH)
    assert B.select_confirmed(S.LEDGER_PATH) is None, "a second attempt is a human's call"


def test_a_closed_item_is_never_implemented(isolated):
    write_item(isolated, 2, status="done")
    _confirm(2)
    assert B.select_confirmed(S.LEDGER_PATH) is None


@pytest.mark.parametrize("block, why", [
    (dict(enabled=False), "automod.enabled is false"),
    (dict(halted=True), "halted"),
    (dict(broken=True), "BROKEN"),
    (dict(current={"commit": "c" * 40, "state": "observing"}), "under observation"),
    # With the chamber on, `observing` no longer stops it; `landing` still does.
    (dict(current={"commit": "c" * 40, "state": "landing"}, chamber=True), "under observation"),
    (dict(current={"commit": "c" * 40, "state": "observing"}, chamber=True,
          request={"trigger": "errors"}), "rollback request is pending"),
    (dict(request={"trigger": "manual"}), "rollback request is pending"),
    # Under the loop's own root: a registration anywhere else is a stray a
    # model or a human left behind, and since 2026-09-13 it is logged, not
    # counted (/tmp/wt484 blocked the loop for eleven hours).
    (dict(worktrees=["/live", str(Path.home() / "lloyd-work" / "SM_20260913_101500" / "home" / "lloyd")]),
     "round is already open"),
])
def test_every_gate_the_loop_enforces_stops_the_implementer(monkeypatch, block, why):
    """Checked BEFORE spending an agent turn, and again at run time."""
    from scripts.automod import worktree as W
    monkeypatch.setattr(S, "is_enabled", lambda repo=None: block.get("enabled", True))
    monkeypatch.setattr(S, "is_halted", lambda: block.get("halted", False))
    monkeypatch.setattr(S, "is_broken", lambda: block.get("broken", False))
    monkeypatch.setattr(S, "read_current", lambda: block.get("current"))
    monkeypatch.setattr(S, "read_rollback_request", lambda: block.get("request"))
    monkeypatch.setattr(S, "chamber_enabled", lambda repo=None: block.get("chamber", False))
    monkeypatch.setattr(W, "prune_orphans", lambda repo=None: block.get("worktrees", ["/live"]))
    free, reason = I._loop_is_free(1)   # depth 1: config.yaml may say more
    assert free is False and why in reason


@pytest.mark.parametrize("chamber, state, free", [
    (False, "observing", False),   # the window holds the loop closed, as before
    (True, "observing", True),     # the chamber: only `land` needs the window
    (True, "landing", False),      # the backend is about to restart under it
    (True, "rolling_back", False), # anything but observing still stops it
])
def test_the_chamber_frees_the_loop_while_a_promotion_is_observed(monkeypatch, chamber, state, free):
    from scripts.automod import worktree as W
    monkeypatch.setattr(S, "is_enabled", lambda repo=None: True)
    monkeypatch.setattr(S, "is_halted", lambda: False)
    monkeypatch.setattr(S, "is_broken", lambda: False)
    monkeypatch.setattr(S, "read_current", lambda: {"commit": "c" * 40, "state": state})
    monkeypatch.setattr(S, "read_rollback_request", lambda: None)
    monkeypatch.setattr(S, "chamber_enabled", lambda repo=None: chamber)
    monkeypatch.setattr(W, "prune_orphans", lambda repo=None: ["/live"])
    assert I._loop_is_free()[0] is free
    if free:
        # ...and a pending rollback or an open round still refuse it.
        monkeypatch.setattr(S, "read_rollback_request", lambda: {"trigger": "errors"})
        assert I._loop_is_free() == (False, "a rollback request is pending")


def test_a_free_loop_is_free(monkeypatch):
    from scripts.automod import worktree as W
    monkeypatch.setattr(S, "is_enabled", lambda repo=None: True)
    monkeypatch.setattr(S, "is_halted", lambda: False)
    monkeypatch.setattr(S, "is_broken", lambda: False)
    monkeypatch.setattr(S, "read_current", lambda: None)
    monkeypatch.setattr(S, "read_rollback_request", lambda: None)
    monkeypatch.setattr(W, "prune_orphans", lambda repo=None: ["/live"])
    assert I._loop_is_free() == (True, "free")


def _housekeeping_counter(monkeypatch):
    """`board` counts housekeeping runs by one of its board walks; `reap`
    counts the reaper, which since 2026-09-18 ALSO runs alone on every held
    look — it reads the ledger's tail, not the board."""
    calls = {"reap": 0, "board": 0}
    def reap(now=None, **kw):
        calls["reap"] += 1
        return []
    def close(*a, **k):
        calls["board"] += 1
        return []
    monkeypatch.setattr(I, "reap_abandoned_rounds", reap)
    monkeypatch.setattr(B, "close_settled_items", close)
    monkeypatch.setattr(B, "unfold_spent_umbrellas", lambda *a, **k: [])
    monkeypatch.setattr(B, "reconcile_statuses", lambda *a, **k: [])
    monkeypatch.setattr(B, "expire_stale_spawns", lambda *a, **k: [])
    return calls


def test_a_busy_loop_declines_and_housekeeping_keeps_its_own_clock(isolated, monkeypatch, tmp_path):
    """A declined poll is retried in `retry_seconds` by the pool, so the four
    board passes cannot ride that clock too — they would walk the whole board
    every minute a round is under observation."""
    from workers.queue import WorkQueue
    from workers.sources import DECLINED
    q = WorkQueue(tmp_path / "workers.db")
    calls = _housekeeping_counter(monkeypatch)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (False, "promotion abc is under observation"))
    cfg = {"interval_seconds": 900, "retry_seconds": 60}
    assert asyncio.run(I.enqueue_if_due(q, cfg)) == DECLINED
    assert asyncio.run(I.enqueue_if_due(q, cfg)) == DECLINED
    assert calls["board"] == 1, "housekeeping ran on the retry clock"
    # The reaper alone does ride the retry clock while the loop is held: once
    # with housekeeping, once per held look. A round whose gate finished after
    # its turn did used to wait a whole interval to be landed or closed.
    assert calls["reap"] == 3
    # Once its own interval has passed, housekeeping runs again.
    stamp = datetime.fromisoformat(q.wm_get(I.NAME, I.HOUSEKEEPING_KEY))
    q.wm_set(I.NAME, I.HOUSEKEEPING_KEY, (stamp - timedelta(seconds=901)).isoformat())
    asyncio.run(I.enqueue_if_due(q, cfg))
    assert calls["board"] == 2


def test_a_free_loop_enqueues_and_says_nothing_special(isolated, monkeypatch, tmp_path):
    from workers.queue import WorkQueue
    q = WorkQueue(tmp_path / "workers.db")
    _housekeeping_counter(monkeypatch)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, "free"))
    write_item(isolated, 2, status="up_next")
    _confirm(2)
    assert asyncio.run(I.enqueue_if_due(q, {"interval_seconds": 900})) is None
    assert q.get(1) is not None and q.get(1).source == I.NAME
    # Nothing confirmed IS a decline since 2026-09-27: triage confirms one
    # every few minutes while it has work, and a full interval here left a
    # fresh confirmation idle for up to 15 minutes. The retry cadence applies.
    from workers.sources import DECLINED
    q2 = WorkQueue(tmp_path / "w2.db")
    monkeypatch.setattr(B, "select_confirmed", lambda ledger: None)
    assert asyncio.run(I.enqueue_if_due(q2, {"interval_seconds": 900})) == DECLINED
    assert q2.get(1) is None, "nothing queued"


def test_a_free_loop_with_a_live_round_row_declines(isolated, monkeypatch, tmp_path):
    """The coalesce race. `automod_abort` removes the worktree, so the loop
    reads free, while the turn's queue row is still `running` through its
    finalizer. The enqueue coalesces; returning None stamped a full 900 s
    interval — 56 gaps, median 12.6 min, in the week to 2026-09-14."""
    from workers.queue import WorkQueue
    from workers.sources import DECLINED
    q = WorkQueue(tmp_path / "workers.db")
    _housekeeping_counter(monkeypatch)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, "free"))
    write_item(isolated, 2, status="up_next")
    _confirm(2)
    cfg = {"interval_seconds": 900, "retry_seconds": 60}
    assert asyncio.run(I.enqueue_if_due(q, cfg)) is None
    first = q.claim_next("worker-0")
    q.mark_running(first.id)
    assert asyncio.run(I.enqueue_if_due(q, cfg)) == DECLINED, "a coalesced enqueue is a decline"
    assert [i.id for i in q.list_items(source=I.NAME)] == [first.id], "and it queued nothing"
    q.mark_completed(first.id)
    assert asyncio.run(I.enqueue_if_due(q, cfg)) is None
    assert len(q.list_items(source=I.NAME)) == 2, "once the row completes, a new round is queued"


def test_the_implementer_hands_the_acceptance_check_over_as_the_contract(isolated, monkeypatch):
    write_item(isolated, 2, name="Fix the thing", body="It is broken.")
    _confirm(2, acceptance="grep finds zero hits for the old name")
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, "free"))
    fake = _fake_turn("Landed SM_1.")
    monkeypatch.setattr(C, "run_prompt_in_session", fake)

    out = asyncio.run(I.execute(_Item({"max_turns": 100})))

    prompt = fake.calls[0]["prompt"]
    assert "grep finds zero hits for the old name" in prompt
    assert "automod-change-own-code" in prompt
    # The procedure ("end your turn immediately" after landing) lives in
    # that skill since cut 4; the prompt says so rather than restating it.
    assert "this message is the contract, not the procedure" in " ".join(prompt.split())
    assert fake.calls[0]["max_turns"] == 100
    events = [e for e in S.read_events(path=S.LEDGER_PATH) if e["event"] == "backlog_implement"]
    assert [e["phase"] for e in events] == ["started", "finished"]
    assert events[-1]["session_id"] == "sess_fake"
    assert out["status"] == "success"


def test_the_attempt_is_recorded_before_the_turn_so_a_crash_cannot_retry_it(isolated, monkeypatch):
    write_item(isolated, 2)
    _confirm(2)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, "free"))

    async def explodes(prompt, **kw):
        raise RuntimeError("stream died")
    monkeypatch.setattr(C, "run_prompt_in_session", explodes)

    with pytest.raises(RuntimeError):
        asyncio.run(I.execute(_Item()))
    assert B.select_confirmed(S.LEDGER_PATH) is None, "it went back on the pile"


def test_the_implementer_notices_a_round_it_opened(isolated):
    now = 1_000.0
    events = [{"event": "round_start", "round_id": "SM_old", "ts": now - 100},
              {"event": "gate", "ts": now + 5},
              {"event": "round_start", "round_id": "SM_new", "ts": now + 10}]
    assert I._round_opened_since(events, now) == "SM_new"
    assert I._round_opened_since(events, now + 20) is None


def test_the_implementer_is_off_unless_a_human_turns_it_on():
    """The pool treats a source with no `enabled` key as off, so a fresh
    checkout never runs unattended rounds. (The flag itself was turned on
    by hand on 2026-09-07; that is the human decision this pins, not the
    value.)"""
    pool_src = Path(I.__file__).resolve().parent.parent / "pool.py"
    assert 'src_cfg.get("enabled", False)' in pool_src.read_text()
    cfg = yaml.safe_load((Path(I.__file__).resolve().parent.parent.parent / "config.yaml").read_text())
    src = cfg["workers"]["sources"]["autocode"]
    assert isinstance(src.get("enabled"), bool), "the flag must be explicit in config, never implied"


# ===========================================================================
# Scope that is not this item's
# ===========================================================================
#
# #229's verdict said two surviving claims "belong in two new items, not this
# one" — and filed nothing, in a turn whose prompt forbade writing anything.
# The item was then closed. A finding that lives only in EVIDENCE is lost.

VERDICT_SPAWNING = ("...\n\nVERDICT: stale\nCHECK: ls\nEVIDENCE: headline premise gone; "
                    "two claims survive.\nACCEPTANCE: none\nSPAWNED: #401, #999\n")


def test_both_prompts_require_filing_what_the_item_does_not_cover():
    assert "backlog_write_task" in M.PROMPT and "SPAWNED" in M.PROMPT
    assert "backlog_write_task" in I.PROMPT and "SPAWNED" in I.PROMPT
    # The read-only rule is about the code; it must not forbid the filing.
    assert "do not edit, write, or commit anything. " not in M.PROMPT
    assert "The backlog is the one thing you write to" in M.PROMPT
    assert "say so in EVIDENCE" not in M.PROMPT, "the soft wording produced a mention, not an item"


@pytest.mark.parametrize("value, ids", [
    ("#401, #402", [401, 402]),
    ("401 402", [401, 402]),
    ("#401 and #401 again", [401]),
    ("none", []), ("-", []), ("", []), (None, []),
])
def test_parse_spawned(value, ids):
    assert B.parse_spawned(value) == ids


def test_spawned_ids_are_verified_on_disk_then_recorded_on_ledger_and_item(isolated, monkeypatch):
    write_item(isolated, 7)

    async def turn(prompt, **kw):
        # Filed DURING the turn: an id that existed before it is a merge.
        write_item(isolated, 401, status="draft", days_old=0, name="Survivor")
        return {"text": VERDICT_SPAWNING, "session_id": "s", "stop_reason": "stop",
                "num_turns": 12, "errors": []}
    monkeypatch.setattr(C, "run_prompt_in_session", turn)
    out = asyncio.run(M.execute(_Item()))
    assert out["verdict"] == "stale"
    ev = S.read_events(path=S.LEDGER_PATH)[-1]
    assert ev["spawned"] == [401], "only the id with a file behind it"
    assert ev["spawned_unverified"] == [999], "an invented id is recorded as such, not as a link"
    text = next(isolated.glob("7-*.md")).read_text()
    assert "Filed as new items: #401" in text
    assert "#999" not in text


def test_a_pre_existing_id_under_spawned_is_recorded_as_a_merge(isolated, monkeypatch):
    """`backlog_write_task` answers `merged_into: N` when an open item already
    covers the finding, and the prompt says to list N under SPAWNED. The
    ledger tells the two apart by the id floor taken before the turn."""
    write_item(isolated, 7)
    write_item(isolated, 401, status="draft", days_old=0, name="Survivor")
    monkeypatch.setattr(C, "run_prompt_in_session", _fake_turn(VERDICT_SPAWNING))
    asyncio.run(M.execute(_Item()))
    ev = S.read_events(path=S.LEDGER_PATH)[-1]
    assert ev["spawned"] == [] and ev["merged"] == [401] and ev["id_floor"] == 401
    assert "Merged findings into: #401" in next(isolated.glob("7-*.md")).read_text()


def test_parse_verdict_carries_spawned():
    assert M.parse_verdict(VERDICT_SPAWNING)["spawned"] == [401, 999]
    assert M.parse_verdict(VERDICT_OK)["spawned"] == []


def test_implementer_records_what_it_filed(isolated, monkeypatch):
    write_item(isolated, 2)
    _confirm(2)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, "free"))

    async def turn(prompt, **kw):
        write_item(isolated, 410, status="draft", days_old=0, name="Found on the way")
        return {"text": "gate: 7/7 ok\nlanded.\n\nSPAWNED: #410 #411\n", "session_id": "s",
                "stop_reason": "stop", "num_turns": 12, "errors": []}
    monkeypatch.setattr(C, "run_prompt_in_session", turn)
    out = asyncio.run(I.execute(_Item()))
    assert out["status"] == "success"
    ev = [e for e in S.read_events(path=S.LEDGER_PATH)
          if e.get("event") == "backlog_implement" and e.get("phase") == "finished"][-1]
    assert ev["spawned"] == [410] and ev["spawned_unverified"] == [411]
    assert ev["merged"] == [] and ev["findings_appended"] == 0
    assert B.parse_spawned_line("no line here") == []


def test_a_confirmed_acceptance_is_kept_whole_and_written_into_the_item(isolated, monkeypatch):
    """#278's contract was cut at 600 chars in the ledger, mid-way through
    its regression guards, and appeared nowhere in the item file."""
    contract = " ".join(f"guard{i} must still pass;" for i in range(60))
    text = (f"...\n\nVERDICT: confirmed\nCHECK: grep -n x\nEVIDENCE: still there.\n"
            f"ACCEPTANCE: {contract}\nSPAWNED: none\n")
    write_item(isolated, 7)
    monkeypatch.setattr(C, "run_prompt_in_session", _fake_turn(text))
    asyncio.run(M.execute(_Item()))
    ev = S.read_events(path=S.LEDGER_PATH)[-1]
    assert len(contract) > 600
    assert ev["acceptance"] == contract
    body = next(isolated.glob("7-*.md")).read_text()
    assert "Acceptance — what must become true" in body and contract in body
    item, tri = B.select_confirmed(S.LEDGER_PATH)
    assert tri["acceptance"] == contract, "the implementer is handed the whole contract"


def test_automod_jobs_are_not_queued_behind_routine_research():
    """The pool dequeues by priority ascending. At 80 the first implement round
    sat behind four research/distill jobs at 70 with more arriving every few
    minutes, and never reached a slot.

    Read out of `claim_next`'s EXECUTED code rather than as one fixed substring of the
    file. #2496 put an age credit in FRONT of `priority ASC` — 15 points per six full
    hours, which for these sources means a priority-40 implement round and a
    priority-80 one both overtake a fresh 70 after a day of waiting — so a literal
    `"ORDER BY priority ASC"` would have gone red on the change that strengthens what
    this node is for. What the node still refuses to let go unstated is the assumption
    it always named: the claim compares a priority, ascending, oldest-first inside a
    band, and it is the effective number rather than a Python-side sort of a window.

    The docstring is stripped out before the search, because every needle named below is
    also spelled verbatim in `claim_next`'s own prose — `claim_next.__doc__` walks through
    the ordering, and the `ORDER BY` f-string sits directly beneath it inside the same
    `inspect.getsource`. A search over the whole span is satisfied by whichever half is
    written: `git revert` the ordering, leave the paragraph, and all three assertions
    still pass on the description. Only the executed line is the mechanism.
    """
    import ast
    import inspect
    import textwrap

    from workers import queue as Q
    from workers.sources import deep_research, session_distill
    fn = textwrap.dedent(inspect.getsource(Q.WorkQueue.claim_next)).splitlines(True)
    stmts = ast.parse("".join(fn)).body[0].body          # the method's own statements
    doc = stmts[0]
    has_doc = (isinstance(doc, ast.Expr)
               and isinstance(getattr(doc, "value", None), ast.Constant)
               and isinstance(doc.value.value, str))
    claim = "".join(fn[doc.end_lineno:]) if has_doc else "".join(fn)
    assert "_effective_priority_sql()" in claim, (
        "the assumption this test rests on: the ORDER BY compares an effective "
        "priority computed in the SQL, not a windowed Python sort")
    assert "priority ASC" in claim and "enqueued_at ASC" in claim, (
        "the tiebreaks this node's own history depends on are gone: within one "
        "effective priority the lower stored number goes first, and within one band "
        "the oldest row goes first")
    routine = min(deep_research.DEFAULT_PRIORITY, session_distill.DEFAULT_PRIORITY)
    assert I.DEFAULT_PRIORITY < M.DEFAULT_PRIORITY < routine


# ===========================================================================
# Surfaces: frontend and vault are in scope; human-only is skipped
# ===========================================================================

def test_parse_verdict_carries_the_surface_and_defaults_sensibly():
    assert M.parse_verdict("VERDICT: confirmed\nSURFACE: vault\nCHECK: x\nEVIDENCE: y\n"
                           "ACCEPTANCE: z\n")["surface"] == "vault"
    assert M.parse_verdict(VERDICT_OK)["surface"] == "code", "older blocks have no SURFACE line"
    assert M.parse_verdict("VERDICT: not_code\nCHECK: x\nEVIDENCE: y\nACCEPTANCE: none\n")["surface"] == "external"
    assert M.parse_verdict("VERDICT: stale\nSURFACE: kernel\nCHECK: x\nEVIDENCE: y\n")["surface"] == "code"


def test_the_triage_prompt_puts_vault_and_frontend_in_scope():
    assert "SURFACE:" in M.PROMPT
    assert "Vault content is in" in M.PROMPT
    assert "vault content are `not_code`" not in M.PROMPT
    assert "human-only:" in M.PROMPT


def test_human_only_acceptances_are_never_handed_to_the_implementer(isolated):
    """The parked row used to read 'human-only: needs config.yaml
    `agent.max_turns` raised', and #3391 clause 2 makes that one DISPATCHABLE: a
    dotted key path in a `config.yaml` head is now judged against the fence tables
    and `harness`/`agent`-level tunables are not in them. The example moved to a
    key that IS in them (`mcp_servers`), so what this node pins — a confirmed
    human-only row never reaches the implementer — is unchanged."""
    write_item(isolated, 1, days_old=50)
    write_item(isolated, 2, days_old=40)
    acc = "human-only: needs config.yaml `mcp_servers.lloyd-mcp.disabled_tools` cleared"
    _confirm(1, acceptance=acc)
    _confirm(2)
    item, _ = B.select_confirmed(S.LEDGER_PATH)
    assert item.id == 2
    assert B.human_only_ids(S.LEDGER_PATH) == {1: acc}


# #1698: the triage prompt shows the marker inside a markdown code span
# (`workers/sources/autotriage.py`: "begin ACCEPTANCE with `human-only:` and
# name the path"), so the model reproduces the backticks and every reader of
# the marker used to miss it. Each node below is one acceptance clause.

def test_is_human_only_accepts_the_marker_wrapped_in_a_code_span():
    """Clause 1: the wrapped marker parses, and the bare form still does.

    The example is `~/.config/qmd/index.yml`, outside the repo and the vault, so
    no rail lands those bytes and the value really is a guard. It used to be
    `~/lloyd-data/x.jsonl`, which #3027 stopped being one: what this node pins is
    the WRAPPER, so the path moved to one that is still refused."""
    assert B.is_human_only("`human-only: ~/.config/qmd/index.yml` (siblings)") is True
    assert B.is_human_only("`human-only: ~/.config/qmd/index.yml`") is True
    assert B.is_human_only("human-only: ~/.config/qmd/index.yml") is True
    assert B.is_human_only('"human-only: web/vite.config.ts"') is True
    assert B.is_human_only("'human-only: .gitignore'") is True


def test_a_backticked_human_only_row_is_skipped_end_to_end(isolated):
    """Clause 2: a confirmed ledger row carrying the wrapped marker reaches the
    ledger's human-only id set and is never offered to the implementer.

    The seeded path is `~/.cache/qmd/index.sqlite` — the live qmd index, which no
    rail would let a round overwrite. It used to be a `~/lloyd-data/_pipeline/`
    path, which #3027 made a non-guard; the wrapper-parsing property this node
    pins is unchanged by that, so only the example moved."""
    write_item(isolated, 1, days_old=50)
    write_item(isolated, 2, days_old=40)
    acc = ("`human-only: ~/.cache/qmd/index.sqlite` "
           "(and the sibling buckets)")
    _confirm(1, acceptance=acc)
    _confirm(2)
    assert B.human_only_ids(S.LEDGER_PATH) == {1: acc}
    picked = B.select_confirmed(S.LEDGER_PATH)
    assert picked is not None and picked[0].id == 2, (
        "the backticked human-only row was offered to the implementer")


def test_acceptance_clauses_of_keeps_a_backticked_human_only_contract_whole():
    """Clause 3: the wrapped marker is not split into lettered clauses a round
    could be graded on — the acceptance comes back as one clause, unsplit.

    #3027 moved the example off `~/lloyd-data/` onto `~/.cache/qmd/index.sqlite`,
    a path that is still a guard, so the unsplit contract is still a real
    human-only one rather than an accidentally-unparked one."""
    acc = ("`human-only: ~/.cache/qmd/index.sqlite` — (a) run the approved append "
           "over the frozen rows; (b) re-count the corpus afterwards")
    assert B.acceptance_clauses_of({"acceptance": acc}) == [" ".join(acc.split())], (
        "a human-only acceptance was lettered and graded as clauses")


def test_the_marker_normalisation_does_not_match_it_mid_sentence():
    """Clause 4: only the wrapper comes off. An acceptance that reaches the
    marker after other leading text is still a contract a round can own."""
    assert B.is_human_only("raise `agent.max_turns` (human-only: config.yaml)") is False
    assert B.is_human_only("confirm the flag, then human-only: edit config.yaml") is False
    assert B.is_human_only("not human-only: a person may still land this") is False


# ── #1909: the marker's VALUE has to name a guard, not just the prefix ──────────

#: Both live rows this node is named for. `human-only: none. Done when …` is
#: #527's triage; the second is #1881's, whose item was a vault-prose contract
#: (`step-2a-ter-curation.md` is a skills doc, a surface the loop may land) that
#: sat parked on a decision no one asked for.
NO_PATH_MARKERS = (
    "human-only: not required", "human-only: none", "Human-Only: n/a",
    "human-only:", "human-only: -", "human-only: nothing",
    "`human-only: not required`",
    "human-only: not required. Done when step-2a-ter-curation.md §1 and §5 both "
    "name the 32,768 B topic ceiling and the topic_size_error refusal",
    "human-only: none. Done when the #39 knowledge-write job emits a batched "
    "daily proposal file instead of committing USER.md/MEMORY.md/SOUL.md",
)

#: Values that DO name a guard, including the wrapped forms #1698 pinned. Every
#: one of these is a live triage row's value, not an invented one — except the two
#: wrapped ones at the top, which #1698 pinned on `~/lloyd-data/x.jsonl` and
#: #3027 re-pointed at the qmd config and index: same wrapped shape, on paths no
#: rail would ever land. See `RUNTIME_DATA_MARKERS` for the rows that moved out.
GUARDED_MARKERS = (
    "`human-only: ~/.config/qmd/index.yml` (siblings)",
    "`human-only: ~/.cache/qmd/index.sqlite`", '"human-only: web/vite.config.ts (in DENIED_GLOBS)"',
    "human-only: `.gitignore` — a person replaces line 92",
    "human-only: pytest.ini needs the marker",
    "human-only: qmd/src/cli/qmd.ts (the fork is a separate clone)",
    # `chrome-extension/src/background/service-worker.ts` was one of these until #3646
    # admitted it, and the tracked `dist/service-worker.js` built from it, into
    # ALLOWED_GLOBS as two verbatim entries: a marker naming it guards nothing any more,
    # and it moved to LANDABLE_MARKERS below. These two are the siblings that admission
    # refused, so what this list tests is still the directory — `manifest.json` holds the
    # extension's host_permissions, which are a browser permission grant, not a type.
    "human-only: chrome-extension/manifest.json",
    "human-only: chrome-extension/src/background/url.ts",
    "human-only: `~/.cache/qmd/` (the live index a swap moves aside)",
    "human-only: the dispatch half of this item — `~/obsidian/autonomy/96-djev-name-prior-probe.md` `status`",
    "human-only: sudo on the host to raise the inode limit",
    "human-only: a USB drive Alan plugs in",
)

#: 2026-10-05: values that name a path the gate would LAND. Every one is a live
#: triage row's value, and every one parked its item for a decision no one
#: needed: #2205/#2211/#2214 (`scripts/automod/gate.py`, protected — the drill
#: runs, the fix sat on a branch), #1345 (a supervisor conf, protected), #1617
#: and #1688 (`config.yaml`: a comment, then a tunable), #2232 (an `eval/` file).
LANDABLE_MARKERS = (
    "human-only: config.yaml", "'human-only: config.yaml'",
    "human-only: config.yaml needs the key",
    "human-only: config.yaml:648-652 — the comment block must stop claiming",
    '"human-only: scripts/automod/spec.py"',
    "human-only: scripts/automod/gate.py — a person promotes automod/SM_20261005_024736",
    "human-only: agent-services/supervisor/conf.d/agent-djev.conf (a protected path)",
    "human-only: eval/djev/name_prior_2026-10-04.json — the fix is `git add`",
    "human-only: ~/lloyd/app/autonomy.py", "human-only: CLAUDE.md",
    "human-only: ~/obsidian/skills/retention-sweep/SKILL.md",
    # #3646 (2026-10-31), the fourth instance of the #1376/#3252/#3258 shape: the
    # admission is two verbatim paths and `chrome-extension/**` was refused, so a
    # marker naming the source stopped being a guard when the ADMISSION landed, one
    # round before the fix it was written for. The two could not be one round: rung 0
    # grades with the LIVE tree's spec (`gate_detached` spawns `cwd=LIVE_ROOT`), which
    # is why #3598's fix is its own round and why a marker that guarded yesterday
    # annotates today.
    "human-only: chrome-extension/src/background/service-worker.ts",
    "human-only: chrome-extension/dist/service-worker.js",
    "human-only: a ruling on the token budget",
    "human-only: Alan decides whether the weekly cadence is right",
)


@pytest.mark.parametrize("acceptance", NO_PATH_MARKERS)
def test_a_human_only_marker_naming_no_path_is_not_a_guard(acceptance):
    """#1909 clause 1: the prefix alone is not a guarded contract.

    The prompt tells triage to name the path; a model that concludes no path is
    needed still writes the prefix and its value then says `not required` or
    `none`. Reading the prefix alone called that a path the loop may not write,
    which is how #1881 — a vault-prose item — was parked. The value's HEAD
    segment is what states the guard, so `none. Done when <contract>` parses as
    no guard while `config.yaml — <contract>` stays one.
    """
    assert B.is_human_only(acceptance) is False, acceptance


@pytest.mark.parametrize("acceptance", GUARDED_MARKERS)
def test_a_marker_that_names_a_path_is_still_a_guard(acceptance):
    """The control #278 still needs: a contract that names a protected path is
    never handed an implement round to discover that with."""
    assert B.is_human_only(acceptance) is True, acceptance


@pytest.mark.parametrize("acceptance", LANDABLE_MARKERS)
def test_a_marker_on_a_path_the_gate_would_land_is_not_a_guard(acceptance):
    """Alan, 2026-10-05: the loop goes with its own recommendation unless a step
    is physical. The marker is checked against the rail it cites: protected is
    not denied (`spec.py`: "Lloyd may edit these"), `config.yaml` is judged by the
    same CONTENT fence rung 0 applies — which since #3391 means a head naming a
    key under the fence is a guard and one naming a tunable is not, and these rows
    are the tunable-and-unrelated half of that pair — and a decision is not a path
    at all. See `CONFIG_FENCE_*` for the fenced half."""
    assert B.is_human_only(acceptance) is False, acceptance


def test_the_guard_asks_spec_and_does_not_restate_the_globs():
    """The predicate must move with the rail: a path admitted to ALLOWED_GLOBS
    tomorrow stops being a guard without an edit here."""
    from scripts.automod import spec
    for path in ("scripts/automod/gate.py", "app/x.py", "web/src/App.tsx"):
        assert spec.classify(path) in ("allowed", "protected")
        assert B.is_human_only(f"human-only: {path}") is False
    for path in (".gitignore", "data/tool_overrides.yaml", "web/package.json"):
        assert spec.classify(path) == "denied"
        assert B.is_human_only(f"human-only: {path}") is True


# ── #3391: a `config.yaml` head naming a FENCED key is a guard ─────────────────
#
# `_names_a_guard` skipped the `config.yaml` token outright (`continue  # rung 0
# judges the content, not triage`). Correct for the thirteen tunables the
# 2026-10-05 lane freed, and blind to the fence itself — so it could not see the
# residual `spec.py` states plainly: `mcp_servers.*.disabled_tools` "is a denied
# prefix, and so stays exactly as unreachable as before". #3388's acceptance opens
# by naming exactly that subtree; triage said landable, rung 0 refused both of its
# rounds in under half a second with
# `denied paths in diff: ['config.yaml'] … under the denied key `mcp_servers``,
# and a third session was claimed 101 seconds after a re-triage pass marked the
# item `blocked: true` in order to stop it. Both sides now read one table:
# `CONFIG_DENIED_KEYS` and `CONFIG_DENIED_LEAVES`.

#: #3388's acceptance verbatim as recorded on the item — the row that was
#: dispatched three times. Its only `_PATH_TOKEN` hit is `config.yaml`; the fenced
#: key `mcp_servers` appears ONLY as prose, which is why the detector reads the
#: head and not just the path tokens.
ACC_3388_FENCED_CONFIG = (
    "human-only: config.yaml (its mcp_servers subtree is a denied key for every "
    "loop lane \u2014 scripts/automod/spec.py:327, and scripts/config_edit_guard.py commit "
    "applies the same fence outside the lane). A person at a shell on the live tree runs "
    "`git -C ~/lloyd merge --ff-only automod/SM_20261026_172432`.")

#: config.yaml heads naming a key the value-change fence refuses, so no diff can
#: land them: #3388's prose form, a dotted path under a denied prefix, a
#: `workers.sources.<source>.<control leaf>`, and a denied leaf name.
CONFIG_FENCE_GUARD_MARKERS = (
    ACC_3388_FENCED_CONFIG,
    "human-only: config.yaml `mcp_servers.lloyd-mcp.disabled_tools` needs the entry",
    "human-only: config.yaml (workers.sources.autocode.model must stop naming the mini)",
    "human-only: config.yaml (arm `knowledge_graph.write_gate` for the nightly pass)",
    "human-only: config.yaml (rotate the api_key placeholder)",
)

#: config.yaml heads naming a tunable OUTSIDE the fence. Four of these six are
#: taken from `spec.py:43-49`'s own list of the thirteen contracts that stalled and
#: were freed on 2026-10-05; `knowledge_graph.write_enabled` is landable by
#: `spec.py`'s own words ("Dotted `write_gate`, NOT `knowledge_graph`:
#: `knowledge_graph.write_enabled` is a tunable a round may change"). The last row
#: is the one a bare-word scan of the table would park by accident, because `model`
#: is itself a denied prefix that reads as English.
CONFIG_FENCE_LANDABLE_MARKERS = (
    "human-only: config.yaml (harness.finalizer.max_tokens raised). Done when the "
    "value is 4096.",
    "human-only: config.yaml (workers.sources.autoresearch.max_duration_seconds raised)",
    "human-only: config.yaml (workers.sources.autocode.reasoning_bank flipped to ab)",
    "human-only: config.yaml (`knowledge_graph.write_enabled` at line 564)",
    "human-only: needs config.yaml `agent.max_turns` raised",
    "human-only: config.yaml (the model name in the example is stale)",
)


@pytest.mark.parametrize("acceptance", CONFIG_FENCE_GUARD_MARKERS)
def test_a_config_head_naming_a_fenced_key_is_a_guard(acceptance):
    """#3391 clause 1: triage now answers the question rung 0 answers.

    Before, a head naming a fenced key was called landable HERE and refused THERE,
    and the item that fell through the gap is the first row of this table. A head
    whose only fenced key is prose (`mcp_servers subtree`) counts, because the
    fence is content and content is what triage is here to predict."""
    assert B.is_human_only(acceptance) is True, acceptance


@pytest.mark.parametrize("acceptance", CONFIG_FENCE_LANDABLE_MARKERS)
def test_a_config_head_naming_a_tunable_outside_the_fence_is_not_a_guard(acceptance):
    """#3391 clauses 2 + 3: the constraint that must not regress.

    The thirteen tunable contracts of `spec.py:43-49` stay dispatchable, so the
    fix keys off the tables and never restores the pre-2026-10-05 blanket guard on
    the filename. The dotted rows are the half that a `spec.classify` call could
    not get right: `_PATH_TOKEN` eats the leading dot, so
    `harness.finalizer.max_tokens` reached `classify` as `.finalizer.max_tokens`,
    came back `unlisted`, and parked the item."""
    assert B.is_human_only(acceptance) is False, acceptance


def test_the_tunable_fragment_is_not_judged_as_a_repo_path():
    """#3391 clause 2's mechanism, pinned so the node above cannot go green by
    accident: `spec.classify` still answers `unlisted` for the chopped fragment, so
    the tunable is dispatchable ONLY because a dot-leading token in a
    `config.yaml` head goes to the fence. Route those tokens back through
    `classify` and this is the node that goes red — not the parametrised one, which
    would keep passing on an unrelated change to the tables."""
    from scripts.automod import spec
    assert spec.classify(".finalizer.max_tokens") == "unlisted"
    assert B.is_human_only("human-only: config.yaml "
                           "(harness.finalizer.max_tokens raised)") is False


def test_a_fenced_config_key_head_is_withheld_from_the_pool_end_to_end(isolated):
    """#3391 clause 1, at the two readers that cost three sessions.

    `ready_confirmed`'s `is_human_only` skip is the one place that keeps an
    unlandable contract out of autocode, and `human_only_ids` is the ledger readout
    of the same verdict. The fenced row is the OLDER item, so before the fix the
    pool offered it and a round spent itself on a `preflight` refusal; the plain
    sibling next to it must still be offered, because parking one head unparks
    nothing."""
    write_item(isolated, 3388, days_old=50)
    write_item(isolated, 3389, days_old=40)
    _confirm(3388, acceptance=ACC_3388_FENCED_CONFIG)
    _confirm(3389)
    assert B.human_only_ids(S.LEDGER_PATH) == {3388: ACC_3388_FENCED_CONFIG}, (
        "the fenced-config row was not counted as a guard by the ledger readout")
    ids = [item.id for item, _ in B.ready_confirmed(S.LEDGER_PATH)]
    assert 3388 not in ids, f"the fenced-config contract was offered a round: {ids}"
    assert 3389 in ids, f"an ordinary confirmed item was withheld beside it: {ids}"


def test_the_fence_verdict_travels_with_the_table_and_not_with_a_name(monkeypatch):
    """#3391 clause 4, the shape `test_the_guard_asks_spec_and_does_not_restate_
    the_globs` pins for the path rails: the guard is the TABLE's verdict.

    `CONFIG_DENIED_KEYS` gains a name and a head naming it flips from dispatchable
    to a guard with no edit to `backlog.py`. The name carries an underscore
    because that is the detector's narrowing — an identifier, not a prose word."""
    from scripts.automod import spec
    head = "human-only: config.yaml (widget_frobnicator needs a second stage)"
    assert B.is_human_only(head) is False, "a key outside the table must not park"
    monkeypatch.setattr(spec, "CONFIG_DENIED_KEYS",
                        spec.CONFIG_DENIED_KEYS + ("widget_frobnicator",))
    assert B.is_human_only(head) is True, (
        "the verdict did not move with CONFIG_DENIED_KEYS, so the classifier is "
        "restating the fence somewhere instead of reading it")


def test_blocked_front_matter_is_not_a_pool_gate(isolated):
    """#3391's secondary, and the call is that it STAYS that way.

    #3388's item was set `blocked: true` at 18:24:55 specifically to stop the pool,
    and an implement session claimed it at 18:26:36 — 101 seconds later — because
    no reader of the pool consults the flag and `Item` carries no such field. It is
    not added as a gate: nothing auto-clears it, so one triage row written in error
    would park an item for good, which is the false-park class this module keeps
    refusing (#1909, #3027). So the node pins both halves — that a blocked item IS
    still returned, and that the docstring says so and names the levers that do
    withhold, since a docstring is the only thing the next triage pass reads."""
    path = write_item(isolated, 3390, days_old=10)
    _confirm(3390)
    # The flag a triage pass writes, written AFTER `_confirm` so the assert below
    # is read from the file dispatch will read, not from a pre-set fixture.
    path.write_text(path.read_text(encoding="utf-8").replace(
        "---\n", "---\nblocked: true\n", 1), encoding="utf-8")
    fm, _ = B._split_frontmatter(path.read_text(encoding="utf-8"))
    assert fm.get("blocked") is True, (
        f"the flag never reached the file, so the node proves nothing: {fm!r}")

    ids = [item.id for item, _ in B.ready_confirmed(S.LEDGER_PATH)]
    assert 3390 in ids, (
        f"`blocked: true` withheld the item, which is the behaviour the ruling "
        f"against #3391 says NOT to add: {ids}")

    doc = B.ready_confirmed.__doc__ or ""
    assert "NOT one of these levers" in doc, (
        "the docstring no longer states that `blocked` is not a pool gate")
    for lever in ("blocked", "status", "human-only", "grouping", "spent"):
        assert lever in doc, f"ready_confirmed's docstring must name {lever!r}"


# ── #3027: the loop's own runtime data root is not a guard ─────────────────────
#
# `_names_a_guard` returned True for every token starting `~` or `/` outside the
# repo and the vault, which counted `~/lloyd-data` — the runtime data root the
# loop itself writes (`app/data_root.py::PRODUCTION_DATA_ROOT`) — as a path the
# gate would refuse. It never would: `spec.DENIED_GLOBS` names no runtime-data
# entry, and `spec.normalize` answers None for any `/`-leading path, so
# `check_scope` is structurally blind to one (a diff is repo-relative). Two live
# `draft` items sat parked on the belief: #2983, whose whole head is one
# `~/lloyd-data/_pipeline/...md` path, and #3021, whose head then continues into
# the bare prose fragment `its store-backups/`.

#: Live ledger heads whose only paths are under the runtime data root: both root
#: spellings, #2983's real head, and #3021's directory-fragment form.
RUNTIME_DATA_MARKERS = (
    "human-only: ~/lloyd-data/_pipeline/vault-derived/kg.sqlite — clauses 1-5 are "
    "round-landable code and vault; the marker covers only the attended apply",
    "human-only: ~/lloyd-data/_pipeline/stranded-authorized-set.jsonl — generate the "
    "file, then a person runs the apply",
    "human-only: /home/alansrobotlab/lloyd-data/_pipeline/vault-derived/kg.sqlite — the "
    "same store under its absolute spelling",
    "human-only: ~/lloyd-data/_pipeline/research/behavioural_pairs/NOISE_FLOOR_NOTE.draft.md",
    "human-only: ~/lloyd-data/_pipeline/vault-derived/kg.sqlite and its store-backups/ "
    "— clauses 1-5 are round-landable code and vault",
)


@pytest.mark.parametrize("acceptance", RUNTIME_DATA_MARKERS)
def test_a_marker_naming_only_the_loops_runtime_data_root_is_not_a_guard(acceptance):
    """#3027 clause 1: a contract whose head names only the loop's own runtime
    data root stops parking its item.

    `~/lloyd-data` and `/home/alansrobotlab/lloyd-data` are one directory. No rail
    refuses bytes there, so the marker was inventing a guard — and the false-True
    direction is the expensive one: a `draft` with a refused reopen is an item
    nothing ever comes back for."""
    assert B.is_human_only(acceptance) is False, acceptance


def test_the_runtime_root_is_discarded_not_re_rooted_into_a_repo_relative_path():
    """#3027 clause 2, first half: the token is DISCARDED, not re-rooted.

    Copying the `~/lloyd/` handling two lines above — strip the root, judge the
    remainder — leaves `_pipeline/vault-derived/kg.sqlite`, which `spec.classify`
    calls `unlisted` because `ALLOWED_GLOBS` has no `_pipeline/**`, and the guard
    comes straight back. Measured over the 41 guarded rows of the live ledger on
    2026-10-19: re-rooting un-parked 1, discarding un-parked 7. The first
    assertion pins the trap, the second the behaviour that avoids it."""
    from scripts.automod import spec
    assert spec.classify("_pipeline/vault-derived/kg.sqlite") == "unlisted", (
        "this node's premise: the stripped remainder is still not a landable path")
    assert B.is_human_only(
        "human-only: ~/lloyd-data/_pipeline/vault-derived/kg.sqlite") is False


def test_a_relative_fragment_naming_no_file_is_read_as_prose():
    """#3027 clause 2, second half: the `its store-backups/` in #3021's live head
    is prose, not a path — a relative token ending in `/` names no file.

    The skip is bounded to exactly that shape, so nothing else widens: a relative
    token that DOES name a file still goes to `spec.classify`, which is what keeps
    the vendored clones guarded, and a `~`-leading directory stays outside the repo
    and the vault, because the absolute branch is tested before the slash is.

    The positive sample was `chrome-extension/src/background/service-worker.ts` until
    #3646 admitted that one file and its tracked build output — which is exactly what
    this node is for: `classify` answered `unlisted` so the marker guarded, and it does
    not answer that now. `chrome-extension/` as a relative token is still in neither
    set, because the grant is two verbatim paths and no glob, so the sample is now a
    sibling the grant refused. `qmd/` is untouched by any of this."""
    assert B.is_human_only("human-only: ~/lloyd-data/_pipeline/vault-derived/kg.sqlite "
                           "and its store-backups/ — the rest is round-landable") is False
    assert B.is_human_only(
        "human-only: qmd/src/cli/qmd.ts (the fork is a separate clone)") is True
    assert B.is_human_only(
        "human-only: chrome-extension/src/background/url.ts") is True
    assert B.is_human_only(
        "human-only: `~/.cache/qmd/` (the live index a swap moves aside)") is True


#: Each of these is outside the repo and the vault and named by live ledger rows
#: in #3027's blast radius as one of the 34 that must stay guarded: the qmd config
#: and index a swap moves aside, a systemd user timer, an ssh private key.
#: `~/obsidian/autonomy/**` is a different rail — the vault round's guarded subtree,
#: whose dispatch fields are the #724 grant rail — and goes down the vault branch.
NON_RUNTIME_GUARDS = (
    "~/obsidian/autonomy/96-djev-name-prior-probe.md",
    "/etc/shadow",
    "~/secrets/id_ed25519",
    "~/.config/qmd/index.yml",
    "~/.cache/qmd/index.sqlite",
    "~/.config/systemd/user/lloyd-cert-renew.timer",
)


@pytest.mark.parametrize("path", NON_RUNTIME_GUARDS)
def test_every_absolute_path_outside_the_repo_and_vault_is_still_a_guard(path):
    """#3027 clause 3: un-guarding one root must not widen the lane. `/etc/shadow`
    is the shape the `~`/`/` branch exists for; the rest are real rows."""
    assert B.is_human_only(f"human-only: {path}") is True, path


def test_a_denied_repo_path_and_a_head_naming_only_hands_are_still_guards():
    """#3027 clause 3, second half: the repo half of the rail and the physical
    half are untouched by the runtime-root skip."""
    for path in (".gitignore", "web/vite.config.ts", "pytest.ini"):
        assert B.is_human_only(f"human-only: {path}") is True, path
    assert B.is_human_only("human-only: sudo on the host to raise the inode limit") is True
    assert B.is_human_only("human-only: a USB drive Alan plugs in") is True


# ── #4683: an app-data path is operational data, and a rename target is prose ─
#
# Four `backlog_triage` rows in one day — #4627, #4630, #4637, #4644, every one
# `confirmed` — each opened its acceptance with a `human-only:` marker naming the
# same 14 sidecar renames under `~/.local/share/ai-engineer/bundles/`. All four
# measured `is_human_only` True, so `select_confirmed` skipped each, `record_verdict`
# wrote the `decide` owed entry, and owed-check re-spawned the identical 14-file `mv`
# four times across 2026-11-27 without one byte moving. The paths are an application's
# data directory, exactly the shape #3027 ruled dispatchable for the loop's own runtime
# root; and the guard was not even the path — the tokeniser also cut `.measured` out of
# the rename target `onscreen.jsonl.measured-off` and handed it to `spec.classify`,
# which calls any unrecognised relative fragment `unlisted`.

#: Heads whose ONLY path is an application's data directory, in each of the two
#: spellings a model writes: `~` for the reader, the absolute path for a script.
APP_DATA_HEADS = (
    "human-only: the 14 renames "
    "/home/alansrobotlab/.local/share/ai-engineer/bundles/x/onscreen.jsonl",
    "human-only: the 14 renames "
    "~/.local/share/ai-engineer/bundles/x/onscreen.jsonl",
    "human-only: truncate "
    "/home/alansrobotlab/.local/state/lloyd-automod/ledger.jsonl",
    "human-only: rotate ~/.local/state/lloyd-automod/rounds/SM_20261128_211532/gate.log",
)


@pytest.mark.parametrize("marker", APP_DATA_HEADS)
def test_a_head_naming_only_an_app_data_path_is_dispatchable(marker):
    """#4683 clause 1: a non-repo, non-vault DATA path is judged the way #3027
    already judges `~/lloyd-data` — operationally, as a step to run, not a rail to
    park behind. `~/.local/share` and `~/.local/state` are where an application puts
    the files a data move renames or truncates; `DENIED_GLOBS` holds no entry for
    them and `check_scope` cannot see an absolute path at all, so no round diff was
    ever going to be refused for them. The token is DISCARDED, never re-rooted to a
    repo-relative remainder, which `spec.classify` would call unlisted — the same
    reason #3027 discards a `~/lloyd-data` remainder."""
    assert B.is_human_only(marker) is False, marker


#: The verbatim #4644 head, and the shape the live board actually carries (a
#: `<video_id>` placeholder, the em-dash arrow, the full dotted target).
MV_4644_VERBATIM = ("human-only: the 14 renames "
                    "/home/alansrobotlab/.local/share/ai-engineer/bundles/x/onscreen.jsonl"
                    " -> .measured-off \u2014 done when 0 live")
MV_4644_LIVE = ("human-only: the 14 file renames under "
                "~/.local/share/ai-engineer/bundles/<video_id>/onscreen.jsonl "
                "\u2192 onscreen.jsonl.measured-off (outside repo and vault, so no round "
                "can produce this diff)")


def test_a_rename_target_inside_a_head_is_prose_and_never_reaches_spec_classify():
    """#4683 clause 2: the head of a rename instruction names a SOURCE and a TARGET,
    and only the source is a path a rail could own.

    `_PATH_TOKEN` reads a dot-leading fragment as a relative path, so the target
    `.measured-off` arrives as `.measured` and the full target
    `onscreen.jsonl.measured-off` arrives as `onscreen.jsonl`; both are `unlisted` to
    `spec.classify`, and that is what made the guard. Measured at base, widening
    `_RUNTIME_DATA_ROOTS` alone left this head True and flipped ZERO of the 3,435
    confirmed `backlog_triage` rows — the fix had to read the target as prose.

    The placeholder in `MV_4644_LIVE` is the second reason the real rows never
    dispatched: `<video_id>` breaks the tokeniser mid-path, so it handed
    `spec.classify` a bare `/onscreen.jsonl` and the absolute branch called it outside
    the repo. A placeholder segment names a directory like any other, so it is filled
    before tokenising and the path stays whole.
    """
    assert B.is_human_only(MV_4644_VERBATIM) is False, MV_4644_VERBATIM
    assert B.is_human_only(MV_4644_LIVE) is False, MV_4644_LIVE


#: Every one of these stays a guard, and each is pinned elsewhere in this file as a
#: real row: the vault's autonomy subtree, a system file, a private key, an
#: application's CONFIG and CACHE (the two `.local` siblings the narrowing must not
#: swallow), and the two vendored clones the gate cannot build.
STILL_GUARDS_AFTER_4683 = (
    "~/obsidian/autonomy/96-djev-name-prior-probe.md",
    "/etc/shadow",
    "~/secrets/id_ed25519",
    "~/.config/qmd/index.yml",
    "~/.cache/qmd/",
    "qmd/src/cli/qmd.ts",
    "chrome-extension/src/background/url.ts",
)


@pytest.mark.parametrize("path", STILL_GUARDS_AFTER_4683)
def test_weakening_the_absolute_branch_for_app_data_left_every_real_rail_alone(path):
    """#4683 clause 3, first half: the purpose of the branch that was weakened. A
    real rail is a DENIAL (`~/.config`, `~/.cache`, `~/.ssh`, the vendored clones),
    an app-data root is a LOCATION, and the narrowing added only the two roots
    `~/.local/share` and `~/.local/state` — never `~/.local`, which would take the
    config and cache subtrees with it. #4638's `~/.cache/qmd` side copies are a
    pinned guard of exactly this shape and stay True."""
    assert B.is_human_only(f"human-only: {path}") is True, path


def test_a_relative_rename_target_OUTSIDE_the_head_is_still_a_guard():
    """#4683 clause 3, second half: the arrow is read ONLY in the head.

    When a head names no path at all the function deliberately reads on past the dash
    (#2219's row) and takes the least-permissive thing it can find, because the widen
    exists precisely because the head failed to say. A rename target reached that way
    is therefore still put to `spec.classify` and still parks: dispatching it would be
    the cheap direction #3027 refused, on a scope the head never named."""
    assert B.is_human_only(
        "human-only: the move is mechanical \u2014 onscreen.jsonl -> .measured-off "
        "\u2014 done when 0 live") is True


def test_a_denied_repo_path_a_physical_word_and_a_protected_path_keep_their_verdicts():
    """#4683 clause 4, and the correction of the item's CHECK 2.

    The item asked for `human-only: scripts/automod/gate.py` to return True. It does
    not, and must not: `spec.classify` calls that path PROTECTED, and protected paths
    LAND with the drill (0e6d8af5, Alan 2026-10-05) — #2205, #2211 and #2214 are the
    items that ruling freed. Pinning the item's version would reverse it, so this node
    pins the real rule instead: `denied` and a physical word guard, `protected` does
    not, and the rail is `spec`'s rather than this file's."""
    from scripts.automod import spec
    assert B.is_human_only("human-only: data/x.json") is True
    assert B.is_human_only("human-only: .env") is True
    for word in ("account", "secret"):
        assert B.is_human_only(f"human-only: move the {word} key onto the hardware "
                               "token") is True, word
    assert spec.classify("scripts/automod/gate.py") == "protected"
    assert B.is_human_only("human-only: scripts/automod/gate.py "
                           "\u2014 done when the drill passes") is False


def test_the_app_data_ruling_is_written_where_the_predicate_and_the_docs_say_it():
    """#4683 clause 5: the chain that produced this ruling is named in the docstring
    of the predicate that changed, and the two pages that stated the old rule state
    the new one. A reader of `_names_a_guard` must be able to see WHICH four rows the
    narrowing is for, and a reader of the architecture pages must not find the
    sentence that made a data directory look like a rail."""
    doc = inspect.getdoc(B._names_a_guard) or ""
    for ref in ("#4627", "#4630", "#4637", "#4644"):
        assert ref in doc, f"{ref} missing from the docstring"
    assert ".local/share" in doc and ".local/state" in doc, doc[:200]
    assert "rename" in doc.lower(), (
        "the rename-target token is the half that actually guarded #4644; a docstring "
        "naming only the roots describes a change that would have fixed nothing")

    arch = Path(B.__file__).resolve().parents[2] / "architecture"
    pages = {"authority-surfaces.md": (arch / "authority-surfaces.md").read_text(
                 encoding="utf-8"),
             "automod.md": (arch / "automod.md").read_text(encoding="utf-8")}
    for page, text in pages.items():
        assert ".local/share" in text, (
            f"{page} still states the rule without the app-data roots #4683 narrowed")


def test_a_runtime_data_ledger_row_leaves_the_human_only_set_and_is_offered(isolated):
    """#3027 clause 1, end to end: what `human_only_ids` and the dispatch filter
    actually read, over the row #2983 carries today beside a real rail.

    The runtime row is the OLDER of the two, so before the fix the pool skipped it
    and offered the sibling; after it the runtime row is in neither the id set nor
    the skip and its own item is the pick. The rail sibling stays out of the pool
    either way — one root ceasing to be a guard parks nothing and unparks nothing
    else."""
    write_item(isolated, 2983, days_old=50)
    write_item(isolated, 2984, days_old=40)
    runtime = ("human-only: ~/lloyd-data/_pipeline/research/behavioural_pairs/"
               "NOISE_FLOOR_NOTE.draft.md")
    rail = "human-only: ~/.cache/qmd/index.sqlite (the live index a swap moves aside)"
    _confirm(2983, acceptance=runtime)
    _confirm(2984, acceptance=rail)
    assert B.human_only_ids(S.LEDGER_PATH) == {2984: rail}, (
        "the runtime-data row is still counted as a guard")
    picked = B.select_confirmed(S.LEDGER_PATH)
    assert picked is not None and picked[0].id == 2983, (
        "the un-parked runtime-data contract was never offered to the implementer")


# ── #4230: a runtime-root head that ASSERTS the loop may not run it is a guard ──
#
# #3027 took the runtime data root off the guard table for a good reason — no rail
# refuses bytes there — and that reason is about a DENIAL, so it says nothing about
# a CAPABILITY. A round cannot MUTATE the live root either: `round_data_root()`
# hands every rung that executes candidate code its own `home/lloyd-data`, and
# `worktree.py::HOME_LINK_SKIP` keeps the account's root out of the symlink farm, so
# the strongest witness a round can author over `~/lloyd-data/**` is a sandboxed copy
# its own in-sandbox test passes. When the marker's own value says no round/agent/
# scheduled run may perform the act, the contract is therefore unexecutable by the
# loop even though nothing forbids it — and dispatch was reading it as landable.
# #4009 spent its two unattended attempts on that reading on 2026-11-09 (two
# finished `backlog_implement` rows, both `not_met`, `landed: False`, and the first
# one's tail asking for "a non-executable-clause check on the dispatch side").

#: #4009's newest `backlog_triage` acceptance VERBATIM off the live merged ledger
#: (`~/.local/state/lloyd-automod/promotions.jsonl` beside its 202609/202610/202611
#: rotations; row ts 1794240382 = 2026-11-09T16:06Z, verdict `confirmed`, surface
#: `vault`), copied out with
#: `.venvs/lloyd/bin/python -c "from scripts.automod import state as S, backlog as B;
#: rows=S.ledger_rows_merged(S.LEDGER_PATH);
#: print([x for x in rows if x.get('item_id')==4009 and x.get('event')=='backlog_triage'][-1]['acceptance'])"`.
#: The two halves the new rule needs sit on OPPOSITE sides of this row's head cut, and
#: the read is what makes the row a guard: `_head_text` partitions on every separator in
#: `_HUMAN_ONLY_SEGMENTS`, so for this acceptance the head stops at the em dash before
#: "outside both the repo and the vault" and carries only the ROOT half
#: (`~/lloyd-data/_pipeline/vault-derived/kg.sqlite`, plus the `facts/` directory beside
#: it). The assertion half — `forbid the SUFFIX tier to any agent or scheduled run`,
#: which names `skills/entity-resolution-sweep/SKILL.md:59`/`:101` as the rail — is below
#: that cut, and `_asserts_no_round_can_perform` reads it from the marker onwards rather
#: than from the head. `test_the_runtime_root_head_that_asserts_no_round_may_run_it_is_a_guard`
#: asserts the measured cut, so this comment cannot rot into a claim about a ". " that
#: never cut anything.
ACC_4009_LIVE = (
    "human-only: — a person runs §4 steps 1-4 of "
    "`~/obsidian/backlog/data/suffix-safe-split-2026-11-09.md` (committed `d001086ff`, "
    "25,346 B) against the live store, because the merge writes "
    "`~/lloyd-data/_pipeline/vault-derived/kg.sqlite` and moves directories under "
    "`~/lloyd-data/_pipeline/vault-derived/facts/` — outside both the repo and the vault "
    "— and `skills/entity-resolution-sweep/SKILL.md:59`/`:101` forbid the SUFFIX tier to "
    "any agent or scheduled run. Done when a dated "
    "`entity-merges-applied-<date>-<ts>.json` exists whose parsed `tiers_allowed` "
    "contains `SUFFIX_SAFE`, whose merge list names only the 12 APPLY canonicals, and for "
    "which `revert-suffix-merges.py --applied <that report>` without `--apply` plans one "
    "op per applied pair. Reproduction: the JSON scan above must return >=1 hit instead "
    "of the 0 measured at 16:04Z, and `knowledge-health-<date>.md`'s merge-proposals row "
    "must drop from 25 (today: 46 days waiting) to 13 or 0.")

#: The assertion, in the spellings the live ledger actually carries, beside heads that
#: name the runtime root. Every string here is the live row's own wording (trimmed at
#: a segment terminator where the row runs on); the expected verdict is what
#: `_NO_ROUND_MAY_PERFORM` must answer for the ASSERTION half, which is the only half
#: these rows disagree about — their heads all name the root, so #3027's discard is
#: what made all six read as landable before #4230.
ASSERTION_SPELLINGS = (
    # (acceptance, is_human_only expected, what the row is)
    ("human-only: the restore command itself writes production "
     "`~/lloyd-data/research.db`, outside the repo and the vault, so no round may run it",
     True, "#3320: production research.db, `no round may run it`"),
    ("human-only: scripts/memory/link_stranded_entities.py --apply against "
     "~/lloyd-data/_pipeline/vault-derived/kg.sqlite (the target is runtime data outside "
     "the repo and the vault, and the script refuses any non-ATTENDED session class at "
     ":454/::486, so no round or autonomy task can perform it)",
     True, "#3656: `no round or autonomy task can perform it`"),
    ("human-only: removal of `~/lloyd-data/kg.sqlite` and "
     "`~/lloyd-data/_pipeline/workers.db` (both under `~/lloyd-data`, outside the repo "
     "and the vault — no round may delete them)",
     True, "#3109: `no round may delete them`"),
    ("human-only: ~/lloyd-data/eval/2258/rows.jsonl, ~/lloyd-data/eval/2258/launch-pass.sh "
     "and the new ~/lloyd-data/eval/2258/retry_baseline.json — all under ~/lloyd-data, "
     "plus ~10 h of calls on the already-serving engine at :8096, which no round may boot "
     "a second time",
     True, "#3852: `no round may boot a second time`"),
    ("human-only: the live store ~/lloyd-data/_pipeline/vault-derived/kg.sqlite and the "
     "run scripts/memory/link_stranded_entities.py --apply against it - a session "
     "permitted to write, outside a freeze, taking the script's own backup under "
     "~/lloyd-data/_pipeline/vault-derived/store-backups/",
     False, "#2757: names WHO may (a permitted session), never who may not"),
    ("human-only: the live store ~/lloyd-data/_pipeline/vault-derived/kg.sqlite, written "
     "by running scripts/memory/link_stranded_entities.py --min-facts 10 --sample 0 "
     "--apply --out <fresh jsonl> from a session permitted to write, outside a rebuild "
     "freeze, taking the script's own backup under "
     "~/lloyd-data/_pipeline/vault-derived/store-backups/; No automod round may run the "
     "write",
     False, "#2765: `No automod round may run the write` — the subject is `automod`, "
            "not `round`, and that narrowing is what keeps #2757/#2765 offered"),
)


@pytest.mark.parametrize("acceptance,expected,why", ASSERTION_SPELLINGS)
def test_the_assertion_set_covers_the_live_spellings_and_not_one_row(acceptance,
                                                                     expected, why):
    """#4230 clause 3: the rule is keyed on the assertion, over its observed
    spellings — not on one row and not on the path.

    The four True rows are the same shape as #4009 with different words, and the two
    False rows are the #3027 direction the item's own findings name as the trap:
    `RUNTIME_DATA_MARKERS:1315` names this very `kg.sqlite` and `:1317` says "then a
    person runs the apply", so any rule keyed on the path, or on a hands-word like
    `attended`/`apply`/`a person runs`, reddens them and un-parks nothing. What
    separates the two sets is whether the marker FORBIDS the run to the loop."""
    assert B.is_human_only(acceptance) is expected, f"{why}\n{acceptance[:90]!r}"


def test_the_runtime_root_head_that_asserts_no_round_may_run_it_is_a_guard(monkeypatch):
    """#4230 clause 1: #4009's live row, verbatim, is a guard now — and it is THIS rule
    that makes it one.

    Three premises, each asserted because a fixture that silently loses one stays green
    while proving nothing about the row it was copied from. (a) The head's root token is
    one #3027's discard swallows. (b) The head cut lands where the comment above says it
    does — after the root token, before the rail — so the row's two halves really do come
    from the two different reads. (c) With `_runtime_root_assertion_holds` stubbed off the
    verdict goes False: no other branch of `_names_a_guard` is carrying this row, which is
    the only way to show the guard is new rather than pre-existing. #4009 is the row that
    spent its two unattended attempts on 2026-11-09 in two `not_met` rounds."""
    assert B._under_runtime_data_root("~/lloyd-data/_pipeline/vault-derived/kg.sqlite"), (
        "the premise: the head's token is one #3027's discard swallows")
    assert "forbid the SUFFIX tier to any agent or scheduled run" in ACC_4009_LIVE, (
        "the fixture drifted away from the live row's assertion")

    head = B._head_text(ACC_4009_LIVE)
    assert "_pipeline/vault-derived/kg.sqlite" in head, (
        "the head no longer carries the root half the rule is keyed on")
    assert "entity-resolution-sweep" not in head, (
        f"the head reaches past the rail clause, so the row would be guarded by the "
        f"unlisted-repo-path branch and this node would pass without this rule: {head!r}")

    assert B._asserts_no_round_can_perform(ACC_4009_LIVE) is True
    assert B.is_human_only(ACC_4009_LIVE) is True, (
        "the row that cost #4009 its two unattended attempts reads landable again")
    assert B._names_a_guard(ACC_4009_LIVE) is True

    monkeypatch.setattr(B, "_runtime_root_assertion_holds", lambda acceptance: False)
    assert B.is_human_only(ACC_4009_LIVE) is False, (
        "the verdict came from a branch other than #4230's rule, so this node pins "
        "something the change did not do")


def test_the_runtime_root_rule_needs_both_halves_and_the_pinned_markers_stay_false():
    """#4230 clause 2: root + assertion is the guard; each half alone is #3027's answer.

    All five `RUNTIME_DATA_MARKERS` — including the emit-under-the-root head and
    "generate the file, then a person runs the apply", both of which name a real
    person and a real `--apply` — keep answering False with the new rule in force.
    Adding the assertion to #2983's head tips only that one, which is the direction
    the change is for. And the assertion with NO runtime root in the head stays
    False too: the rule does not widen onto repo or vault contracts."""
    for acceptance in RUNTIME_DATA_MARKERS:
        assert B.is_human_only(acceptance) is False, (
            f"#3027's pinned marker stopped being offered:\n{acceptance[:90]!r}")
    emit = RUNTIME_DATA_MARKERS[3]
    assert "NOISE_FLOOR_NOTE.draft.md" in emit, "the pinned emit row is fixture [3]"
    assert B.is_human_only(emit + " — no round may run the delete") is True, (
        "the same head with the assertion added is the class #4230 parks")
    assert B.is_human_only(
        "human-only: scripts/automod/backlog.py — no round may run the migration") is False, (
        "the assertion alone widened the rule onto an ordinary repo path")


def test_a_confirmed_clause_only_a_person_can_run_is_parked_end_to_end(isolated):
    """#4230 clause 4, end to end: verdict to owed entry to pool to dispatch pick.

    #4009's row beside #2983's emit row, which is the contrast the whole change has
    to survive: the parked item stays `draft` with a `decide` owed entry, never
    enters `ready_confirmed`'s pool, never appears as `select_confirmed`'s pick, and
    IS in `human_only_ids` — while the emit item moves to `up_next`, owes nothing,
    sits in the pool and is the pick. That sibling is why a node, not just the
    parametrised classifier check, is the pin: the three readers
    (`select_confirmed`, `human_only_ids`, the steward) all ask `is_human_only`, and
    a rule that over-parked would show up here and nowhere else."""
    parked = write_item(isolated, 4009, status="draft")
    offered = write_item(isolated, 2983, status="draft", days_old=50)
    emit = "human-only: ~/lloyd-data/_pipeline/research/behavioural_pairs/NOISE_FLOOR_NOTE.draft.md"

    assert B.record_verdict(B.item_by_id(4009), "confirmed", "the premise still holds",
                            acceptance=ACC_4009_LIVE) is not None
    assert B.record_verdict(B.item_by_id(2983), "confirmed", "the premise still holds",
                            acceptance=emit) is not None
    assert _fm(parked)["status"] == "draft", (
        "a clause no round may execute moved into the implement pool's status")
    assert _owed_kinds(4009) == ["decide"], (
        "parking it owes nobody a decision, so nothing ever comes back for it")
    assert _fm(offered)["status"] == "up_next", (
        "the emit-under-the-root item got parked beside it — #3027 clause 1 reversed")
    assert _owed_kinds(2983) == [], "and owes a decision nobody asked for"

    for iid, acc in ((4009, ACC_4009_LIVE), (2983, emit)):
        S.append_event({"event": "backlog_triage", "item_id": iid,
                        "verdict": "confirmed",
                        "check": "does a round produce the witness",
                        "evidence": "the round gets a sandboxed copy",
                        "acceptance": acc}, path=S.LEDGER_PATH)
    assert B.human_only_ids(S.LEDGER_PATH) == {4009: ACC_4009_LIVE}, (
        "the ledger readout the steward and autotriage consult disagrees with the "
        "classifier")
    pool = [i.id for i, _ in B.ready_confirmed(S.LEDGER_PATH)]
    assert 4009 not in pool, f"the unexecutable clause is still in the pool: {pool}"
    assert 2983 in pool, f"the emit item left the pool beside it: {pool}"
    for _ in range(3):
        picked = B.select_confirmed(S.LEDGER_PATH)
        assert picked is not None and picked[0].id == 2983, (
            "dispatch named the item whose clause it cannot execute: "
            f"{picked and picked[0].id}")


def test_the_runtime_root_exception_is_documented_and_sits_below_the_cited_lines():
    """#4230's two structural halves: the rule is discoverable from the predicate that
    applies it, and the new helper is defined BELOW the lines prose cites by number.

    The second half is why the branch this round resumes was gate-refused once
    (`SM_20261117_193757`, whose `tests` rung printed `5 of 12 failures are new in this
    round`, all of them citation-liveness nodes in `test_architecture_coverage_doc_claims.py`
    and `test_skill_stranded_ruled_sets.py`). Prose elsewhere in the repo names
    `scripts/automod/backlog.py:1439` (`WITNESS_ARTIFACT_DIR`) and `:1463`
    (`WITNESS_MAX_BYTES`) as ABSOLUTE line numbers and those nodes grade the cites against
    the file as it stands; the first cut of this rule went in beside `is_human_only`
    (`backlog.py:304`), more than a thousand lines above them, and reddened five of their
    nodes over a diff that had not touched the witness constants — every line below the
    insertion had simply moved. So a helper this module gains belongs below that block.

    Exactly two assertions, both behavioural. Whether the block's PROSE reads well is not
    a property a test can grade, and the module-comment half of this pin already exists
    next door in `test_the_module_comment_records_both_halves_of_the_runtime_root`."""
    doc = B._names_a_guard.__doc__ or ""
    assert "_runtime_root_assertion_holds" in doc and "#4230" in doc, (
        "`_names_a_guard` must point at the exception it applies (#4230)")

    src = Path(B.__file__).read_text(encoding="utf-8").splitlines()

    def _line_of(prefix: str) -> int:
        hits = [n for n, line in enumerate(src, 1) if line.startswith(prefix)]
        assert hits, f"no line starting {prefix!r} in the module"
        return min(hits)

    cited = _line_of("WITNESS_MAX_BYTES = ")
    assert cited == 1463, (
        f"the witness ceiling moved to {cited}, so the two prose cites this node defends "
        "need re-pointing and the ordering claim below is no longer the guard")
    helper = _line_of("def _runtime_root_assertion_holds(")
    assert helper > cited, (
        f"`_runtime_root_assertion_holds` is defined at {helper}, above the "
        f"witness-constant block at {cited} that prose cites by absolute line number — "
        "moving it up shifts `WITNESS_ARTIFACT_DIR`/`WITNESS_MAX_BYTES` and reddens five "
        "citation-liveness nodes unrelated to this rule (#4230)")


def test_the_module_comment_records_both_halves_of_the_runtime_root():
    """#3027 clause 4: the comment is the half a future triage pass reads, and the
    two facts it must carry pull opposite ways.

    It is NOT a denial rail — so it must not park the code half of a contract —
    AND it is not a surface a round can write either: `worktree.py::HOME_LINK_SKIP`
    keeps the account's data root out of the round's symlink farm and
    `round_data_root()` gives every rung that executes candidate code its own
    `home/lloyd-data`, so a clause ordering a RUN or an emit over runtime data
    writes a throwaway copy and passes its own in-sandbox test. Such a clause
    belongs under `HUMAN_CLAUSES`/`owed`, not in the acceptance head."""
    src = Path(B.__file__).read_text(encoding="utf-8")
    # The block that holds `_RUNTIME_DATA_ROOTS` and its comment: from the vault
    # constant it sits beside down to the predicate that reads it. Anchored on
    # both by real code, so the slice cannot silently drift somewhere empty.
    block = (src[src.index("_VAULT_GUARDED = "):src.index("def _names_a_guard")])
    for fact in ("_RUNTIME_DATA_ROOTS", "DENIED_GLOBS", "normalize"):
        assert fact in block, f"the runtime-root constant must record {fact}"
    doc = B._names_a_guard.__doc__ or ""
    for fact in ("HOME_LINK_SKIP", "round_data_root", "HUMAN_CLAUSES"):
        assert fact in doc, f"the _names_a_guard docstring must record {fact}"


def test_a_no_path_marker_dispatches_the_item_and_owes_no_decision(isolated):
    """#1909 clause 2: #1881's row, end to end — verdict to pool to dispatch.

    Before: `record_verdict` parked the confirmed item where it found it (`draft`)
    and minted a `decide` owed entry reading "its contract needs a path the loop
    may not write: human-only: not required", and `select_confirmed` skipped the
    row, so nothing on the board said the item was landable. Now it moves into
    the implement pool and is picked, and a sibling whose value DOES name
    config.yaml still parks with its decision — the marker still means something.
    """
    parked = write_item(isolated, 1882, status="draft")
    p = write_item(isolated, 1881, status="draft")
    acc = ("human-only: not required. Done when step-2a-ter-curation.md §1 and §5 both "
           "name the 32,768 B topic ceiling and the topic_size_error refusal")
    # The guard row used to name `knowledge_graph.write_enabled`, which #3391
    # clause 2 makes a tunable and therefore NOT a guard — `spec.py` says so in
    # so many words ("Dotted `write_gate`, NOT `knowledge_graph`:
    # `knowledge_graph.write_enabled` is a tunable a round may change"). It moved
    # to a key that sits under a denied prefix, so the sibling this node holds out
    # of the pool is still a real rail rather than a tokenising artifact.
    guard = "human-only: config.yaml (`mcp_servers.lloyd-mcp.disabled_tools` at line 214)"

    assert B.record_verdict(B.item_by_id(1881), "confirmed", "the premise still holds",
                            acceptance=acc) is not None
    assert B.record_verdict(B.item_by_id(1882), "confirmed", "the premise still holds",
                            acceptance=guard) is not None
    fm = _fm(p)
    assert fm["status"] == "up_next", "a contract naming no path is implementable work"
    assert O.entries_of(fm) == [], "no decision owed to anyone for a path no one named"
    parked_fm = _fm(parked)
    assert parked_fm["status"] == "draft", "a real guarded path still parks"
    assert _owed_kinds(1882) == ["decide"], "and still owes the decision it parks on"

    # The dispatch boundary: the ledger row the triage worker writes beside the
    # verdict is what `select_confirmed` and `human_only_ids` read.
    for iid, a in ((1881, acc), (1882, guard)):
        S.append_event({"event": "backlog_triage", "item_id": iid, "verdict": "confirmed",
                        "check": "grep -n '32768\\|topic_size_error' the skill doc",
                        "evidence": "both still missing", "acceptance": a},
                       path=S.LEDGER_PATH)
    assert B.human_only_ids(S.LEDGER_PATH) == {1882: guard}
    picked = B.select_confirmed(S.LEDGER_PATH)
    assert picked is not None and picked[0].id == 1881, \
        "the no-path item was still skipped by the dispatch filter"


def test_a_held_path_that_names_no_path_is_never_owed(isolated):
    """#1909 clause 3: #1843's `apply \\`None\\`: None`, from 2026-09-29T18:20:20Z.

    The finalizer reported `{"path": "None", "reason": "None"}` — the word, not
    JSON null — so the old `if not rel` guard saw a truthy four-character string,
    wrote it into the item's `human_paths`, and the board gained an owed entry of
    kind `path` that names no file: nothing an owed-check ruling can act on. A
    placeholder value is dropped where it is reported, both at the item write and
    at the landing sweep's reader of the same report, and a real path reported
    beside the placeholders is still owed exactly once, reason and all.
    """
    p = write_item(isolated, 1843, status="done")
    placeholders = [{"path": "None", "reason": "None"}, {"path": "", "reason": "x"},
                    {"path": None, "reason": None}, {"path": "n/a", "reason": ""}]
    assert B.record_human_paths(1843, placeholders, round_id="SM_1843") == []
    fm = _fm(p)
    assert not fm.get("human_paths"), "no path was written to the item either"
    assert O.entries_of(fm) == []
    assert B.human_paths_owed(placeholders + ["", "null"]) == []

    assert B.record_human_paths(1843, placeholders + [
        {"path": "config.yaml", "reason": "needs a new key"}], round_id="SM_1843") \
        == ["config.yaml"]
    assert [e["what"] for e in O.entries_of(_fm(p))] == ["apply `config.yaml`: needs a new key"]
    assert _owed_kinds(1843) == ["path"]
    # The sweep reads the same report off the ledger through the same renderer,
    # so the two producers cannot disagree about the entry text and stack a
    # near-duplicate past `add_owed`'s dedupe.
    assert B.human_paths_owed([{"path": "None", "reason": "None"},
                               {"path": "config.yaml", "reason": "needs a new key"}]) \
        == ["apply `config.yaml`: needs a new key"]


def test_the_implementer_prompt_has_a_vault_route_and_renders_the_surface(isolated, monkeypatch):
    write_item(isolated, 2, status="up_next")   # confirmed items sit in the implement pool
    S.append_event({"event": "backlog_triage", "item_id": 2, "verdict": "confirmed",
                    "surface": "vault", "check": "ls", "evidence": "e",
                    "acceptance": "skills/foo/SKILL.md names the new step"}, path=S.LEDGER_PATH)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, "free"))

    async def fake(prompt, **kw):
        fake.prompt = prompt
        S.append_event({"event": "vault_land", "ok": True, "item_id": 2, "commit": "abc1234def"},
                       path=S.LEDGER_PATH)
        return {"text": "landed the skill edit\n\nSPAWNED: none\n", "session_id": "s",
                "stop_reason": "stop", "num_turns": 4, "errors": []}
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    out = asyncio.run(I.execute(_Item()))
    assert "Surface: vault" in fake.prompt
    # `automod_vault_land` and the frontend scope moved to the skill the
    # prompt names (cut 4); `test_prompt_pacing_and_ordering` pins them
    # there under `live_vault`.
    assert "automod-change-own-code" in fake.prompt
    ev = [e for e in S.read_events(path=S.LEDGER_PATH)
          if e.get("event") == "backlog_implement" and e.get("phase") == "finished"][-1]
    assert ev["vault_commits"] == ["abc1234def"] and ev["surface"] == "vault"
    assert out["summary"].endswith("vault commit abc1234d")


def test_a_human_can_grant_a_second_attempt_and_only_one(isolated):
    """#278's first attempt found web/** denied; the block was lifted the same
    evening. A second attempt is a human's call — and once made, it is one
    attempt again, not an open door."""
    write_item(isolated, 2)
    _confirm(2)
    S.append_event({"event": "backlog_implement", "item_id": 2, "phase": "started"}, path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": 2, "phase": "finished"}, path=S.LEDGER_PATH)
    assert B.select_confirmed(S.LEDGER_PATH) is None
    with pytest.raises(ValueError, match="reason"):
        B.reopen_item(2, "", ledger=S.LEDGER_PATH)
    out = B.reopen_item(2, "web/src is in scope now", ledger=S.LEDGER_PATH)
    assert out["reopened"]
    item, _ = B.select_confirmed(S.LEDGER_PATH)
    assert item.id == 2
    assert "reopened for a second automod attempt" in " ".join(item.path.read_text().split())
    S.append_event({"event": "backlog_implement", "item_id": 2, "phase": "started"}, path=S.LEDGER_PATH)
    assert B.select_confirmed(S.LEDGER_PATH) is None, "one more attempt, not unlimited"
    with pytest.raises(ValueError, match="no implement attempt"):
        B.reopen_item(99, "never attempted", ledger=S.LEDGER_PATH)


# ===========================================================================
# A round left open by a turn that died at its budget
# ===========================================================================

def _reaper_env(monkeypatch, tmp_path, *, worktree=True, busy=(), current=None, observed=True,
                closes_worktree=False, rounds=()):
    """`observed` is `autocode.inner_voice`: the grace exists only while an
    observer could still rescue the round.

    `closes_worktree` (with `rounds=`, the ids whose worktrees exist) makes the map
    PER ROUND and the stubbed close take that round's tree with it, which is what the real
    close does — `round.abort` is `W.remove(round_id, keep_branch=True)` followed by the
    event, so a round that was just closed has no tree. Nodes that assert what the BOARD
    does after a reap need it: #3600's unfinished-round predicate reads worktree existence,
    and one directory standing in for every round models a close that never happened, which
    would make every reaped item look mid-round. A round named by the test but absent from
    `rounds` has no tree, which is the real shape of a promoted-and-landed one. Nodes that
    read the tree after the reap to check something the close preserved take the default,
    which leaves one shared directory standing.
    """
    from scripts.automod import round as R, worktree as W
    import app.sessions_io as sio
    monkeypatch.setattr(C, "source_inner_voice", lambda source, default=True: observed)
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    aborted: list[str] = []
    import shutil
    if closes_worktree:
        root = tmp_path / "wts"
        if worktree:
            for _rid in rounds:
                (root / _rid).mkdir(parents=True, exist_ok=True)

        def _wt(rid):
            return root / rid

        def _abort(rid, reason=""):
            aborted.append(rid)
            shutil.rmtree(root / rid, ignore_errors=True)   # `W.remove`'s half of a close
            return {"aborted": rid}
    else:
        wt = tmp_path / "wt"
        if worktree:
            wt.mkdir(exist_ok=True)
        else:
            shutil.rmtree(wt, ignore_errors=True)

        def _wt(rid):
            return wt

        def _abort(rid, reason=""):
            aborted.append(rid)
            return {"aborted": rid}

    monkeypatch.setattr(R, "abort", _abort)
    monkeypatch.setattr(W, "worktree_path", _wt)
    monkeypatch.setattr(sio, "active_sessions_snapshot", lambda: [{"session_id": s} for s in busy])
    monkeypatch.setattr(S, "read_current", lambda: current)
    return aborted


def _finished(round_id="SM_X", session="s1", item=2):
    S.append_event({"event": "backlog_implement", "item_id": item, "phase": "finished",
                    "round_id": round_id, "session_id": session, "stop_reason": "max_turns"},
                   path=S.LEDGER_PATH)


def test_reaper_closes_a_round_left_open_after_the_grace(isolated, monkeypatch, tmp_path):
    import time as _t
    write_item(isolated, 2)
    aborted = _reaper_env(monkeypatch, tmp_path)
    _finished()
    later = _t.time() + _PAST_ANY_GRACE + 1
    assert I.reap_abandoned_rounds(now=later) and aborted == ["SM_X"]
    ev = S.read_events(path=S.LEDGER_PATH)[-1]
    assert ev["event"] == "round_abandoned" and ev["branch"] == "automod/SM_X" and ev["item_id"] == 2
    assert "automod/SM_X" in next(isolated.glob("2-*.md")).read_text()
    assert I.reap_abandoned_rounds(now=later) == [], "reaped once, not on every tick"


def test_reaper_is_not_the_first_responder(isolated, monkeypatch, tmp_path):
    """#278 was rescued by the observer's ambient follow-up two minutes after
    the cut-off. Within the grace, or while its session is mid-turn, the
    round is somebody else's to finish."""
    import time as _t
    write_item(isolated, 2)
    aborted = _reaper_env(monkeypatch, tmp_path, busy=("s1",))
    _finished()
    assert I.reap_abandoned_rounds(now=_t.time() + 60) == [] and aborted == []
    assert I.reap_abandoned_rounds(now=_t.time() + _PAST_ANY_GRACE + 1) == [], "session busy"


def test_reaper_leaves_landed_observed_and_cleaned_rounds_alone(isolated, monkeypatch, tmp_path):
    import time as _t
    later = _t.time() + _PAST_ANY_GRACE + 1
    aborted = _reaper_env(monkeypatch, tmp_path, current={"round_id": "SM_OBS", "state": "observing"})
    _finished("SM_LANDED"); S.append_event({"event": "promoted", "round_id": "SM_LANDED"}, path=S.LEDGER_PATH)
    _finished("SM_OBS")
    assert I.reap_abandoned_rounds(now=later) == [] and aborted == []
    aborted2 = _reaper_env(monkeypatch, tmp_path, worktree=False)
    _finished("SM_GONE")
    assert I.reap_abandoned_rounds(now=later) == [] and aborted2 == [], "already cleaned up"


@pytest.mark.parametrize("observed", [False, True])
def test_a_round_left_open_is_reaped_at_turn_end_observed_or_not(isolated, monkeypatch, tmp_path,
                                                                  observed):
    """No ambient follow-up can come — with the observer off (2026-09-12) or on:
    since R2 (2026-09-24) its only LLM judgment runs BEFORE the turn ends. The
    20-minute grace only held the loop closed — 15 rounds in a week waited a
    median 26 minutes for a rescue that could not arrive — so switching the
    observer back on for autocode (2026-09-25) must not bring it back."""
    import time as _t
    write_item(isolated, 2)
    aborted = _reaper_env(monkeypatch, tmp_path, observed=observed, busy=("s1",))
    _finished()
    assert I.reap_abandoned_rounds(now=_t.time() + 1) == [], "its own session still reads busy"
    out = I.reap_abandoned_rounds(now=_t.time() + 1, finished_session="s1")
    assert [r["round_id"] for r in out] == ["SM_X"] and aborted == ["SM_X"]
    assert "nothing the reaper could rescue" in out[0]["reason"]


def test_the_grace_does_not_follow_inner_voice(monkeypatch):
    """#1015 inverted `source_inner_voice`'s fallback to False, and the grace
    used to be its second reader. It reads its own key now, default 0, so the
    observer can be switched on without re-arming a wait for nothing."""
    for cfg in ({"autocode": {"inner_voice": False}}, {"autocode": {}}, {},
                {"autocode": {"inner_voice": True}}):
        monkeypatch.setattr(I, "_source_cfg", lambda name, cfg=cfg: cfg.get(name, {}))
        assert I._abandon_grace_seconds() == 0, cfg
    monkeypatch.setattr(I, "_source_cfg", lambda name: {"abandon_grace_seconds": 300})
    assert I._abandon_grace_seconds() == 300
    monkeypatch.setattr(I, "_source_cfg", lambda name: {"abandon_grace_seconds": "junk"})
    assert I._abandon_grace_seconds() == 0


@pytest.mark.parametrize("marker", ["gate", "land"])
def test_a_round_with_a_running_gate_or_landing_is_never_reaped(isolated, monkeypatch, tmp_path, marker):
    """The two things the grace was silently protecting. A turn that called
    `automod_land` ends at once while the detached promoter waits up to 15
    minutes for idle — reaping it then would abort a round mid-landing."""
    import os
    import time as _t
    write_item(isolated, 2)
    aborted = _reaper_env(monkeypatch, tmp_path, observed=False)
    _finished()
    # #3926: a *.running marker now counts as live only when the pid at it
    # is an automod process. These fixtures plant a live pid that is not one
    # (this pytest process, or pid 1), and identity is not their subject —
    # tests/test_automod_marker_identity.py pins that leg. Liveness here stays
    # what it was: `pid_alive`, so a dead pid still reads stale.
    monkeypatch.setattr(S, "marker_pid_is_live",
                        lambda pid, started_at=None: S.pid_alive(pid))
    write = S.write_gate_marker if marker == "gate" else S.write_land_marker
    write("SM_X", pid=os.getpid())
    later = _t.time() + _PAST_ANY_GRACE + 1
    assert I.reap_abandoned_rounds(now=later, finished_session="s1") == [] and aborted == []
    # A marker whose process is dead protects nothing.
    write("SM_X", pid=2 ** 22 + 12345)
    assert [r["round_id"] for r in I.reap_abandoned_rounds(now=later)] == ["SM_X"]


def test_execute_reaps_the_round_its_turn_left_open(isolated, monkeypatch, tmp_path):
    """End to end through `execute`: the turn opens a round, ends without
    landing or aborting, and the round is closed before `execute` returns."""
    write_item(isolated, 2, status="up_next")
    _confirm(2)
    aborted = _reaper_env(monkeypatch, tmp_path, observed=False)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, "free"))
    base = _fake_turn("Gated; ran out of room before landing.", stop_reason="stop")

    async def turn(prompt, **kw):
        S.append_event({"event": "round_start", "round_id": "SM_T"}, path=S.LEDGER_PATH)
        return await base(prompt, **kw)
    monkeypatch.setattr(C, "run_prompt_in_session", turn)

    out = asyncio.run(I.execute(_Item({"max_turns": 100})))
    assert out["round_id"] == "SM_T" and aborted == ["SM_T"]
    rows = [(e["event"], e.get("phase")) for e in S.read_events(path=S.LEDGER_PATH)
            if e["event"] in ("backlog_implement", "round_abandoned")]
    assert rows.index(("round_abandoned", None)) > rows.index(("backlog_implement", "finished"))


def test_a_landing_owns_its_marker_and_a_dry_run_leaves_it_alone(monkeypatch, tmp_path):
    """`round.land` holds the marker for its whole life and clears only its
    own — `_land_detached` wrote the child's pid first, and a dry run beside a
    real landing must not clear the real one's."""
    import os
    from scripts.automod import round as R
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path)
    # #3926: a *.running marker now counts as live only when the pid at it is an
    # automod process. This test's landing is `R.land` in-process, so the pid on
    # its own marker is this pytest's, and identity is not the subject here —
    # tests/test_automod_marker_identity.py pins that leg. Liveness stays what it
    # was: `pid_alive`, so a dead pid still reads stale.
    monkeypatch.setattr(S, "marker_pid_is_live",
                        lambda pid, started_at=None: S.pid_alive(pid))
    seen = {}

    def promote(round_id, wt, base, **kw):
        seen["marker"] = S.land_in_progress(round_id)
        return {"promoted": True}
    monkeypatch.setattr(R.P, "promote", promote)
    monkeypatch.setattr(R.W, "remove", lambda *a, **k: None)
    monkeypatch.setattr(R.S, "Lock", lambda *a, owner="": type("L", (), {
        "acquire": lambda self: self, "acquire_wait": lambda self, *a, **k: self,
        "release": lambda self: None})())
    monkeypatch.setattr(S, "require_enabled", lambda *a, **k: None)
    # The chamber is production's business, not this test's — and stubbing the
    # WAIT alone was not enough. `_land_lock` re-reads `current.json` after it
    # takes the lock and loops while that says `observing`; with the wait a
    # no-op and the lock a fake that always acquires, the loop had no brake,
    # and `S.read_current` was reading the LIVE state dir (see
    # `test_automod_hardening.isolated_state`). So this test ran for as long as
    # production's newest promotion was under observation: 822 s on
    # 2026-09-18, inside the gate's tests rung as well as outside it.
    monkeypatch.setattr(R.P, "wait_for_settle", lambda **k: None)
    monkeypatch.setattr(S, "read_current", lambda: None)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    import signal
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}
    (tmp_path / "SM_L").mkdir()
    (tmp_path / "SM_L" / "gate.json").write_text(json.dumps({"ok": True, "base": "b" * 40}))
    R.land("SM_L")
    assert seen["marker"]["pid"] == os.getpid() and S.read_land_marker("SM_L") is None
    # A landing that is over gives back the signal handlers it took. Left
    # installed, the next SIGTERM this process receives — a model `pkill`ing
    # its own pytest — is recorded as `land_failed` for SM_L, in whatever
    # ledger `S.LEDGER_PATH` names by then.
    assert {sig: signal.getsignal(sig) for sig in before} == before
    S.write_land_marker("SM_L", pid=os.getppid())
    with pytest.raises(RuntimeError, match="already running"):
        R.land("SM_L")
    R.land("SM_L", dry_run=True)
    assert S.read_land_marker("SM_L")["pid"] == os.getppid(), "a dry run cleared a real landing's marker"


# ===========================================================================
# A round killed by breakage it did not write keeps the item's attempt
# ===========================================================================

def _blocked_round(item_id, round_id, *, external=True, rung="preflight",
                   stop_reason="stop"):
    """One implement attempt that ended at the gate, and the gate rung that
    ended it.

    `preflight` by default: since 2026-09-24 the `tests` rung passes on
    failures that predate the round instead of flagging them external, so a
    dirty or moved live tree is today's shape of an external block. A
    historical `tests` row carrying the flag is still read the same way
    (`test_a_historical_red_tree_row_still_keeps_the_attempt`).

    `stop_reason` is written because the real producer always writes it: a
    turn that reached the gate and reported back has one, and an event without
    it is a different shape entirely (see `_never_ran`).

    The gate row is written BEFORE the `finished` row: the turn saw the
    verdict it ended on. A refusal that arrives after its turn ended is a
    verdict the author never saw, and is `incomplete` rather than `spent`
    (`backlog._verdict_unseen`, 2026-12-24).
    """
    S.append_event({"event": "backlog_implement", "item_id": item_id,
                    "phase": "started"}, path=S.LEDGER_PATH)
    ev = {"event": "gate", "round_id": round_id, "rung": rung, "ok": False,
          "detail": "pytest failed"}
    if external:
        ev["external_blocker"] = True
        ev["external_failures"] = ["tests/test_guardian_speak.py::test_alert_dispatches_voice_by_default"]
    S.append_event(ev, path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": item_id,
                    "phase": "finished", "round_id": round_id,
                    "stop_reason": stop_reason, "num_turns": 40}, path=S.LEDGER_PATH)


def test_a_round_blocked_by_pre_existing_breakage_does_not_spend_the_attempt(isolated):
    """2026-09-08, exactly. Three rounds aborted at the `tests` rung on three
    failures that reproduced on their own pristine base, and because any
    finished round counted as the item's one attempt, #361, #370 and #376
    became unreachable. The fix landed seven hours later and nothing went back
    for any of them."""
    write_item(isolated, 361)
    _confirm(361)
    _blocked_round(361, "SM_20260908_065238")

    assert "SM_20260908_065238" in B.externally_blocked_rounds(S.LEDGER_PATH)
    assert 361 not in B.implemented_ids(S.LEDGER_PATH)
    pair = B.select_confirmed(S.LEDGER_PATH)
    assert pair is not None and pair[0].id == 361, (
        "an item whose round was killed by breakage it did not write must come back"
    )


def test_a_historical_red_tree_row_still_keeps_the_attempt(isolated):
    """Ledger rows written before the tests rung stopped flagging a red tree
    are read exactly as they were: the backlog logic did not change, only
    what the gate writes."""
    write_item(isolated, 369)
    _confirm(369)
    _blocked_round(369, "SM_HIST", rung="tests")
    assert "SM_HIST" in B.externally_blocked_rounds(S.LEDGER_PATH)
    assert 369 not in B.implemented_ids(S.LEDGER_PATH)


def test_a_round_that_really_failed_still_spends_the_attempt(isolated):
    """The counterfactual, and the whole reason the flag is written by the gate
    rather than inferred from 'the round aborted'. A gate failure with no
    external verdict is the round's own."""
    write_item(isolated, 362)
    _confirm(362)
    _blocked_round(362, "SM_R2", external=False)

    assert B.externally_blocked_rounds(S.LEDGER_PATH) == set()
    assert 362 in B.implemented_ids(S.LEDGER_PATH)
    assert B.select_confirmed(S.LEDGER_PATH) is None


def test_the_last_tests_rung_decides_not_the_first(isolated):
    """A round is gated, fixed and re-gated. An external failure followed by a
    real one is a round that broke something — it must not keep the exemption
    its first attempt earned."""
    write_item(isolated, 363)
    _confirm(363)
    _blocked_round(363, "SM_R3", external=True)
    # The re-gate inside the same turn: its refusal precedes the turn's end.
    external, finished = S.read_events(path=S.LEDGER_PATH)[-2:]
    S.append_event({"event": "gate", "round_id": "SM_R3", "rung": "tests",
                    "ok": False, "detail": "pytest failed",
                    "ts": (float(external["ts"]) + float(finished["ts"])) / 2},
                   path=S.LEDGER_PATH)

    assert B.externally_blocked_rounds(S.LEDGER_PATH) == set()
    assert 363 in B.implemented_ids(S.LEDGER_PATH)


def test_a_passing_re_gate_also_clears_the_exemption(isolated):
    """The same rule from the other side: a round that went on to pass its
    tests rung is not externally blocked, whatever its first attempt said."""
    write_item(isolated, 364)
    _confirm(364)
    _blocked_round(364, "SM_R4", external=True)
    S.append_event({"event": "gate", "round_id": "SM_R4", "rung": "tests",
                    "ok": True, "detail": "2695 passed"}, path=S.LEDGER_PATH)

    assert B.externally_blocked_rounds(S.LEDGER_PATH) == set()
    assert 364 in B.implemented_ids(S.LEDGER_PATH)


def test_preflight_live_tree_conditions_also_grant_the_exemption(isolated):
    """#447. A round lives an hour; an uncommitted edit in production can
    outlast it. That round polled `git status` for half an hour, filed the
    finding, ran both evals and aborted per the two-strikes rule — and lost 587
    lines because the refusal counted as its item's one attempt. The condition
    is the live tree's, not the diff's."""
    write_item(isolated, 365)
    _confirm(365)
    _blocked_round(365, "SM_R5", external=True, rung="preflight")

    assert "SM_R5" in B.externally_blocked_rounds(S.LEDGER_PATH)
    assert 365 not in B.implemented_ids(S.LEDGER_PATH)


def test_an_empty_diff_is_the_rounds_own_failure(isolated):
    """The counterfactual that keeps the preflight exemption honest: "no
    changes to promote" is also a preflight failure, and it is entirely the
    round's. It carries no flag, so it spends the attempt."""
    write_item(isolated, 368)
    _confirm(368)
    _blocked_round(368, "SM_R6", external=False, rung="preflight")

    assert B.externally_blocked_rounds(S.LEDGER_PATH) == set()
    assert 368 in B.implemented_ids(S.LEDGER_PATH)


def test_the_free_re_offers_are_capped(isolated):
    """`select_confirmed` takes the oldest ready item, so an item re-offered
    without bound would be re-picked every round for as long as the tree stayed
    red, starving everything behind it. A tree red across four rounds is an
    incident nobody is handling."""
    write_item(isolated, 366)
    _confirm(366)
    for n in range(B.EXTERNAL_RETRY_CAP):
        _blocked_round(366, f"SM_CAP{n}")
        assert 366 not in B.implemented_ids(S.LEDGER_PATH), f"re-offer {n + 1} should be free"
    _blocked_round(366, "SM_CAP_LAST")
    assert 366 in B.implemented_ids(S.LEDGER_PATH), "past the cap it is spent like any other"


def test_a_human_reopen_still_wins_over_the_cap(isolated):
    """The two exemptions are independent: `reopen_item` is a decision and does
    not consult the automatic one."""
    write_item(isolated, 367)
    _confirm(367)
    for n in range(B.EXTERNAL_RETRY_CAP + 2):
        _blocked_round(367, f"SM_H{n}")
    assert 367 in B.implemented_ids(S.LEDGER_PATH)
    B.reopen_item(367, "the blocker was fixed", ledger=S.LEDGER_PATH)
    assert 367 not in B.implemented_ids(S.LEDGER_PATH)


def test_a_human_reopen_starts_the_attempt_count_over(isolated):
    """`reopen_item` reset only the latest row: the reopened item's first new
    round read `n = 6`, and every re-offer cap was already spent by the
    history the reopen was meant to forgive."""
    write_item(isolated, 368)
    _confirm(368)
    for n in range(B.EXTERNAL_RETRY_CAP + 2):
        _blocked_round(368, f"SM_R{n}")
    B.reopen_item(368, "the red tree is fixed", ledger=S.LEDGER_PATH)
    _blocked_round(368, "SM_AFTER")
    assert B.implement_outcomes(S.LEDGER_PATH)[368][0] == "external", "one external block after a reopen"


# ===========================================================================
# One automatic second life: a spent item goes back through triage once
# ===========================================================================

def _spent_after_review(item_id, round_id="SM_SP", *, tags=None):
    """A confirmed item whose one attempt the review rung refused twice on
    clause 2 — the review-disagreement spend."""
    _confirm(item_id)
    if tags:
        B.tag_item(item_id, add=tuple(tags))
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "started"},
                   path=S.LEDGER_PATH)
    for head in ("a" * 40, "b" * 40):
        S.append_event({"event": "review", "round_id": round_id, "item_id": item_id, "ok": True,
                        "blocking": True, "head": head, "findings": "clause 2 has no test across the seam",
                        "clauses": [{"clause": 1, "verdict": "met"},
                                    {"clause": 2, "verdict": "unmet", "note": "no seam test"}]},
                       path=S.LEDGER_PATH)
    S.append_event({"event": "gate", "round_id": round_id, "rung": "review", "ok": False,
                    "review_retry": True, "review_findings": "clause 2 has no test across the seam"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "finished",
                    "round_id": round_id, "stop_reason": "stop", "num_turns": 60}, path=S.LEDGER_PATH)


def test_a_first_spend_is_sent_back_through_triage_with_its_refusal(isolated):
    p = write_item(isolated, 900, name="Seam thing")
    _spent_after_review(900, tags=(B.NEEDS_HUMAN_TAG, "review-disagreement", "spawned-by-triage"))
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[900]
    assert verdict == "spent" and detail.startswith("review disagreement")
    out = B.retriage_spent_items(S.LEDGER_PATH)
    assert [r["item_id"] for r in out] == [900]
    fm = yaml.safe_load(p.read_text().split("---")[1])
    assert fm["status"] == "draft" and B.RETRIAGE_TAG in fm["tags"]
    assert B.NEEDS_HUMAN_TAG not in fm["tags"] and "review-disagreement" not in fm["tags"]
    ev = S.read_events(path=S.LEDGER_PATH)[-1]
    assert ev["event"] == "backlog_retriage" and ev["round_id"] == "SM_SP"
    assert "no test across the seam" in ev["findings"]
    assert ev["clauses"][1] == {"clause": 2, "verdict": "unmet", "note": "no seam test"}
    assert ev["unmet_twice"] == [2]


def _deferred_to(item_id, blocker_id, round_id="SM_DEF"):
    """#1069's first round: refused at preflight for a path no round could
    write, a blocker filed for that, the clause deferred to it."""
    _confirm(item_id)
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "gate", "round_id": round_id, "rung": "preflight", "ok": False,
                    "detail": "paths outside the writable set: ['prompt_surface.py']"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "finished",
                    "round_id": round_id, "stop_reason": "stop", "num_turns": 80,
                    "outcome": {"landed": False, "acceptance": "deferred", "summary": "",
                                "deferred_to": [blocker_id], "spawned": [blocker_id],
                                "clause_outcomes": [{"clause": 1, "outcome": "deferred",
                                                     "evidence": "preflight",
                                                     "deferred_to": [blocker_id]}]}},
                   path=S.LEDGER_PATH)


def test_an_item_deferred_to_an_open_blocker_waits_for_it_before_its_second_triage(isolated):
    """#1069, 2026-09-18. Deferred to #1242 at 15:33Z; re-triaged at 15:58Z on
    a tree that still had the obstacle, so triage wrote `human-only:` citing
    #1242; #1242 landed at 17:43Z and nothing would ever read #1069 again."""
    write_item(isolated, 1069)
    blocker = write_item(isolated, 1242, name="Blocker", status="up_next")
    _deferred_to(1069, 1242)
    assert B.implement_outcomes(S.LEDGER_PATH)[1069][0] == "spent"
    assert B.retriage_spent_items(S.LEDGER_PATH) == [], "re-triaged under its own open blocker"
    # The blocker lands (or is retired — any close releases the item).
    B.update_frontmatter(blocker, {"status": "done"})
    assert [r["item_id"] for r in B.retriage_spent_items(S.LEDGER_PATH)] == [1069]


def test_a_deferral_to_itself_or_to_a_closed_item_holds_nothing(isolated):
    """Two of that day's outcomes deferred to their own id."""
    write_item(isolated, 1234)
    _deferred_to(1234, 1234)
    assert [r["item_id"] for r in B.retriage_spent_items(S.LEDGER_PATH)] == [1234]
    write_item(isolated, 1300)
    write_item(isolated, 1301, name="Closed blocker", status="done")
    _deferred_to(1300, 1301, round_id="SM_DEF2")
    assert [r["item_id"] for r in B.retriage_spent_items(S.LEDGER_PATH)] == [1300]


def test_a_retriaged_item_is_untriaged_and_unattempted_again(isolated):
    p = write_item(isolated, 901)
    _spent_after_review(901, tags=("spawned-by-triage",))
    B.update_frontmatter(p, {"acceptance_clauses": ["the refused one", "a second refused demand"],
                             "human_clauses": ["Alan audits it"]})
    B.retriage_spent_items(S.LEDGER_PATH)
    fm = yaml.safe_load(p.read_text().split("---")[1])
    assert "acceptance_clauses" not in fm and "human_clauses" not in fm, (
        "front matter wins in acceptance_clauses_of, so a prose-only re-confirmation "
        "would inherit the contract that was just refused")
    assert S.read_events(path=S.LEDGER_PATH)[-1]["previous_clauses"] == ["the refused one", "a second refused demand"]
    assert 901 not in B.triaged_ids(S.LEDGER_PATH)
    assert 901 not in B.confirmed_verdicts(S.LEDGER_PATH)
    assert 901 not in B.implement_outcomes(S.LEDGER_PATH), "the attempt count starts over"
    assert B.review_events_for_item(S.LEDGER_PATH, 901) == [], "the old contract's reviews"
    assert B.select_candidate(S.LEDGER_PATH).id == 901, "released from quarantine into the pool"
    moved = B.reconcile_statuses(S.LEDGER_PATH)
    assert all(m["item_id"] != 901 for m in moved), "the reconciler does not park it again"
    fm = yaml.safe_load(next(isolated.glob("901-*.md")).read_text().split("---")[1])
    assert fm["status"] == "draft" and B.NEEDS_HUMAN_TAG not in fm["tags"]
    # The second triage confirms a new contract; the item is implementable again.
    _confirm(901, acceptance="the smaller contract")
    item, ev = B.select_confirmed(S.LEDGER_PATH)
    assert item.id == 901 and ev["acceptance"] == "the smaller contract"


def test_the_second_spend_is_a_humans(isolated):
    write_item(isolated, 902)
    _spent_after_review(902)
    B.retriage_spent_items(S.LEDGER_PATH)
    _spent_after_review(902, round_id="SM_SP2")
    assert B.implement_outcomes(S.LEDGER_PATH)[902][0] == "spent"
    assert B.retriage_spent_items(S.LEDGER_PATH) == [], "RETRIAGE_CAP is one"
    want = B.desired_statuses(S.LEDGER_PATH)[902]
    assert want[0] == "draft" and want[2] is True, "parked needs-human, as before"


def test_landings_umbrellas_and_rounds_in_flight_are_never_retriaged(isolated):
    # A landed `met` item still owing human clauses: spent, and a person's.
    write_item(isolated, 903)
    _landed(903, "SM_L903", "c" * 40, outcome={"landed": True, "acceptance": "met"})
    # An umbrella: `unfold_spent_umbrellas` owns it.
    write_item(isolated, 904)
    _spent_after_review(904, round_id="SM_U")
    B.update_frontmatter(next(isolated.glob("904-*.md")), {"members": [1, 2]}, add_tags=("umbrella",))
    # A turn in flight reads `spent` too.
    write_item(isolated, 905)
    _confirm(905)
    S.append_event({"event": "backlog_implement", "item_id": 905, "phase": "started"}, path=S.LEDGER_PATH)
    outcomes = B.implement_outcomes(S.LEDGER_PATH)
    assert all(outcomes[i][0] == "spent" for i in (903, 904, 905))
    assert B.retriage_spent_items(S.LEDGER_PATH) == []


def test_retriage_can_be_switched_off_and_housekeeping_reads_the_switch(isolated, monkeypatch):
    write_item(isolated, 906)
    _spent_after_review(906)
    assert B.retriage_spent_items(S.LEDGER_PATH, enabled=False) == []
    seen = {}
    _housekeeping_counter(monkeypatch)
    monkeypatch.setattr(B, "retriage_spent_items", lambda ledger, **kw: seen.update(kw) or [])
    monkeypatch.setattr(B, "release_held_confirmations", lambda *a, **k: [])
    I._housekeeping({"retriage_spent": False})
    assert seen == {"enabled": False}


def _disagreement_turn(monkeypatch, item_id, round_id):
    """A turn whose round the review rung refused twice on clause 2."""
    base = _fake_turn("Refused twice on clause 2.", stop_reason="stop")

    async def turn(prompt, **kw):
        S.append_event({"event": "round_start", "round_id": round_id}, path=S.LEDGER_PATH)
        for head in ("a" * 40, "b" * 40):
            S.append_event({"event": "review", "round_id": round_id, "item_id": item_id, "ok": True,
                            "blocking": True, "head": head, "findings": "no seam test",
                            "clauses": [{"clause": 2, "verdict": "unmet"}]}, path=S.LEDGER_PATH)
        S.append_event({"event": "gate", "round_id": round_id, "rung": "review", "ok": False,
                        "review_retry": True, "review_findings": "no seam test"}, path=S.LEDGER_PATH)
        return await base(prompt, **kw)
    monkeypatch.setattr(C, "run_prompt_in_session", turn)


@pytest.mark.parametrize("retriaged_before", [False, True])
def test_a_review_disagreement_escalates_after_the_finished_row(isolated, monkeypatch, tmp_path,
                                                                retriaged_before):
    """The escalation read `implement_outcomes` before the `finished` row was
    written, when the latest row was `started` and its detail empty — so it
    never fired (zero `review_escalated` rows on the live ledger). Through
    `execute` now; and while the automatic second life is owed nobody is
    told they are needed."""
    from scripts.automod import promote as P
    write_item(isolated, 930, status="up_next")
    _confirm(930)
    if retriaged_before:
        S.append_event({"event": "backlog_retriage", "item_id": 930, "ts": 1.0}, path=S.LEDGER_PATH)
    _reaper_env(monkeypatch, tmp_path, observed=False, worktree=False)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, "free"))
    monkeypatch.setattr(I, "_source_cfg", lambda name: {})
    told = []
    monkeypatch.setattr(P, "announce", lambda head, body: told.append(head))
    _disagreement_turn(monkeypatch, 930, "SM_DIS")
    asyncio.run(I.execute(_Item({"max_turns": 100})))
    esc = [e for e in S.read_events(path=S.LEDGER_PATH) if e["event"] == "review_escalated"]
    assert [e["item_id"] for e in esc] == [930]
    fm = yaml.safe_load(next(isolated.glob("930-*.md")).read_text().split("---")[1])
    assert "review-disagreement" in fm["tags"]
    assert told == [], (
        "2026-10-05: nobody is told — the spent item's `decide` entry is the owed-check "
        "job's, and a toast for a call that is not the listener's teaches him to ignore toasts")
    assert esc[0]["decider"] == ("owed-check" if retriaged_before else "retriage")


def test_an_umbrella_disagreement_is_left_to_the_unfold_pass(isolated, monkeypatch):
    monkeypatch.setattr(I, "_source_cfg", lambda name: {})
    write_item(isolated, 931)
    umbrella = B.item_by_id(931)
    umbrella.tags.append("umbrella")
    assert I._second_life_owed(umbrella) is True


# ===========================================================================
# The other four ways a round ends without a verdict
#
# Six of the loop's first seventeen implement attempts were spent by something
# that was never a judgment on the change. Three were pre-existing test
# breakage. These are the rest.
# ===========================================================================

def test_a_turn_killed_by_the_wall_clock_is_incomplete_not_an_attempt(isolated):
    """#446 committed 757 lines into its worktree at 06:43:36 and was killed at
    06:43:50 — fourteen seconds, one `automod_gate` call, short of the verdict
    that would have landed them, with 32 of its 100 iterations unspent. Triage
    has recorded budget exhaustion as `incomplete` since #229; implement had no
    such rule."""
    write_item(isolated, 446)
    _confirm(446)
    _blocked_round(446, "SM_446", external=False, stop_reason="turn_timeout")

    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[446]
    assert verdict == "incomplete"
    assert "clock" in detail and "automod/SM_446" in detail
    assert 446 not in B.implemented_ids(S.LEDGER_PATH)
    assert B.select_confirmed(S.LEDGER_PATH)[0].id == 446


def test_running_out_of_iterations_is_incomplete_too(isolated):
    write_item(isolated, 449)
    _confirm(449)
    _blocked_round(449, "SM_449", external=False, stop_reason="max_turns")
    assert B.implement_outcomes(S.LEDGER_PATH)[449][0] == "incomplete"
    assert 449 not in B.implemented_ids(S.LEDGER_PATH)


def test_a_promoted_round_is_a_verdict_however_the_turn_ended(isolated):
    """#278 died at `max_turns` and the observer's ambient follow-up gated and
    landed it anyway. A promotion is the verdict; the stop reason is not."""
    write_item(isolated, 278)
    _confirm(278)
    _blocked_round(278, "SM_278", external=False, stop_reason="max_turns")
    S.append_event({"event": "promoted", "round_id": "SM_278", "commit": "abc123"},
                   path=S.LEDGER_PATH)
    assert B.implement_outcomes(S.LEDGER_PATH)[278][0] == "spent"
    assert 278 in B.implemented_ids(S.LEDGER_PATH)


def test_a_turn_that_never_reported_completion_is_not_an_attempt(isolated):
    """#392's session holds one user message and nothing else. It was recorded
    as that item's one attempt ONE SECOND after starting, while the guardian
    was alerting that supervisord was unreachable."""
    write_item(isolated, 392)
    _confirm(392)
    S.append_event({"event": "backlog_implement", "item_id": 392, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": 392, "phase": "infra_failed",
                    "round_id": None, "errors": ["ConnectError: refused"]},
                   path=S.LEDGER_PATH)
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[392]
    assert verdict == "infra" and "ConnectError" in detail
    assert 392 not in B.implemented_ids(S.LEDGER_PATH)


def test_the_old_never_ran_shape_heals_without_a_backfill(isolated):
    """#392 is already on the ledger as `finished` with an explicit null
    stop_reason. Newer runs record `infra_failed`, but the old shape has to
    read the same or history stays broken."""
    write_item(isolated, 393)
    _confirm(393)
    S.append_event({"event": "backlog_implement", "item_id": 393, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": 393, "phase": "finished",
                    "round_id": None, "stop_reason": None, "num_turns": None},
                   path=S.LEDGER_PATH)
    assert B.implement_outcomes(S.LEDGER_PATH)[393][0] == "infra"
    assert 393 not in B.implemented_ids(S.LEDGER_PATH)


def test_a_finished_event_with_no_stop_reason_key_still_spends_the_attempt(isolated):
    """Absence is not an explicit null. A writer whose shape we do not know
    falls through to `spent` — the status quo, and the safe direction."""
    write_item(isolated, 394)
    _confirm(394)
    S.append_event({"event": "backlog_implement", "item_id": 394, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": 394, "phase": "finished"},
                   path=S.LEDGER_PATH)
    assert 394 in B.implemented_ids(S.LEDGER_PATH)


# ── #1430: an infra failure is not an attempt ─────────────────────────
#
# The shapes below are transcribed from the live ledger
# (`~/.local/state/lloyd-automod/promotions.jsonl`, 2026-09-24T02:36-02:40), not
# invented: the stack restarted at 19:35 PDT, and while the primary was still
# loading its 95 GiB n-gram table autocode kept claiming items about once a
# minute. Every claim died on `All connection attempts failed` with no round
# opened, and `implement_outcomes` charged each one to the item's one unattended
# attempt. #1220 and #654 went `spent` → draft + needs-human inside two minutes;
# #1151 was spent the same way on 09-18 with no round ever opened.

# The boot the 09-24 rows name, as both producers can name it: an epoch for the
# `backend_boot` field, the UTC stamp for the prose `settle_orphaned_turns`
# writes. They must resolve to the same outage.
_BOOT_0924 = datetime.strptime("2026-09-24T02:36:49Z", "%Y-%m-%dT%H:%M:%SZ").replace(
    tzinfo=timezone.utc).timestamp()
_BOOT_0924_STAMP = "2026-09-24T02:36:49Z"


def _infra_claim(item_id, *, boot=_BOOT_0924, detail="All connection attempts failed"):
    """One `infra_failed` row exactly as `execute` writes it for a claim that
    never reached the engine: no round, no turns, `stop_reason` null.

    Built through `autocode.infra_failed_row`, the producer both writers call,
    not hand-assembled here: a test that typed its own dict would keep passing if
    the real row's `backend_boot` were renamed, which is the field the whole
    collapse reads.
    """
    from workers.sources import autocode as I
    S.append_event(I.infra_failed_row(
        item_id, session_id="20260924_023821_autocode_8c2d", round_id=None,
        num_turns=None, stop_reason=None,
        errors=[f"{{'detail': '{detail}', 'source': 'user'}}"], boot=boot),
        path=S.LEDGER_PATH)


def _infra_boot_settled(item_id, *, boot_stamp=_BOOT_0924_STAMP, boot=_BOOT_0924,
                        round_id="SM_20260924_022542", started="2026-09-24T02:20:49Z"):
    """The `infra_failed` row a boot itself writes: `settle_orphaned_turns`
    settling the turn it orphaned. This is row 1 of #1220's three."""
    S.append_event({"event": "backlog_implement", "item_id": item_id,
                    "phase": "infra_failed", "round_id": round_id,
                    "stop_reason": "backend_restarted", "num_turns": None,
                    "errors": [f"the backend restarted at {boot_stamp} under a turn "
                               f"started {started}; no terminal row was written"],
                    "backend_boot": boot}, path=S.LEDGER_PATH)


def test_three_infra_rows_naming_one_restart_are_a_reoffer_not_an_attempt(isolated):
    """Clause 1, replaying #1220: three rows, one boot, and the verdict must be
    `infra`.

    `implement_outcomes` incremented the shared `attempts` for `infra_failed`
    beside `finished` (`:1994-1995` before this change) and gated the re-offer on
    that count with `INCOMPLETE_RETRY_CAP = 1`, so the third row fell through
    every branch to `("spent", "")`. Ledger: #1220 infra_failed 02:36:53 /
    02:37:16 / 02:38:21 → `status_moved` 02:38:24 "its one unattended attempt is
    spent", the claims 65 s apart and two of them with `round_id: None` because
    no round was ever opened to spend.
    """
    write_item(isolated, 1220, status="in_progress")
    _confirm(1220)
    _infra_boot_settled(1220)
    _infra_claim(1220)
    _infra_claim(1220)

    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[1220]
    assert verdict == "infra", detail
    assert 1220 not in B.implemented_ids(S.LEDGER_PATH)
    assert B.select_confirmed(S.LEDGER_PATH)[0].id == 1220, "offered again"
    # The reason a human or a later round reads has to carry the collapse it
    # performed, or "3 infra rows" reads like 3 attempts all over again.
    assert "3 infra row(s) = 1 outage" in detail, detail
    assert "0 real attempt" in detail, detail


def test_infra_rows_never_add_to_the_attempts_an_item_actually_used(isolated):
    """Clause 2: one genuine verdict plus two infra rows must still be a
    re-offer.

    This is the sharper half of the incident, because it survives a quiet box:
    an item that burned one real attempt and was then claimed twice during
    someone else's restart reads as a spent item on the shared count, and the
    item never gets the retry the loop promises for the verdict it did reach.
    """
    write_item(isolated, 654, status="in_progress")
    _confirm(654)
    S.append_event({"event": "backlog_implement", "item_id": 654, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": 654, "phase": "finished",
                    "round_id": "SM_20260924_010000", "stop_reason": "max_turns",
                    "num_turns": 61}, path=S.LEDGER_PATH)
    _infra_claim(654)
    _infra_claim(654)

    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[654]
    assert verdict == "infra", detail
    assert 654 not in B.implemented_ids(S.LEDGER_PATH)
    assert "1 real attempt" in detail, detail

    # The count itself, pinned where it still bites: this item was blocked at a
    # gate rung by a red tree it did not cause, which re-offers while the item
    # has used at most `EXTERNAL_RETRY_CAP` (3) ATTEMPTS. Four infra rows put
    # the shared counter at 5 and the item read `spent`; on the real-attempt
    # count it is 1, so the external rule is the one that decides.
    write_item(isolated, 655, status="in_progress")
    _confirm(655)
    for _ in range(4):
        _infra_claim(655)
    _blocked_round(655, "SM_20260924_011111", external=True)
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[655]
    assert verdict == "external", detail
    assert "blocked at the `preflight` rung" in detail, detail


def test_infra_reoffers_stop_on_their_own_outage_count(isolated):
    """Clause 3: three DIFFERENT backend restarts park the item for a human.

    Charging infra per outage is only safe if the outage count is capped too:
    `select_confirmed` takes the OLDEST ready item, so an uncapped re-offer is
    re-picked on every pass for as long as the cause persists and starves
    everything behind it. Two boots re-offer; the third is an engine a person
    has to look at.
    """
    write_item(isolated, 1151, status="in_progress")
    _confirm(1151)
    _infra_claim(1151, boot=_BOOT_0924)
    _infra_claim(1151, boot=_BOOT_0924 + 86400)
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[1151]
    assert verdict == "infra", detail
    assert "2 outage" in detail, detail

    _infra_claim(1151, boot=_BOOT_0924 + 2 * 86400)
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[1151]
    assert verdict == "spent", detail
    assert 1151 in B.implemented_ids(S.LEDGER_PATH)
    # The park has to name the real cause. A bare `spent` is what told a human
    # "its one unattended attempt is spent" about an item no round ever ran.
    assert "3 distinct outage" in detail, detail
    assert "not a verdict on the item" in detail, detail


def test_a_row_that_names_no_boot_is_its_own_charge(isolated):
    """The collapse must not become a way to re-offer forever. A producer that
    never writes `backend_boot` and never names a restart gets one charge per
    row, so the caps above still stop the churn; and a settle row that names
    its boot only in prose still collapses with the fielded rows around it.
    """
    write_item(isolated, 677)
    _confirm(677)
    # No `backend_boot`, boot named only inside `errors` — the pre-#1430 shape —
    # and built by `settle_orphaned_turns`' own row producer, so the shape is the
    # writer's and not this file's: `pop` is how the reader's field is dropped
    # while the text it wrote stays.
    from workers.sources import autocode as I
    row = I.infra_failed_row(
        677, session_id=None, round_id="SM_20260924_022424", num_turns=None,
        stop_reason="backend_restarted",
        errors=[f"the backend restarted at {_BOOT_0924_STAMP} under a turn "
                f"started 2026-09-24T02:22:16Z; no terminal row was written"],
        boot=_BOOT_0924)
    row.pop("backend_boot")
    S.append_event(row, path=S.LEDGER_PATH)
    # Same boot, named the new way: one outage, not two.
    _infra_claim(677)
    assert "2 infra row(s) = 1 outage" in B.implement_outcomes(S.LEDGER_PATH)[677][1]

    # Rows that name nothing at all: each is its own charge, so the third one
    # parks the item exactly as three distinct boots would.
    write_item(isolated, 678)
    _confirm(678)
    for _ in range(3):
        S.append_event({"event": "backlog_implement", "item_id": 678,
                        "phase": "infra_failed", "round_id": None,
                        "stop_reason": None, "num_turns": None,
                        "errors": ["backend went away"]}, path=S.LEDGER_PATH)
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[678]
    assert verdict == "spent", detail
    assert "3 distinct outage" in detail, detail


def test_the_two_infra_row_writers_are_read_as_one_outage(isolated, monkeypatch):
    """The real writers, the real file, the real reader — no hand-built row.

    `settle_orphaned_turns` writes the turn a boot orphaned and `execute` writes a
    claim that never reached the engine; both run inside the backend process and
    `implement_outcomes` reads their output minutes later out of
    `promotions.jsonl`. So the shape they agree on is a claim about a file, not
    about a call — and if either writer stops naming its boot the way the reader
    reads it, one outage starts counting as two and the item is charged for a
    restart that happened once. #1220's three rows were exactly one settle row and
    two claim rows from a single boot.
    """
    import asyncio
    from workers.sources import autocode as I
    write_item(isolated, 677)
    _confirm(677)
    boot = _BOOT_0924

    # Writer 1: a turn that started before the boot and never reported back.
    S.append_event({"event": "backlog_implement", "item_id": 677, "phase": "started",
                    "ts": boot - 600}, path=S.LEDGER_PATH)
    monkeypatch.setattr(I, "_backend_boot_ts", lambda: boot)
    settled = I.settle_orphaned_turns()
    assert [r["item_id"] for r in settled] == [677]

    # Writer 2, same process, same boot: a re-claim that dies at the connection.
    async def dead_engine(prompt, **kw):
        return {"text": "", "session_id": "sess_dead", "stop_reason": None,
                "num_turns": None, "errors": ["All connection attempts failed"]}
    monkeypatch.setattr(C, "run_prompt_in_session", dead_engine)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, ""))
    assert asyncio.run(I.execute(_Item()))["status"] == "failed"

    rows = [e for e in S.read_events(path=S.LEDGER_PATH)
            if e.get("event") == "backlog_implement" and e.get("phase") == "infra_failed"]
    assert len(rows) == 2, rows
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[677]
    assert verdict == "infra", detail
    assert "2 infra row(s) = 1 outage" in detail, detail
    assert 677 not in B.implemented_ids(S.LEDGER_PATH)
    assert B.select_confirmed(S.LEDGER_PATH)[0].id == 677, "still offered"


def test_the_fifth_infra_row_from_one_boot_parks_the_item(isolated):
    """`INFRA_ROW_CAP`, which is the only thing the collapse cannot bound.

    Rows collapse by BOOT, so an item charged by one boot can otherwise re-offer
    without limit while the backend stays up and its engine keeps dropping every
    stream — answering `/health` is not the same as serving a turn. The 2026-09-23
    boot charged three rows in 65 s, so rows 1-4 re-offer and the fifth parks,
    which leaves the real incident one row of headroom and still stops a spin.
    """
    write_item(isolated, 679)
    _confirm(679)
    for _ in range(4):
        _infra_claim(679)
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[679]
    assert verdict == "infra", detail
    assert "4 infra row(s) = 1 outage" in detail, detail

    _infra_claim(679)
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[679]
    assert verdict == "spent", detail
    assert "5 infra row(s) across 1 distinct outage" in detail, detail
    assert 679 in B.implemented_ids(S.LEDGER_PATH), "the loop stops re-offering it"


def test_an_infra_park_is_not_reported_as_a_spent_attempt(isolated):
    """The board's `status_moved` reason is the only account a human reads.

    #1220 and #654 went to `draft` with "its one unattended attempt is spent",
    which was false both times — no round of theirs ever opened. A park on the
    infra budget goes to the same place for the same reason (a human decides), so
    the destination cannot tell them apart; the reason has to.
    """
    write_item(isolated, 680)
    _confirm(680)
    B.set_status(680, "in_progress", "was running")
    for hops in (0, 1, 2):
        _infra_claim(680, boot=_BOOT_0924 + hops * 86400)
    # A control that really did spend its attempt: one round, refused at the gate.
    write_item(isolated, 681)
    _confirm(681)
    B.set_status(681, "in_progress", "was running")
    _blocked_round(681, "SM_681", external=False)

    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[680][0] == "draft", want[680]
    assert "unattended attempt is spent" not in want[680][1], want[680]
    assert "stack being down" in want[680][1], want[680]
    assert want[681][0] == "draft", want[681]
    assert "unattended attempt is spent" in want[681][1], want[681]


def test_a_reverted_promotion_gives_the_item_one_more_go(isolated):
    """Nothing joined these two facts: the promotion carries the round id and
    the rollback carries only the commit, so an unattended round that landed
    and was reverted spent its item and left no trace on it. Every rollback
    this loop has performed has been a false positive."""
    write_item(isolated, 395)
    _confirm(395)
    _blocked_round(395, "SM_395", external=False)
    S.append_event({"event": "promoted", "round_id": "SM_395", "commit": "deadbee"},
                   path=S.LEDGER_PATH)
    assert 395 in B.implemented_ids(S.LEDGER_PATH), "a landed round is spent"

    S.append_event({"event": "rollback_succeeded", "commit": "deadbee",
                    "restored": "cafe123"}, path=S.LEDGER_PATH)
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[395]
    assert verdict == "rolled_back"
    assert "guardian tag" in detail and "deadbee" in detail, (
        "the landed commit outlives the rollback; say which one to cherry-pick")
    assert "refs/automod/rounds/SM_395" in detail
    assert 395 not in B.implemented_ids(S.LEDGER_PATH)


def test_a_rollback_of_someone_elses_commit_does_not_reopen_an_item(isolated):
    """The join is on the commit. A rollback of a hand-landed commit must not
    re-offer an unrelated item that happened to promote."""
    write_item(isolated, 396)
    _confirm(396)
    _blocked_round(396, "SM_396", external=False)
    S.append_event({"event": "promoted", "round_id": "SM_396", "commit": "aaa111"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "rollback_succeeded", "commit": "bbb222"}, path=S.LEDGER_PATH)
    assert 396 in B.implemented_ids(S.LEDGER_PATH)


def test_each_re_offer_is_capped(isolated):
    """Uncapped, an item is re-picked every round for as long as the cause
    persists — `select_confirmed` takes the oldest ready item."""
    write_item(isolated, 397)
    _confirm(397)
    for n in range(B.INCOMPLETE_RETRY_CAP):
        _blocked_round(397, f"SM_INC{n}", external=False, stop_reason="turn_timeout")
        assert 397 not in B.implemented_ids(S.LEDGER_PATH), f"attempt {n + 1} is free"
    _blocked_round(397, "SM_INC_LAST", external=False, stop_reason="turn_timeout")
    assert 397 in B.implemented_ids(S.LEDGER_PATH), "past the cap it is spent"


def test_the_re_offer_reason_reaches_the_next_round(isolated):
    """A re-offer is not a fresh start: the branch may still hold the work. A
    round told nothing re-derives it, or redoes it."""
    from workers.sources.autocode import _reoffer_block
    write_item(isolated, 398)
    _confirm(398)
    _blocked_round(398, "SM_398", external=False, stop_reason="turn_timeout")

    reason = B.reoffer_reason(S.LEDGER_PATH, 398)
    assert reason.startswith("incomplete:") and "automod/SM_398" in reason
    block = _reoffer_block(reason)
    assert "offered again" in block and "automod/SM_398" in block
    assert _reoffer_block("") == "", "a first attempt gets no banner"


def test_the_re_offer_block_lists_what_earlier_rounds_filed(isolated):
    """#549 ran four times in 110 minutes and filed ten children, three of
    them one finding. A re-offered round is shown the ids and told to append."""
    from workers.sources.autocode import _reoffer_block
    write_item(isolated, 398)
    _confirm(398)
    S.append_event({"event": "backlog_implement", "item_id": 398, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": 398, "phase": "finished",
                    "round_id": "SM_A", "stop_reason": "turn_timeout", "num_turns": 40,
                    "spawned": [601, 602], "merged": [77], "findings_appended": 2},
                   path=S.LEDGER_PATH)
    prior = B.prior_spawned(S.LEDGER_PATH, 398)
    assert prior == [601, 602, 77]
    n = sum(r["findings_appended"] for r in B.prior_rounds(S.LEDGER_PATH, 398))
    block = _reoffer_block(B.reoffer_reason(S.LEDGER_PATH, 398), prior=prior, findings_appended=n)
    assert "#601 #602 #77" in block and "do not file these again" in block
    assert "appended 2 finding(s)" in block
    assert _reoffer_block("", prior=prior) == "", "no banner without a re-offer verdict"
    # An old row without the newer keys reads as nothing filed.
    S.append_event({"event": "backlog_implement", "item_id": 398, "phase": "finished",
                    "round_id": "SM_B", "stop_reason": "stop", "num_turns": 40},
                   path=S.LEDGER_PATH)
    assert B.prior_spawned(S.LEDGER_PATH, 398) == [601, 602, 77]


def test_a_review_re_offer_carries_the_last_reviews_clause_verdicts(isolated):
    """The findings prose names what refused; the verdicts say what did not.
    Without them a re-offered round cannot tell a clause the grader already
    accepted from one it never reached, and redoes both."""
    from workers.sources.autocode import _last_review_clauses, _reoffer_block
    write_item(isolated, 487)
    _confirm(487)
    S.append_event({"event": "backlog_implement", "item_id": 487, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": 487, "phase": "finished",
                    "round_id": "SM_20260913_173156", "stop_reason": "stop", "num_turns": 60},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "review", "round_id": "SM_20260913_173156", "item_id": 487,
                    "ok": True, "blocking": True, "kind": "retry", "attempt": 2, "head": "a" * 40,
                    "clauses": [{"clause": 1, "verdict": "met", "note": "fine"},
                                {"clause": 4, "verdict": "partial", "note": "no node",
                                 "downgraded": ["test_node_id not in a test file this diff changed"]}]},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "gate", "round_id": "SM_20260913_173156", "rung": "review",
                    "ok": False, "review_retry": True, "detail": "sent back",
                    "review_findings": "clause 4 partial"}, path=S.LEDGER_PATH)
    reason = B.reoffer_reason(S.LEDGER_PATH, 487)
    assert reason.startswith("review_retry:"), reason
    clauses = _last_review_clauses(487)
    assert [c["clause"] for c in clauses] == [1, 4]
    block = _reoffer_block(reason, clause_verdicts=clauses)
    assert "Its last per-clause verdicts: clause 1 met; clause 4 partial" in block
    assert "(downgraded: test_node_id not in a test file this diff changed): no node" in block
    assert "sees its earlier reviews of this item" in block
    # No graded review on record: the banner does not invent a verdict line.
    assert "per-clause verdicts" not in _reoffer_block(reason)


def test_a_re_offered_round_is_actually_told_so_through_execute(isolated, monkeypatch):
    """The banner was right and never delivered: `execute` wrote this
    attempt's `started` row first, `implement_outcomes` read the item's latest
    row — `started`, no round — as `spent`, and the banner came out empty. 0
    of 92 autocode sessions on record had received one. The test above builds
    the block by hand; this one goes through the path a round actually takes.
    """
    write_item(isolated, 875)
    _confirm(875)
    rid = "SM_20260913_205239"
    S.append_event({"event": "backlog_implement", "item_id": 875, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": 875, "phase": "finished",
                    "round_id": rid, "stop_reason": "stop", "num_turns": 90},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "review", "round_id": rid, "item_id": 875, "ok": True,
                    "blocking": True, "kind": "retry", "attempt": 1, "head": "a" * 40,
                    "clauses": [{"clause": 1, "verdict": "met"},
                                {"clause": 8, "verdict": "unmet", "note": "no test"}]},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "gate", "round_id": rid, "rung": "review", "ok": False,
                    "review_retry": True, "detail": "sent back",
                    "review_findings": "clause 8 unmet: no test"}, path=S.LEDGER_PATH)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, "free"))
    fake = _fake_turn("Aborted.")
    monkeypatch.setattr(C, "run_prompt_in_session", fake)

    asyncio.run(I.execute(_Item()))

    prompt = " ".join(fake.calls[0]["prompt"].split())
    assert "being offered again" in prompt
    assert f'from_branch="automod/{rid}"' in prompt
    assert "Its last per-clause verdicts: clause 1 met; clause 8 unmet: no test" in prompt


def test_the_skill_covers_a_test_that_pins_old_behaviour_and_the_prompt_points_there(isolated):
    """The rule for a test that fails *because* it asserts the behaviour the
    item asked to change: read it, name it, quote the assertion, say which
    line of the acceptance makes it wrong; never delete, never skip. It used
    to be in the prompt AND the skill; since cut 4 it is in the skill only,
    and the prompt's job is to send the model there.
    """
    from pathlib import Path

    from workers.sources.autocode import PROMPT
    skill = Path.home() / "obsidian/skills/automod-change-own-code/SKILL.md"
    assert "automod-change-own-code" in PROMPT
    if not skill.exists():
        pytest.skip("live vault skill not on disk here")
    low = " ".join(skill.read_text().split()).lower()
    assert "pins the behaviour you were asked to change" in low
    assert "name the test" in low or "must name the test" in low
    assert "quote the assertion" in low
    assert "acceptance" in low
    assert "never delete a test" in low
    assert "skip" in low

def test_a_turn_that_never_completed_is_written_as_infra_failed(isolated, monkeypatch):
    """The write side of #392: `execute` must not record a `finished` event for
    a turn whose stream closed without a `done` frame."""
    import asyncio
    from workers.sources import autocode as I
    write_item(isolated, 500)
    _confirm(500)

    async def dead_backend(prompt, **kw):
        return {"text": "", "session_id": "sess_dead", "stop_reason": None,
                "num_turns": None, "errors": ["ConnectError: All attempts failed"]}
    monkeypatch.setattr(C, "run_prompt_in_session", dead_backend)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, ""))

    out = asyncio.run(I.execute(_Item()))
    assert out["status"] == "failed"
    assert "not counted as an attempt" in out["summary"]

    evs = [e for e in S.read_events(path=S.LEDGER_PATH)
           if e.get("event") == "backlog_implement" and e.get("item_id") == 500]
    phases = [e.get("phase") for e in evs]
    assert "infra_failed" in phases and "finished" not in phases
    assert 500 not in B.implemented_ids(S.LEDGER_PATH)
    assert B.select_confirmed(S.LEDGER_PATH)[0].id == 500


def test_the_reaper_can_close_a_round_an_infra_failed_turn_left_open(isolated):
    """A turn can open a round and then lose its stream. A round nobody will
    ever close blocks `_loop_is_free` for every item behind it."""
    import inspect
    from workers.sources import autocode as I
    src = inspect.getsource(I._reap_abandoned_rounds)
    assert 'e.get("phase") in ("finished", "infra_failed")' in src


# ===========================================================================
# A landed item gets closed — when the round said the acceptance was met
#
# Nine promotions settled in the loop's first three days and not one item
# was closed. `promote` wrote the commit, the guardian wrote `settled`,
# `execute` wrote `finished`, and nothing joined the three back to the item.
# ===========================================================================

def _landed(item_id, rid, commit, *, outcome, settled=True, reverted=False, vault=False):
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "started"},
                   path=S.LEDGER_PATH)
    fin = {"event": "backlog_implement", "item_id": item_id, "phase": "finished",
           "round_id": None if vault else rid, "stop_reason": "stop", "num_turns": 40,
           "outcome": outcome}
    if vault:
        fin["vault_commits"] = [commit]
    S.append_event(fin, path=S.LEDGER_PATH)
    if not vault:
        S.append_event({"event": "promoted", "round_id": rid, "commit": commit}, path=S.LEDGER_PATH)
        if settled:
            S.append_event({"event": "settled", "commit": commit}, path=S.LEDGER_PATH)
        if reverted:
            S.append_event({"event": "rollback_succeeded", "commit": commit}, path=S.LEDGER_PATH)


def _fm(path):
    return B._split_frontmatter(path.read_text())[0]


def test_a_settled_landing_whose_round_met_the_acceptance_closes_the_item(isolated):
    p = write_item(isolated, 601)
    _landed(601, "SM_601", "abc123abc123", outcome={"acceptance": "met", "landed": True,
                                                    "deferred_to": [], "summary": "shipped it",
                                                    "spawned": []})
    out = B.close_settled_items(S.LEDGER_PATH)
    assert out == [{"item_id": 601, "closed": True, "acceptance": "met"}]
    fm = _fm(p)
    assert fm["status"] == "done" and fm["automod_landed"] == "abc123abc123"
    assert fm.get("completed")
    assert "shipped it" in fm["activity_log"][-1] and "Closed:" in fm["activity_log"][-1]
    assert "## Automod landed" in p.read_text() and "abc123ab" in p.read_text()
    ev = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "item_landed"][-1]
    assert ev["item_id"] == 601 and ev["closed"] is True and ev["acceptance"] == "met"
    assert 601 not in {i.id for i in B.open_items(None)}, "off the board"


def test_a_deferred_acceptance_is_noted_and_left_open_naming_what_it_waits_on(isolated):
    """#520: 'the acceptance check is not yet closeable — it needs ~24h of
    traffic; #618 closes #520, not this report'."""
    p = write_item(isolated, 520, status="up_next")
    _landed(520, "SM_520", "2677dea72677", outcome={"acceptance": "deferred", "landed": True,
                                                    "deferred_to": [618], "summary": "needs traffic",
                                                    "spawned": [618]})
    out = B.close_settled_items(S.LEDGER_PATH)
    assert out == [{"item_id": 520, "closed": False, "acceptance": "deferred"}]
    fm = _fm(p)
    assert fm["status"] == "up_next" and fm["automod_landed"] == "2677dea72677"
    assert "#618" in fm["activity_log"][-1] and "Left open" in fm["activity_log"][-1]


def test_a_round_with_no_structured_outcome_is_noted_but_a_human_decides(isolated):
    """The nine historical landings. Their rounds predate the finalizer, so
    nothing mechanical says the acceptance was met — and a closed item is
    never re-triaged, which is the reason not to guess."""
    p = write_item(isolated, 353, status="up_next")
    _landed(353, "SM_353", "d29112b5d291", outcome=None)
    out = B.close_settled_items(S.LEDGER_PATH)
    assert out == [{"item_id": 353, "closed": False, "acceptance": None}]
    fm = _fm(p)
    assert fm["status"] == "up_next" and fm["automod_landed"] == "d29112b5d291"
    # No outcome and no review on the ledger either, so nothing stands in.
    assert "no structured outcome" in fm["activity_log"][-1]
    assert "owed-check decides" in fm["activity_log"][-1]


def test_not_met_leaves_the_item_open(isolated):
    p = write_item(isolated, 602, status="up_next")
    _landed(602, "SM_602", "eeee11112222", outcome={"acceptance": "not_met", "landed": True,
                                                    "deferred_to": [], "summary": "", "spawned": []})
    assert B.close_settled_items(S.LEDGER_PATH)[0]["closed"] is False
    assert _fm(p)["status"] == "up_next"


def test_in_progress_means_a_round_is_running_and_nothing_else(isolated):
    """Alan's ruling, 2026-09-13. Seventeen landed items sat `in_progress`
    with nothing running and the dashboard counted them as active work. A
    settled landing that left the item open is waiting — on a person, on
    other items, or on another attempt — and each has a status that says so.
    The one landed state that stays `in_progress` is a promotion still under
    observation, because the round is not over until the guardian says so.

    Its `met`-with-a-human-clause row was rewritten 2026-09-17 by #1210: that
    landing is now CLOSED carrying `needs-human` instead of parked in `draft`.
    """
    p640 = write_item(isolated, 640)
    for i in (641, 642, 643):
        write_item(isolated, i)
    _landed(640, "SM_640", "a640a640a640", outcome={"acceptance": "met", "landed": True,
            "deferred_to": [], "summary": "", "spawned": [], "clause_outcomes": []})
    # A human clause is what holds a `met` landing open (#578's shape).
    B.update_frontmatter(p640, {"human_clauses": ["Alan confirms the dashboard shows it"]})
    _landed(641, "SM_641", "a641a641a641", outcome={"acceptance": "not_met", "landed": True,
            "deferred_to": [], "summary": "", "spawned": [],
            "clause_outcomes": [{"clause": 1, "outcome": "not_met", "evidence": "", "deferred_to": []}]})
    _landed(642, "SM_642", "a642a642a642", outcome={"acceptance": "deferred", "landed": True,
            "deferred_to": [999], "summary": "", "spawned": [], "clause_outcomes": []})
    _landed(643, "SM_643", "a643a643a643", outcome=None)
    B.close_settled_items(S.LEDGER_PATH)
    want = B.desired_statuses(S.LEDGER_PATH, None)
    # met, a check still owed: CLOSED, the check on its `owed` list (#1210;
    # the tag until 2026-09-27). It was `draft` + needs-human here, which is
    # the pool triage reads. The sweep closed it, so it is off the board and
    # not a move this pass proposes.
    assert 640 not in want, "a closed item is not a status the pass moves"
    assert _fm(p640)["status"] == "done" and _fm(p640).get("completed")
    assert _owed_kinds(640) == ["check"], "the owed check survives the close"
    # not_met, attempt still owed: offered once more (the existing `partial`
    # re-offer path says "offered again"; the new branch only speaks when
    # that attempt is spent, and then it says draft + needs-human)
    assert want[641][0] == "up_next" and ("offered again" in want[641][1]
                                           or "once more" in want[641][1])
    # deferred to other items: draft, no tag, the reason names what it waits on
    assert want[642][0] == "draft" and len(want[642]) == 2 and "#999" in want[642][1]
    # no outcome: a human decides
    assert want[643][0] == "draft" and want[643][2] is True
    assert not any(w[0] == "in_progress" for w in want.values()), "nothing is running"


def test_the_sweep_is_idempotent(isolated):
    write_item(isolated, 603)
    _landed(603, "SM_603", "f00df00df00d", outcome={"acceptance": "deferred", "landed": True,
                                                    "deferred_to": [9], "summary": "", "spawned": []})
    assert len(B.close_settled_items(S.LEDGER_PATH)) == 1
    assert B.close_settled_items(S.LEDGER_PATH) == [], "the marker means processed"


def test_promoted_but_not_settled_is_not_a_landing_yet(isolated):
    p = write_item(isolated, 604)
    _landed(604, "SM_604", "0000aaaa0000", settled=False,
            outcome={"acceptance": "met", "landed": True, "deferred_to": [], "summary": "", "spawned": []})
    assert B.close_settled_items(S.LEDGER_PATH) == []
    assert "automod_landed" not in _fm(p), "the guardian has not judged the window"


def test_a_reverted_promotion_is_not_a_landing(isolated):
    p = write_item(isolated, 605, status="up_next")
    _landed(605, "SM_605", "dead0000beef", reverted=True,
            outcome={"acceptance": "met", "landed": True, "deferred_to": [], "summary": "", "spawned": []})
    assert B.close_settled_items(S.LEDGER_PATH) == []
    assert _fm(p)["status"] == "up_next"


def test_a_vault_round_lands_on_its_own_commit_with_no_window(isolated):
    p = write_item(isolated, 606)
    _landed(606, "", "a9712c1a9712", vault=True,
            outcome={"acceptance": "met", "landed": True, "deferred_to": [], "summary": "skill fixed",
                     "spawned": []})
    out = B.close_settled_items(S.LEDGER_PATH)
    assert out == [{"item_id": 606, "closed": True, "acceptance": "met"}]
    assert _fm(p)["status"] == "done"
    ev = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "item_landed"][-1]
    assert ev["vault"] is True and "a vault round" in _fm(p)["activity_log"][-1]


def test_an_already_closed_item(isolated):
    write_item(isolated, 607, status="done")
    _landed(607, "SM_607", "c105edc105ed",
            outcome={"acceptance": "met", "landed": True, "deferred_to": [], "summary": "", "spawned": []})
    assert B.close_settled_items(S.LEDGER_PATH) == [], "a human closed it; nothing to do"


# ===========================================================================
# #1318: a landing whose outcome carries no per-clause claim is not a verdict.
#
# Six items (#608 #617 #699 #875 #1175 #1275) sat `draft` + `needs-human` on
# 2026-09-20 with their change on `main` and the review rung grading every
# clause `met`. Each was closed by hand. Four shapes reached it, and each has a
# test below that replays the round's recorded ledger rows.
# ===========================================================================

def _reviewed(rid, verdicts, *, ok=True, blocking=False):
    """The review rung's grading of a round, as `gate.rung_review` records it."""
    S.append_event({"event": "review", "round_id": rid, "ok": ok, "blocking": blocking,
                    "clauses": [{"clause": i + 1, "verdict": v, "evidence": "ran the nodes"}
                                for i, v in enumerate(verdicts)]},
                   path=S.LEDGER_PATH)


def _round_of(item_id, rid):
    """The round's own rows: what binds a round to an item when the finalizer
    never got to write one (`round_start`, and `land_rescued` for a round the
    reaper landed)."""
    S.append_event({"event": "round_start", "round_id": rid, "item_id": item_id,
                    "goal": "the item's goal"}, path=S.LEDGER_PATH)


def test_a_landing_reporting_not_met_with_no_clauses_is_closed_by_the_review_grading(isolated):
    """#699, round SM_20260916_205241, landed 37bb21b2. Its `backlog_implement`
    row carries `acceptance: not_met` with `clause_outcomes: []` and an empty
    summary — a verdict word with no clause behind it, which read as a refusal
    and the review rung was never consulted."""
    p = write_item(isolated, 699, status="up_next")
    _round_of(699, "SM_20260916_205241")
    _reviewed("SM_20260916_205241", ["met"] * 5)
    _landed(699, "SM_20260916_205241", "37bb21b23469",
            outcome={"acceptance": "not_met", "landed": True, "clause_outcomes": [],
                     "deferred_to": [], "summary": "", "spawned": [], "human_paths": []})
    out = B.close_settled_items(S.LEDGER_PATH)
    assert out == [{"item_id": 699, "closed": True, "acceptance": "met"}]
    fm = _fm(p)
    assert fm["status"] == "done" and fm["automod_landed"] == "37bb21b23469"
    assert "the review rung" in fm["activity_log"][-1]
    assert "all 5 clause(s) met for round SM_20260916_205241" in fm["activity_log"][-1]


def _finalizer_prompt_open() -> str:
    """The opening of `autocode`'s finalizer instruction, read out of the source.

    Read from `workers/sources/autocode.py`, not typed out here: the echo rule is
    only worth having while it matches what the finalizer is actually told, and a
    fixture that quotes a reworded prompt would keep pinning nothing."""
    import inspect
    src = inspect.getsource(I)
    m = re.search(r'"(Restate the result of this round as a single JSON[^"]*)"', src)
    assert m, ("autocode's finalizer prompt changed its wording; backlog.py's echo "
               "detector and this test have to be re-read together (#1318)")
    return m.group(1).strip()


def _echo_of_the_finalizer_prompt() -> str:
    """That instruction transcribed back as an answer, as #875's finalizer did."""
    return _finalizer_prompt_open() + " whether the change landed, and for EACH " \
        "acceptance clause in order whether it is now met, not_met, or deferred"


def test_the_prompt_that_produces_the_echo_is_the_one_the_rule_matches():
    """The process boundary the echo rule sits on: the prompt `autocode` writes
    and the detector in `backlog` that recognises it coming back."""
    opener = _finalizer_prompt_open()
    assert any(opener.lower().startswith(o.lower())
               for o in B._FINALIZER_PROMPT_OPENERS), \
        f"backlog.py no longer matches the prompt autocode writes: {opener!r}"
    assert B.echoes_finalizer_prompt({"summary": _echo_of_the_finalizer_prompt()}), \
        "a finalizer that transcribes its instruction verbatim is caught"
    assert B.echoes_finalizer_prompt(
        {"summary": "Restating the result of this round as a single JSON object, "
                    "per the schema: landed."}), \
        "a finalizer that transcribes it in the gerund, as #875 did, is caught"
    assert not B.echoes_finalizer_prompt({
        "summary": "All 9 clauses are met. The contract asked for a restatement "
                   "of the result of this round as a single JSON object; here it is."}), \
        "a real report that quotes its contract after answering is still a report"


def test_a_landing_whose_summary_is_the_finalizers_own_instruction_reports_nothing(isolated):
    """#875, round SM_20260919_010127, landed 767ff403. Its summary opens with
    the instruction the finalizer was given — the turn transcribed its prompt
    instead of answering it, and the review graded 9 clauses met against a
    recorded `not_met`."""
    p = write_item(isolated, 875, status="draft")
    _round_of(875, "SM_20260919_010127")
    _reviewed("SM_20260919_010127", ["met"] * 9)
    _landed(875, "SM_20260919_010127", "767ff403580c",
            outcome={"acceptance": "not_met", "landed": True, "clause_outcomes": [],
                     "deferred_to": [], "spawned": [], "human_paths": [],
                     "summary": "Restating the result of this round as a single JSON object "
                                "matching the schema: whether the change landed, and for EACH "
                                "acceptance clause in order whether it is now met, not_met, or "
                                "deferred"})
    assert B.close_settled_items(S.LEDGER_PATH) == [
        {"item_id": 875, "closed": True, "acceptance": "met"}]
    fm = _fm(p)
    assert fm["status"] == "done" and "all 9 clause(s) met" in fm["activity_log"][-1]


def _finalizer_prompt_text() -> str:
    """The closure turn's ENTIRE finalizer instruction, folded to one string.

    `_finalizer_prompt_open()` reads only the first fragment, which is all the echo
    rule needs. A pointer that had to be added at the END of that instruction is not
    visible to it, so this takes the `final_schema_prompt=` argument as one literal out
    of the AST of `workers/sources/autocode.py` — the same file the closure turn is
    built in, because a pointer written anywhere else in the repo would reach no
    session (triage: `git grep -n "knowledge/" -- workers/sources/autocode.py` was 0
    hits, while `scripts/automod/backlog.py` only mirrors the prompt's opener)."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(I))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for kw in node.keywords:
            if kw.arg != "final_schema_prompt":
                continue
            val = kw.value
            # Adjacent literals fold into one Constant; a Tuple/List of them is folded
            # too, and a parenthesised `(...)` group is a Constant as well. A JoinedStr
            # (an f-string) would have to be refused rather than half-read.
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                return val.value
            raise AssertionError(
                "`final_schema_prompt=` is no longer a plain string literal in "
                f"autocode (it is a {type(val).__name__}), so this test cannot read the "
                "wording a closure turn is actually given (#2554)")
    raise AssertionError(
        "no `final_schema_prompt=` call in autocode: the closure turn stopped being "
        "asked for an outcome, so a test pinning wording in it pins nothing (#2554)")


def test_the_closure_prompt_points_at_the_measured_in_lloyd_convention():
    """#2554 clause 2: the one surface a closing actor always loads names the rule.

    `## Measured in Lloyd` (`knowledge/KNOWLEDGE_SCHEMA.md`, vault 0050139c) fires at a
    closure, and before this round nothing that reaches a closure mentioned it:
    `git grep KNOWLEDGE_SCHEMA -- scripts/automod/` 0 files, and every one of the 635
    autocode sessions' `messages[0]` that contains the string got it from an item body
    or a diff that happened to quote it. The closure turn's own instruction is the
    surface that is present at every closure, so the pointer goes there.

    A pointer, not a copy: the schema stays the single owner of the section's
    placement, citation and carry-across rules (`tests/test_prose_rules_contract.py`
    #431 ruled the writer-side Prose Rules must be INLINED because they govern prose
    across every sentence; this rule fires at one decision, which is why naming the
    path is enough).
    """
    prompt = _finalizer_prompt_text()
    assert "knowledge/KNOWLEDGE_SCHEMA.md" in prompt, (
        "the closure turn is no longer told the convention exists, which is the state "
        "#2554 was filed about")
    assert "Measured in Lloyd" in prompt, (
        "the pointer names the schema file but not the section it is pointing at, so "
        "nothing at the closure would know which rule it is being sent to read")
    assert "Open Questions" not in prompt and "Never retro-fit" not in prompt, (
        "the pointer started carrying the entry's placement or no-retro-fit rule, which "
        "puts a second copy of the convention where its two owners are not")


def test_the_pointer_left_the_opening_line_the_echo_rule_matches():
    """#2554 clause 2's safety condition: the append cost the echo rule nothing.

    `backlog.echoes_finalizer_prompt` recognises a summary that transcribed the
    instruction from its OPENING words (`_FINALIZER_PROMPT_OPENERS`), and
    `_finalizer_prompt_open()` re-reads those words from this same source. A pointer
    appended at the END of the instruction is only safe while the first fragment is
    untouched, so this asserts the prompt still begins with the opener both of them
    match on, and that the detector still catches #875's real transcription."""
    prompt = _finalizer_prompt_text()
    opener = _finalizer_prompt_open()
    assert prompt.startswith(opener), (
        "the appended pointer moved or reworded the prompt's opening line, so "
        "_FINALIZER_PROMPT_OPENERS no longer matches what the finalizer is told and the "
        "echo rule (#1318) pins nothing")
    assert prompt.endswith("are written."), (
        "the pointer is no longer the last thing in the instruction — a pointer that "
        "precedes the transcription request would sit in front of the words the closer "
        "is asked to restate, which is how #875's echo happened in the first place")
    assert B.echoes_finalizer_prompt(
        {"summary": _echo_of_the_finalizer_prompt()}) is True, (
        "the detector stopped recognising #875's transcription, which is the outcome "
        "the rule exists to catch")
    assert B.echoes_finalizer_prompt({"summary": prompt}) is True, (
        "the WHOLE instruction transcribed as a summary now passes the detector: the "
        "rule matches on the opener, so if that ever loosens the silent-green returns")


def test_an_echoed_summary_reports_nothing_even_beside_a_bare_met(isolated):
    """The echo rule on its own, with no empty-`not_met` rule to hide behind.

    A finalizer that transcribed its instruction and answered `met` with no
    clauses is the silent-green this item is about: the turn stated nothing, so
    the review rung decides it. `acceptance: met` with an empty clause list and
    an honest summary still closes on the turn's word (clause 6's neighbourhood
    — see `test_a_reported_met_with_clauses_closes_exactly_as_it_did_before`);
    only the echo changes the answer, which is what makes the rule load-bearing.

    That was measured before it was claimed: replacing the echo branch of
    `outcome_carries_no_claim` with `return False` while its
    `acceptance == "not_met"` branch stayed intact ran green (183 passed) on
    2026-09-21 with only #699's and #875's fixtures in the suite — both recorded
    rows carry `not_met`, so the empty-clause branch answers them first and the
    echo rule decided nothing. No landed round has echoed its prompt under a
    `met`, so the payload here is constructed for this node: its ledger rows are
    the fixture's, not a replay of one, and the claim it pins is the graded one —
    the join asks `code_review_outcome` before it asks which word the turn used.
    """
    p = write_item(isolated, 1340, status="draft")
    _round_of(1340, "SM_ECHO_MET")
    _reviewed("SM_ECHO_MET", ["met"] * 2)
    _landed(1340, "SM_ECHO_MET", "echo0000echo01",
            outcome={"acceptance": "met", "landed": True, "clause_outcomes": [],
                     "deferred_to": [], "spawned": [], "human_paths": [],
                     "summary": _echo_of_the_finalizer_prompt()})
    assert B.close_settled_items(S.LEDGER_PATH) == [
        {"item_id": 1340, "closed": True, "acceptance": "met"}]
    fm = _fm(p)
    assert fm["status"] == "done"
    note = fm["activity_log"][-1]
    assert "the review rung graded all 2 clause(s) met" in note
    assert "the round reported" not in note, \
        "an echoed summary closed the item on the turn's own word, not the review's"


def test_deleting_the_echo_rule_leaves_a_bare_met_echo_closing_on_the_turn(isolated,
                                                                          monkeypatch):
    """The echo branch is load-bearing for clause 2, measured not assumed.

    Both recorded degenerate outcomes (#699, #875) carry `not_met`, so the
    empty-clause branch answers them whether the echo branch is present or not —
    deleting it ran green (183 passed) on 2026-09-21 with only those two
    fixtures in the suite. This does the deletion in-process: `echoes_finalizer_prompt`
    answers False, its one call site in `outcome_carries_no_claim` untouched, so
    only the echo branch is gone. The real module asks the review rung and leaves
    an echoed `met` open when that review graded clause 2 `not_met`; the mutated
    module reads the transcribed instruction as a report of `met` and closes the
    item on the turn's own word. That difference is the silent-green the branch
    exists to refuse, and no other node in this file reproduces it.
    """
    echoed = {"acceptance": "met", "landed": True, "clause_outcomes": [],
              "deferred_to": [], "spawned": [], "human_paths": [],
              "summary": _echo_of_the_finalizer_prompt()}
    assert B.outcome_carries_no_claim(echoed) is True

    p = write_item(isolated, 1342, status="draft")
    _round_of(1342, "SM_ECHO_MUT")
    _reviewed("SM_ECHO_MUT", ["met", "not_met"])
    _landed(1342, "SM_ECHO_MUT", "echo0000echo03", outcome=echoed)
    assert B.close_settled_items(S.LEDGER_PATH) == [
        {"item_id": 1342, "closed": False, "acceptance": None}]
    assert _fm(p)["status"] == "draft", \
        "the unmutated module closed on a review that graded clause 2 not_met"

    monkeypatch.setattr(B, "echoes_finalizer_prompt", lambda outcome: False)
    assert B.outcome_carries_no_claim(echoed) is False, \
        "the mutation did not take: this probe is pinned to nothing"

    p2 = write_item(isolated, 1343, status="draft")
    _round_of(1343, "SM_ECHO_MUT2")
    _reviewed("SM_ECHO_MUT2", ["met", "not_met"])
    _landed(1343, "SM_ECHO_MUT2", "echo0000echo04", outcome=echoed)
    # 1342 is out of the second sweep on its own merits: the parked close wrote
    # its `automod_landed` marker, which is exactly the marker #1318 allows an
    # item to carry and still be re-joined by a later landing.
    assert B.close_settled_items(S.LEDGER_PATH) == [
        {"item_id": 1343, "closed": True, "acceptance": "met"}], \
        "removing the echo branch changed nothing, so it decides nothing"
    note2 = _fm(p2)["activity_log"][-1]
    assert "the round reported" in note2 and "review rung" not in note2, \
        "the mutated module closed on the review rather than on the turn's own " \
        "word, so the probe says nothing about which branch was load-bearing"
    assert "Restating the result of this round" in note2 or \
        "Restate the result of this round" in note2, \
        "the close quoted something other than the transcribed instruction"


def test_an_unusable_outcome_the_review_does_not_answer_is_carried_as_none(isolated):
    """The other half of the same rule: an echoed summary that the second reader
    refuses must reach the sweep as *no outcome*, not as the discarded word.

    Forwarding it is what made the echo decorative — `close_settled_items` read
    `acceptance: met` off the row the join had just declared worthless and
    closed on it. The parked shape here is the no-outcome shape, and
    `test_a_promotion_the_review_did_not_grade_all_met_is_still_nobody` is what
    pins the guard for every other shape.
    """
    p = write_item(isolated, 1341, status="draft")
    _round_of(1341, "SM_ECHO_UNMET")
    _reviewed("SM_ECHO_UNMET", ["met", "not_met"])
    _landed(1341, "SM_ECHO_UNMET", "echo0000echo02",
            outcome={"acceptance": "met", "landed": True, "clause_outcomes": [],
                     "deferred_to": [], "spawned": [], "human_paths": [],
                     "summary": _echo_of_the_finalizer_prompt()})
    assert B.close_settled_items(S.LEDGER_PATH) == [
        {"item_id": 1341, "closed": False, "acceptance": None}]
    fm = _fm(p)
    assert fm["status"] == "draft", \
        "a review that graded clause 2 not_met closed an echoed outcome"
    assert "no structured outcome" in fm["activity_log"][-1], \
        "an unusable outcome was forwarded as a verdict instead of recorded as none"


def test_an_item_with_two_settled_landings_joins_the_newest_one(isolated):
    """#608 and #617 each landed twice: round 1 with clauses not met, round 2
    clean and graded all-met. The join took round 1 — and the marker round 1
    wrote, having left the item open, blocked round 2 from ever being joined."""
    p608 = write_item(isolated, 608, status="draft")
    p617 = write_item(isolated, 617, status="draft")
    # #608: SM_20260919_160709 landed 042bd207 with clause 1 refused and 2-5 met ...
    _round_of(608, "SM_20260919_160709")
    _reviewed("SM_20260919_160709", ["met"] * 5)
    _landed(608, "SM_20260919_160709", "042bd207178e",
            outcome={"acceptance": "not_met", "landed": True, "deferred_to": [], "spawned": [],
                     "summary": "did not land; the gate refused at rung 8 "
                                "(canary: backend did not reach idle within 240s)",
                     "clause_outcomes": [{"clause": 1, "outcome": "not_met",
                                          "evidence": "", "deferred_to": []}]
                         + [{"clause": c, "outcome": "met", "evidence": "green node",
                             "deferred_to": []} for c in range(2, 6)]})
    assert B.close_settled_items(S.LEDGER_PATH) == [
        {"item_id": 608, "closed": False, "acceptance": "not_met"}]
    assert _fm(p608)["automod_landed"] == "042bd207178e", "the marker round 1 wrote"
    # ... then SM_20260919_174512 landed be84d7c4 reporting all five met.
    _round_of(608, "SM_20260919_174512")
    _reviewed("SM_20260919_174512", ["met"] * 5)
    _landed(608, "SM_20260919_174512", "be84d7c4bcf2",
            outcome={"acceptance": "met", "landed": True, "deferred_to": [], "spawned": [],
                     "summary": "clauses 1-5 met",
                     "clause_outcomes": [{"clause": i, "outcome": "met", "evidence": "green",
                                          "deferred_to": []} for i in range(1, 6)]})
    # #617's two landings, same shape: round 1 not_met, round 2 met with a
    # human path the round could not write.
    _round_of(617, "SM_20260919_132210")
    _reviewed("SM_20260919_132210", ["met"] * 5)
    _landed(617, "SM_20260919_132210", "afbd92f816cd",
            outcome={"acceptance": "not_met", "landed": True, "deferred_to": [], "spawned": [],
                     "summary": "",
                     "clause_outcomes": [{"clause": c, "outcome": "not_met",
                                          "evidence": "the node is red",
                                          "deferred_to": []} for c in (1, 2)]
                         + [{"clause": c, "outcome": "met",
                             "evidence": "the node is green",
                             "deferred_to": []} for c in (3, 4, 5)]})
    _round_of(617, "SM_20260919_145037")
    _reviewed("SM_20260919_145037", ["met"] * 5)
    _landed(617, "SM_20260919_145037", "230f07211652",
            outcome={"acceptance": "met", "landed": True, "clause_outcomes": [],
                     "deferred_to": [], "spawned": [],
                     "summary": "Round landed. Clauses 1-5 are all met by the "
                                "change itself, so none is deferred and nothing "
                                "waits on an id.",
                     "human_paths": [{"path": "agent-llm-primary boot",
                                      "reason": "a round is refused at dispatch"}]})
    out = B.close_settled_items(S.LEDGER_PATH)
    assert {o["item_id"] for o in out} == {608, 617} and all(o["closed"] for o in out)
    assert _fm(p608)["status"] == "done" and _fm(p608)["automod_landed"] == "be84d7c4bcf2", \
        "the newest settled landing, not the first"
    assert _fm(p617)["status"] == "done" and _fm(p617)["automod_landed"] == "230f07211652"
    assert _owed_kinds(617) == ["path"], "the path still owed survives the close"
    assert B.close_settled_items(S.LEDGER_PATH) == [], "the newest marker still means processed"


def test_a_promotion_with_no_finished_implement_row_is_still_joined_to_its_item(isolated):
    """#1175 (SM_20260920_020242, 28812b97) and #1275 (SM_20260920_025936,
    bc13c5cc, landed by the reaper): their finalizer died at `infra_failed`
    minutes after the promotion settled, so the join — which iterated only
    `phase: finished` rows — never saw them at all. The `promoted` row carries
    no item id; `round_start` and `land_rescued` do."""
    p1175 = write_item(isolated, 1175, status="up_next")
    p1275 = write_item(isolated, 1275, status="up_next")
    for item_id, rid, commit in ((1175, "SM_20260920_020242", "28812b97bb0a"),
                                 (1275, "SM_20260920_025936", "bc13c5cc7345")):
        _round_of(item_id, rid)
        _reviewed(rid, ["met"] * 4)
        S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "started"},
                       path=S.LEDGER_PATH)
        S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "infra_failed",
                        "round_id": rid, "stop_reason": "error"}, path=S.LEDGER_PATH)
        if rid == "SM_20260920_025936":
            S.append_event({"event": "land_rescued", "round_id": rid, "item_id": item_id,
                            "head": commit, "reason": "gate passed, the turn had ended"},
                           path=S.LEDGER_PATH)
        S.append_event({"event": "promoted", "round_id": rid, "commit": commit},
                       path=S.LEDGER_PATH)
        S.append_event({"event": "settled", "commit": commit}, path=S.LEDGER_PATH)
    assert [r["item_id"] for r in B.settled_landings(S.LEDGER_PATH)] == [1175, 1275]
    out = B.close_settled_items(S.LEDGER_PATH)
    assert {o["item_id"] for o in out} == {1175, 1275} and all(o["closed"] for o in out)
    assert _fm(p1175)["status"] == "done" and _fm(p1175)["automod_landed"] == "28812b97bb0a"
    assert _fm(p1275)["status"] == "done" and _fm(p1275)["automod_landed"] == "bc13c5cc7345"
    assert "all 4 clause(s) met" in _fm(p1275)["activity_log"][-1]


def test_a_promotion_the_review_did_not_grade_all_met_is_still_nobody(isolated):
    """The gate this loosens still catches what it exists to catch: a closed
    item is never re-triaged, so the review's word is taken only when it graded
    every clause `met`. A reported `not_met` that names a clause stays open and
    names it; a missing, blocking, clause-gapped or partly-met review answers
    nothing."""
    p1 = write_item(isolated, 701, status="up_next")
    _landed(701, "SM_701", "aaaa1111aaaa",
            outcome={"acceptance": "not_met", "landed": True, "deferred_to": [], "spawned": [],
                     "summary": "clause 2 is red",
                     "clause_outcomes": [{"clause": 2, "outcome": "not_met",
                                          "evidence": "the node fails", "deferred_to": []}]})
    # A degenerate `not_met` beside a review that is not all-met answers nothing.
    p2 = write_item(isolated, 702, status="up_next")
    _round_of(702, "SM_702")
    _reviewed("SM_702", ["met", "met", "partial"])
    _landed(702, "SM_702", "bbbb2222bbbb",
            outcome={"acceptance": "not_met", "landed": True, "clause_outcomes": [],
                     "deferred_to": [], "summary": "", "spawned": [], "human_paths": []})
    # Same outcome, review blocking.
    p3 = write_item(isolated, 703, status="up_next")
    _round_of(703, "SM_703")
    _reviewed("SM_703", ["met", "met"], blocking=True)
    _landed(703, "SM_703", "cccc3333cccc",
            outcome={"acceptance": "not_met", "landed": True, "clause_outcomes": [],
                     "deferred_to": [], "summary": "", "spawned": [], "human_paths": []})
    # Same outcome, review graded clauses 1 and 3 but not 2 — a gap.
    p4 = write_item(isolated, 704, status="up_next")
    _round_of(704, "SM_704")
    S.append_event({"event": "review", "round_id": "SM_704", "ok": True, "blocking": False,
                    "clauses": [{"clause": 1, "verdict": "met", "evidence": ""},
                                {"clause": 3, "verdict": "met", "evidence": ""}]},
                   path=S.LEDGER_PATH)
    _landed(704, "SM_704", "dddd4444dddd",
            outcome={"acceptance": "not_met", "landed": True, "clause_outcomes": [],
                     "deferred_to": [], "summary": "", "spawned": [], "human_paths": []})
    # Same outcome, no review row for the round at all.
    p5 = write_item(isolated, 705, status="up_next")
    _round_of(705, "SM_705")
    _landed(705, "SM_705", "eeee5555eeee",
            outcome={"acceptance": "not_met", "landed": True, "clause_outcomes": [],
                     "deferred_to": [], "summary": "", "spawned": [], "human_paths": []})
    out = {o["item_id"]: o for o in B.close_settled_items(S.LEDGER_PATH)}
    assert sorted(out) == [701, 702, 703, 704, 705]
    assert not any(o["closed"] for o in out.values()), "nothing closed"
    for p, sha in ((p1, "aaaa1111aaaa"), (p2, "bbbb2222bbbb"), (p3, "cccc3333cccc"),
                   (p4, "dddd4444dddd"), (p5, "eeee5555eeee")):
        fm = _fm(p)
        assert fm["status"] == "up_next" and fm["automod_landed"] == sha
        assert not fm.get("completed"), "left open for a person or another round"
    assert "clause(s) [2]" in _fm(p1)["activity_log"][-1], "the note names the clause it owes"

    # Newest-wins has a guard direction too, and it is the shape the replay above
    # does not cover: an *older* landing that wrote no `finished` implement row, so
    # the review rung stands in for it (all 3 clauses `met`), beside a *newer* one
    # that reports a real `not_met` naming its clause. Reaching the newest landing
    # must not let the older one's borrowed `met` close the item — one row per item
    # means one verdict, the newest one's, and nothing else.
    write_item(isolated, 706, status="up_next")
    _round_of(706, "SM_706_old")
    _reviewed("SM_706_old", ["met"] * 3)
    S.append_event({"event": "promoted", "round_id": "SM_706_old", "commit": "ffff6666ffff"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "settled", "commit": "ffff6666ffff"}, path=S.LEDGER_PATH)
    _round_of(706, "SM_706_new")
    _reviewed("SM_706_new", ["met", "not_met", "met"])
    _landed(706, "SM_706_new", "aaaa7777aaaa",
            outcome={"acceptance": "not_met", "landed": True, "deferred_to": [], "spawned": [],
                     "summary": "clause 2 is not met",
                     "clause_outcomes": [{"clause": 2, "outcome": "not_met",
                                          "evidence": "the node is red", "deferred_to": []}]})
    row = next(o for o in B.close_settled_items(S.LEDGER_PATH) if o["item_id"] == 706)
    assert row["closed"] is False and row["acceptance"] == "not_met"
    marked = _fm(next(isolated.glob("706-*.md")))
    assert marked["automod_landed"] == "aaaa7777aaaa", \
        "marked with the landing that was judged, not the older one"
    assert marked["status"] != "done"


def test_a_reported_met_with_clauses_closes_exactly_as_it_did_before(isolated):
    """The path the six did not take, pinned so the loosening is measurable:
    a `met` outcome with its clauses closes on the turn's own word, with the
    same reason text, and the close path drops `needs-human` whatever is owed,
    recording what the item carries on its `owed` list (2026-09-27)."""
    p_clean = write_item(isolated, 711, status="up_next")
    B.update_frontmatter(p_clean, {"tags": ["backlog", "needs-human"]})
    p_owed = write_item(isolated, 712, status="up_next")
    B.update_frontmatter(p_owed, {"human_clauses": ["Alan confirms the panel"]})
    met = {"acceptance": "met", "landed": True, "deferred_to": [], "spawned": [],
           "summary": "shipped it",
           "clause_outcomes": [{"clause": 1, "outcome": "met", "evidence": "green",
                                "deferred_to": []}]}
    _landed(711, "SM_711", "f00d711f00d7", outcome=met)
    _landed(712, "SM_712", "f00d712f00d7", outcome=dict(met))
    assert B.close_settled_items(S.LEDGER_PATH) == [
        {"item_id": 711, "closed": True, "acceptance": "met"},
        {"item_id": 712, "closed": True, "acceptance": "met"}]
    clean, owed = _fm(p_clean), _fm(p_owed)
    assert "Closed: the round reported the acceptance check met — shipped it" \
        in clean["activity_log"][-1]
    assert "needs-human" not in clean["tags"], "nothing owed, so the tag goes on the way out"
    assert "still owed, for the owed-check job" in owed["activity_log"][-2]
    assert _owed_kinds(712) == ["check"], "#1210: the owed check survives the close"
    assert "the review rung" not in clean["activity_log"][-1], \
        "the turn's own word closes it; the second reader was not needed"


@pytest.mark.parametrize("obj,expect", [
    ({"acceptance": "met", "landed": True, "deferred_to": [], "summary": "x", "spawned": ["7", 8]},
     {"landed": True, "acceptance": "met", "clause_outcomes": [], "deferred_to": [],
      "summary": "x", "spawned": [7, 8], "human_paths": []}),
    ({"acceptance": "maybe"}, None),
    ("not a dict", None),
    ({"acceptance": "deferred", "deferred_to": ["618", "bad"], "summary": "  a   b  " + "z" * 500},
     {"landed": False, "acceptance": "deferred", "clause_outcomes": [], "deferred_to": [618],
      "summary": ("a b " + "z" * 500)[:400], "spawned": [], "human_paths": []}),
    # A path the loop may never write, reported rather than hidden. Leaving
    # it out of the diff and saying so is correct; `git add -f` was the move
    # this replaces.
    ({"acceptance": "met", "landed": True, "deferred_to": [], "summary": "s", "spawned": [],
      "human_paths": [{"path": "  .gitignore ", "reason": "  needs   a rule  "},
                      {"path": "", "reason": "dropped: no path"},
                      "not a dict"]},
     {"landed": True, "acceptance": "met", "clause_outcomes": [], "deferred_to": [],
      "summary": "s", "spawned": [],
      "human_paths": [{"path": ".gitignore", "reason": "needs a rule"}]}),
])
def test_parse_outcome_validates_and_clamps(obj, expect):
    assert B.parse_outcome(obj) == expect


def test_the_outcome_schema_is_built_from_the_one_list():
    """The enum comes from the one list, and every leaf is capped (#2444).

    The cap assertion here used to read `assert "maxLength" not in …` with the
    reason "`clamps stay in Python`". That is the reason #2240 retired for
    `REVIEW_SCHEMA` and #2444 retires here: an open `{"type": "string"}` is what
    makes `app/harness/finalizer.py` report every cut as a budget problem, and the
    Python clamps in `parse_outcome` above are untouched — each grammar cap sits
    strictly above the `[:N]` that function applies — a relation pinned per field by
    `test_every_cap_of_the_eight_schemas_sits_above_the_slice_its_parser_applies` in
    `tests/test_automod_schema_bounds.py`.
    """
    assert B.IMPLEMENT_OUTCOME_SCHEMA["properties"]["acceptance"]["enum"] == list(B.ACCEPTANCE_OUTCOMES)
    from app.harness.finalizer import _schema_is_bounded
    assert _schema_is_bounded(B.IMPLEMENT_OUTCOME_SCHEMA), (
        "an uncapped leaf makes app.harness.finalizer read a degenerate completion "
        "as a budget problem and advise raising harness.finalizer.max_tokens")


def test_execute_records_the_structured_outcome_on_the_finished_event(isolated, monkeypatch):
    from workers.sources import autocode as I
    write_item(isolated, 608)
    _confirm(608)

    async def fake(prompt, **kw):
        fake.kw = kw
        return {"text": "done\n\nSPAWNED: none\n", "session_id": "s608", "stop_reason": "stop",
                "num_turns": 9, "errors": [],
                "structured": {"acceptance": "met", "landed": True, "deferred_to": [],
                               "summary": "the check passes now", "spawned": []},
                "structured_error": ""}
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, ""))
    asyncio.run(I.execute(_Item({"structured_outcome": True})))

    assert fake.kw["final_schema"] is B.IMPLEMENT_OUTCOME_SCHEMA
    assert "met" in fake.kw["final_schema_prompt"] and "say what is true" in fake.kw["final_schema_prompt"]
    ev = [e for e in S.read_events(path=S.LEDGER_PATH)
          if e.get("event") == "backlog_implement" and e.get("phase") == "finished"][-1]
    assert ev["outcome"]["acceptance"] == "met" and ev["outcome"]["summary"] == "the check passes now"
    assert ev["outcome_error"] == ""


def test_execute_with_the_outcome_switched_off_asks_for_nothing(isolated, monkeypatch):
    from workers.sources import autocode as I
    write_item(isolated, 609)
    _confirm(609)
    async def fake(prompt, **kw):
        fake.kw = kw
        return {"text": "done\n\nSPAWNED: none\n", "session_id": "s609", "stop_reason": "stop",
                "num_turns": 3, "errors": [], "structured": None, "structured_error": ""}
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, ""))
    asyncio.run(I.execute(_Item({"structured_outcome": False})))
    assert fake.kw["final_schema"] is None
    ev = [e for e in S.read_events(path=S.LEDGER_PATH)
          if e.get("event") == "backlog_implement" and e.get("phase") == "finished"][-1]
    assert ev["outcome"] is None


def test_the_prompt_says_what_met_means():
    from workers.sources.autocode import PROMPT
    low = " ".join(PROMPT.lower().split())
    assert "closed automatically" in low
    assert "`deferred` leaves it open and names the ids it waits on" in low
    assert "never re-triaged" in low



# ===========================================================================
# Status is the state machine: draft → up_next → in_progress → done
# ===========================================================================

def _status(isolated, iid):
    return B._split_frontmatter(next(isolated.glob(f"{iid}-*.md")).read_text())[0].get("status")


def test_triage_reads_draft_only(isolated):
    write_item(isolated, 701, status="draft", days_old=90)
    write_item(isolated, 702, status="up_next", days_old=99)      # older, but not where triage looks
    write_item(isolated, 703, status="in_progress", days_old=98)
    assert B.select_candidate(S.LEDGER_PATH).id == 701


def test_confirmed_moves_the_item_into_the_implement_pool(isolated):
    """#353 landed while still `draft`. The verdict now moves the item."""
    p = write_item(isolated, 704)
    item = B.load_item(p)
    B.record_verdict(item, "confirmed", "still real", acceptance="the check passes")
    assert _status(isolated, 704) == "up_next"
    p = write_item(isolated, 705)
    B.record_verdict(B.load_item(p), "unverifiable", "no claim to check")
    assert _status(isolated, 705) == "draft", "triaged, not for the loop: stays where triage found it"
    p = write_item(isolated, 706)
    B.record_verdict(B.load_item(p), "stale", "moved on", close=True)
    assert _status(isolated, 706) == "done"


def test_implement_reads_up_next_only(isolated):
    write_item(isolated, 707)
    _confirm(707)
    B.set_status(707, "draft", "a human parked it")
    assert B.select_confirmed(S.LEDGER_PATH) is None, "parked anywhere but up_next keeps it out of the loop's hands"
    B.set_status(707, "up_next", "back in")
    assert B.select_confirmed(S.LEDGER_PATH)[0].id == 707


def test_set_status_is_logged_terminal_at_done_and_a_noop_when_already_there(isolated):
    write_item(isolated, 708)
    assert B.set_status(708, "up_next", "why not") is True
    fm = B._split_frontmatter(next(isolated.glob("708-*.md")).read_text())[0]
    assert fm["status"] == "up_next" and "draft → up_next: why not" in fm["activity_log"][-1]
    assert B.set_status(708, "up_next", "again") is False
    assert B.set_status(708, "done", "closing") is True and fm  # done sets completed
    fm = B._split_frontmatter(next(isolated.glob("708-*.md")).read_text())[0]
    assert fm["status"] == "done" and fm.get("completed")
    assert B.set_status(708, "up_next", "reopen by status") is False, "done is terminal for this writer"
    with pytest.raises(ValueError):
        B.set_status(708, "someday", "x")


def test_desired_statuses_covers_every_branch(isolated):
    """One table for the migration and the steady state."""
    # in flight: started with nothing after it
    write_item(isolated, 710); _confirm(710)
    S.append_event({"event": "backlog_implement", "item_id": 710, "phase": "started"}, path=S.LEDGER_PATH)
    # landed and observing: promoted, not yet swept
    write_item(isolated, 711); _confirm(711)
    _blocked_round(711, "SM_711", external=False)
    S.append_event({"event": "promoted", "round_id": "SM_711", "commit": "aa11"}, path=S.LEDGER_PATH)
    # landed and swept (marker), left open
    write_item(isolated, 712); _confirm(712)
    p = next(isolated.glob("712-*.md")); fm, body = B._split_frontmatter(p.read_text())
    fm["automod_landed"] = "bb22"; p.write_text(f"---\n{yaml.dump(fm)}---\n{body}")
    # offered again (external)
    write_item(isolated, 713); _confirm(713); B.set_status(713, "in_progress", "was running")
    _blocked_round(713, "SM_713", external=True)
    # spent, and its one re-triage already used: a person's
    write_item(isolated, 714)
    S.append_event({"event": "backlog_retriage", "item_id": 714, "ts": 1.0}, path=S.LEDGER_PATH)
    _confirm(714); B.set_status(714, "in_progress", "was running")
    _blocked_round(714, "SM_714", external=False)
    # confirmed, waiting, but parked in draft by nobody in particular
    write_item(isolated, 715); _confirm(715); B.set_status(715, "draft", "parked")
    # triaged, not confirmed
    write_item(isolated, 716)
    S.append_event({"event": "backlog_triage", "item_id": 716, "verdict": "unverifiable"}, path=S.LEDGER_PATH)
    B.set_status(716, "up_next", "someone dragged it")
    # untriaged in up_next: a dead state
    write_item(isolated, 717, status="up_next")
    # untriaged in draft: no opinion
    write_item(isolated, 718, status="draft")
    # moved by the board steward: its own ledger row outranks this table (#3467)
    write_item(isolated, 719); _confirm(719); B.set_status(719, "draft", "the steward parked it")
    S.append_event({"event": "steward_move", "item_id": 719, "from": "up_next", "to": "draft",
                    "note": "parked", "tick": "board-steward:tick#1",
                    "ts": time.time() + 600}, path=S.LEDGER_PATH)

    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[710][0] == "in_progress" and "in flight" in want[710][1]
    assert want[711][0] == "in_progress" and "observation" in want[711][1]
    # Landed, swept, still open, with no `item_landed` outcome on the ledger:
    # nothing is running on it, so it is not `in_progress` (Alan's ruling,
    # 2026-09-13) — it is a landing a human has to judge.
    assert want[712][0] == "draft" and "landed" in want[712][1] and want[712][2] is True
    assert want[713][0] == "up_next" and "offered again" in want[713][1]
    assert want[714][0] == "draft" and "spent" in want[714][1], (
        "up_next means implement will take it, and it will not; a human decides")
    assert want[714][2] is True, "spent is the one case that needs a human"
    assert all(len(w) == 2 for i, w in want.items() if i not in (712, 714)), "nothing else is tagged"
    assert want[715][0] == "up_next" and "confirmed" in want[715][1]
    assert want[716][0] == "draft" and "not for the unattended loop" in want[716][1]
    assert want[717][0] == "draft" and "never triaged" in want[717][1]
    assert 718 not in want, "no ledger opinion, already where triage looks: untouched"
    assert want[719][0] == "draft" and "board steward" in want[719][1], (
        "an applied steward move is a branch of this table, not a stray write")


def test_reconcile_moves_only_the_differences_and_is_idempotent(isolated):
    write_item(isolated, 720, status="up_next")           # untriaged, parked: → draft
    write_item(isolated, 721); _confirm(721); B.set_status(721, "draft", "parked")   # → up_next
    write_item(isolated, 722); _confirm(722)              # already up_next: untouched
    moved = B.reconcile_statuses(S.LEDGER_PATH, None)
    assert sorted((m["item_id"], m["from"], m["to"]) for m in moved) == [
        (720, "up_next", "draft"), (721, "draft", "up_next")]
    ev = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "status_moved"]
    assert {e["item_id"] for e in ev} == {720, 721}
    assert B.reconcile_statuses(S.LEDGER_PATH, None) == []
    assert B.reconcile_statuses(S.LEDGER_PATH, None, enabled=False) == []


# ===========================================================================
# The board steward's applied move outranks this table (#3467)
#
# `reconcile_statuses` above moves every item whose status differs from
# `desired_statuses` and appends its own `status_moved` row, on every autocode poll
# (900 s). Once the steward is allowed to write (`apply: true`) the two writers fight
# and the machine wins by cadence: it reverts the steward's park on the next poll and
# books the revert as its own move. The row `apply_moves` now writes for each move
# that actually happened is what lets this table abstain on an item the steward has
# claimed. The WRITER is pinned in `tests/test_board_steward.py`; these nodes pin the
# reader — the newest row, its place in the branch order, and when it expires.
# ===========================================================================

def _steward_move(item_id, *, frm, to, ts, note="spent its re-offer, parked",
                  tick="board-steward:tick#7"):
    """One `steward_move` row, as `workers/sources/board_steward.py:apply_moves`
    writes it for a move whose writer said yes. `ts` is explicit because every node
    below is about which row is NEWER."""
    S.append_event({"event": "steward_move", "item_id": item_id, "from": frm, "to": to,
                    "note": note, "tick": tick, "ts": ts}, path=S.LEDGER_PATH)


def _parked_by_the_steward(isolated, iid, *, base):
    """An item the table wants `up_next` and the steward has moved to `draft`.

    The park goes through the same writer the steward uses, so the file and the row
    say what a real applied move says; `base` stamps the row so a node can put a
    machine event after it.
    """
    write_item(isolated, iid)
    _confirm(iid)                                       # confirmed → up_next
    B.set_status(iid, "draft", "board steward: parked")
    _steward_move(iid, frm="up_next", to="draft", ts=base)


def test_an_applied_steward_move_replaces_the_table_s_verdict(isolated):
    """Clause 2: the newest `steward_move` answers for its item, steward named."""
    base = time.time() + 600
    _parked_by_the_steward(isolated, 900, base=base)
    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[900][0] == "draft", "the steward wrote `draft`; the table's `up_next` waits"
    assert "board steward" in want[900][1], want[900][1]
    assert len(want[900]) == 2, "a steward claim is not a person's decision: nothing is tagged"
    # Newest, not first: a second applied move replaces the first one's claim.
    _steward_move(900, frm="draft", to="up_next", ts=base + 60)
    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[900][0] == "up_next", "the later steward move is the live claim"
    assert "board steward" in want[900][1], want[900][1]


def test_the_steward_s_claim_sits_below_the_group_and_the_in_flight_rules(isolated):
    """Placement, not just presence.

    A steward echo above `is_grouped` would place an item that belongs to an
    umbrella; one above `in_flight` would park an item a round is running on, which
    is Alan's 2026-09-13 ruling that `in_progress` means a round is running and the
    exact contradiction `split_writable` already refuses on the write side. The
    ledger row must not outrank what the writer was not allowed to write.
    """
    base = time.time() + 600
    p = write_item(isolated, 901, status="draft")
    B.update_frontmatter(p, {"tags": ["backlog", "grouped"], "group": 9})
    _steward_move(901, frm="draft", to="up_next", ts=base)
    # in flight: started with nothing after it
    write_item(isolated, 902)
    _confirm(902)
    S.append_event({"event": "backlog_implement", "item_id": 902, "phase": "started",
                    "round_id": "SM_902"}, path=S.LEDGER_PATH)
    _steward_move(902, frm="up_next", to="draft", ts=base)
    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[901][0] == "draft" and "umbrella" in want[901][1], (
        "a grouped item is its umbrella's to place, above any steward claim")
    assert want[902][0] == "in_progress" and "in flight" in want[902][1], (
        "the steward cannot park an item a round is running on")


@pytest.mark.parametrize("superseder", ["item_landed", "promoted", "confirmed again"])
def test_a_later_machine_event_ends_the_steward_s_claim(isolated, superseder):
    """Clause 3: the claim expires rather than becoming a permanent park.

    Each case builds the item twice — once with the steward row, once without — and
    reads the table BEFORE and AFTER the superseding row. Before it the two must
    DIFFER (the claim is live); after it they must AGREE, because "restores the
    machine's own verdict" IS "the answer this table gives when no steward row
    exists". The before-read is what stops the after-read from being satisfied by a
    reader that ignores the row entirely, and comparing the pair rather than naming a
    status is what stops it pinning which branch the machine takes — the three
    superseding rows take three different ones.
    """
    def build(iid: int, *, with_claim: bool):
        write_item(isolated, iid)
        _confirm(iid)
        B.set_status(iid, "draft", "board steward: parked")
        if with_claim:
            _steward_move(iid, frm="up_next", to="draft", ts=time.time() + 600)

    def supersede(iid: int):
        base = time.time() + 700
        if superseder == "item_landed":
            S.append_event({"event": "item_landed", "item_id": iid, "round_id": f"SM_{iid}",
                            "commit": f"cc{iid}", "ts": base}, path=S.LEDGER_PATH)
        elif superseder == "promoted":
            # A `promoted` row names a round, never an item; the join to the item is
            # the `backlog_implement` row that opened the round.
            S.append_event({"event": "backlog_implement", "item_id": iid, "phase": "started",
                            "round_id": f"SM_{iid}", "ts": base - 1}, path=S.LEDGER_PATH)
            S.append_event({"event": "promoted", "round_id": f"SM_{iid}", "commit": f"cc{iid}",
                            "ts": base}, path=S.LEDGER_PATH)
        else:
            S.append_event({"event": "backlog_triage", "item_id": iid, "verdict": "confirmed",
                            "check": "grep -n x", "evidence": "still there",
                            "acceptance": "the check still fails", "ts": base},
                           path=S.LEDGER_PATH)

    build(910, with_claim=True)
    build(911, with_claim=False)
    before = B.desired_statuses(S.LEDGER_PATH, None)
    assert before[910] != before[911], (
        "the claim has to be live before the machine event, or the agreement below "
        "only shows the row is never read at all")
    assert "board steward" in before[910][1], before[910][1]
    for iid in (910, 911):
        supersede(iid)
    after = B.desired_statuses(S.LEDGER_PATH, None)
    assert after[910] == after[911], (
        f"a {superseder} row after the steward's row must give the machine's own answer, "
        f"got {after[910]} against {after[911]}")
    assert "board steward" not in after[910][1], after[910][1]


def test_a_steward_park_survives_the_next_reconcile_pass(isolated):
    """Clause 4, with the fight it ends still in the frame.

    931 is 930 with no steward row: same item, same confirmed verdict, the same park
    written by the same writer. Without the row the machine reverts the park on this
    very pass and books the revert as its own `status_moved` row; with the row the
    pass leaves it alone. That pair is the whole item — the ledger row is the only
    thing that tells the two apart.
    """
    _parked_by_the_steward(isolated, 930, base=time.time() + 600)
    write_item(isolated, 931)
    _confirm(931)
    B.set_status(931, "draft", "board steward: parked")
    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[931][0] == "up_next", "the control: an unclaimed park is the machine's to move"
    moved = B.reconcile_statuses(S.LEDGER_PATH, None)
    assert [(m["item_id"], m["from"], m["to"]) for m in moved] == [(931, "draft", "up_next")], (
        "the steward's item is the only one this pass leaves standing")
    assert _status(isolated, 930) == "draft", "the steward's park survives the pass"
    assert _status(isolated, 931) == "up_next"
    assert not [e for e in S.read_events(path=S.LEDGER_PATH, limit=1000)
                if e.get("event") == "status_moved" and e["item_id"] == 930], (
        "nothing moved 930 back, so no row may say something did")
    assert B.reconcile_statuses(S.LEDGER_PATH, None) == [], "and the pass stays idempotent"


def test_a_round_sets_in_progress_and_an_unnecessary_outcome_closes_it(isolated, monkeypatch):
    from workers.sources import autocode as I
    write_item(isolated, 723); _confirm(723)
    seen = {}
    async def fake(prompt, **kw):
        seen["status_during_turn"] = _status(isolated, 723)
        return {"text": "premise no longer holds\n\nSPAWNED: none\n", "session_id": "s723",
                "stop_reason": "stop", "num_turns": 4, "errors": [],
                "structured": {"acceptance": "unnecessary", "landed": False, "deferred_to": [],
                               "summary": "already true on main", "spawned": []}, "structured_error": ""}
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, ""))
    asyncio.run(I.execute(_Item({"structured_outcome": True})))
    assert seen["status_during_turn"] == "in_progress"
    assert _status(isolated, 723) == "done"
    ev = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "item_closed"][-1]
    assert ev["item_id"] == 723 and ev["acceptance"] == "unnecessary"


def test_an_early_exit_hands_the_item_back_to_the_pool(isolated, monkeypatch):
    """The turn never ran (infra). It must not stay `in_progress` — that is
    the old failure wearing a new status."""
    from workers.sources import autocode as I
    write_item(isolated, 724); _confirm(724)
    async def dead(prompt, **kw):
        assert _status(isolated, 724) == "in_progress"
        return {"text": "", "session_id": "s724", "stop_reason": None, "num_turns": None,
                "errors": ["ConnectError"]}
    monkeypatch.setattr(C, "run_prompt_in_session", dead)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, ""))
    asyncio.run(I.execute(_Item()))
    assert _status(isolated, 724) == "up_next"
    assert B.select_confirmed(S.LEDGER_PATH)[0].id == 724


def test_an_abandoned_round_returns_the_item_to_the_pool(isolated, monkeypatch):
    from workers.sources import autocode as I
    write_item(isolated, 725); _confirm(725); B.set_status(725, "in_progress", "running")
    S.append_event({"event": "backlog_implement", "item_id": 725, "phase": "finished",
                    "round_id": "SM_725", "stop_reason": "turn_timeout", "session_id": "gone"}, path=S.LEDGER_PATH)
    S.append_event({"event": "round_start", "round_id": "SM_725"}, path=S.LEDGER_PATH)
    from scripts.automod import round as R, worktree as W
    # The close takes the worktree with it, as the real `round.abort` → `W.remove` does.
    # Not decoration: #3600's guard asks `items_with_unfinished_rounds`, which reads
    # worktree existence, so a tree left standing after the close would make the item look
    # mid-round and the guard would (correctly, for that world) hold it.
    wt = isolated / "wt-SM_725"
    wt.mkdir()
    monkeypatch.setattr(W, "worktree_path", lambda rid: wt)
    monkeypatch.setattr(R, "abort", lambda rid, reason="": wt.rmdir())
    monkeypatch.setattr(S, "read_current", lambda: {})
    out = I.reap_abandoned_rounds(now=9e12)
    assert out and out[0]["round_id"] == "SM_725"
    assert _status(isolated, 725) == "up_next"


def test_the_outcome_schema_includes_unnecessary_and_the_prompt_explains_it():
    from workers.sources.autocode import PROMPT
    flat = " ".join(PROMPT.split())
    assert "unnecessary" in B.IMPLEMENT_OUTCOME_SCHEMA["properties"]["acceptance"]["enum"]
    assert "`unnecessary` means the work is not needed after all" in flat
    # Alan's rule (2026-09-16): an item is a proposal; a negative result is a
    # clean close, and the prompt says so in those terms.
    assert "rejected" in B.IMPLEMENT_OUTCOME_SCHEMA["properties"]["acceptance"]["enum"]
    assert "`rejected` means you built or measured it and the evidence says it does not improve things" in flat
    assert "The item is a proposal, not a promise" in flat


def test_a_rejected_outcome_closes_the_item_tagged_and_keeps_its_clauses(isolated, monkeypatch):
    """Built it, measured it, no gain: the item closes `done` tagged
    `rejected` with the measurement on it, spends no attempt and is never
    re-triaged or parked for a human. Clause outcomes ride along as stated —
    the verdict is on the item, so a `met` clause does not turn it into a
    landing. The gain clause the measurement failed is reported `not_met`:
    since 2026-12-24 a `rejected` with nothing landed and EVERY clause `met` is
    refused as unlanded finished work (tests/test_automod_ar_rejected_unlanded.py)."""
    from workers.sources import autocode as I
    write_item(isolated, 726); _confirm(726)
    async def fake(prompt, **kw):
        return {"text": "eval no better\n\nSPAWNED: none\n", "session_id": "s726",
                "stop_reason": "stop", "num_turns": 9, "errors": [],
                "structured": {"acceptance": "rejected", "landed": False, "deferred_to": [],
                               "clause_outcomes": [{"clause": 1, "outcome": "met",
                                                    "evidence": "tests/test_x.py::t", "deferred_to": []},
                                                   {"clause": 2, "outcome": "not_met",
                                                    "evidence": "MRR within noise", "deferred_to": []}],
                               "summary": "MRR 0.500 -> 0.497 over 3 runs; within noise, not adopted",
                               "spawned": []}, "structured_error": ""}
    monkeypatch.setattr(C, "run_prompt_in_session", fake)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, ""))
    asyncio.run(I.execute(_Item({"structured_outcome": True})))
    p = next(isolated.glob("726-*.md"))
    fm = B._split_frontmatter(p.read_text())[0]
    assert fm["status"] == "done" and B.REJECTED_TAG in fm["tags"]
    assert B.NEEDS_HUMAN_TAG not in fm["tags"]
    assert any("rejected it on the evidence" in l and "MRR 0.500" in l for l in fm["activity_log"])
    ev = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "item_closed"][-1]
    assert ev["item_id"] == 726 and ev["acceptance"] == "rejected" and "within noise" in ev["reason"]
    fin = [e for e in S.read_events(path=S.LEDGER_PATH)
           if e.get("event") == "backlog_implement" and e.get("phase") == "finished"][-1]
    assert fin["outcome"]["acceptance"] == "rejected", "a met clause does not override the item verdict"
    assert B.retriage_spent_items(S.LEDGER_PATH, None) == [], "closed: nothing to send back through triage"
    assert 726 not in B.desired_statuses(S.LEDGER_PATH, None), "done is terminal; the reconciler leaves it"



def test_the_owed_decision_rides_the_status_move_both_ways(isolated):
    """A spent item in `draft` looks like one of 250 unread drafts; the owed
    decision is the difference. It is recorded with the move to draft (never a
    `needs-human` tag since 2026-09-27) and goes when a reopen takes the item
    back into the pool."""
    write_item(isolated, 730)
    S.append_event({"event": "backlog_retriage", "item_id": 730, "ts": 1.0}, path=S.LEDGER_PATH)
    _confirm(730); B.set_status(730, "in_progress", "running")
    _blocked_round(730, "SM_730", external=False)                 # spent, second life used
    moved = B.reconcile_statuses(S.LEDGER_PATH, None)
    assert [(m["from"], m["to"]) for m in moved] == [("in_progress", "draft")]
    fm = B._split_frontmatter(next(isolated.glob("730-*.md")).read_text())[0]
    assert fm["status"] == "draft" and B.NEEDS_HUMAN_TAG not in fm["tags"]
    assert _owed_kinds(730) == ["decide"]

    B.reopen_item(730, "the blocker is gone", ledger=S.LEDGER_PATH)
    moved = B.reconcile_statuses(S.LEDGER_PATH, None)
    assert [(m["from"], m["to"]) for m in moved] == [("draft", "up_next")]
    fm = B._split_frontmatter(next(isolated.glob("730-*.md")).read_text())[0]
    assert fm["status"] == "up_next" and B.NEEDS_HUMAN_TAG not in fm["tags"]
    assert _owed_kinds(730) == [], "the loop took it back: the decision is moot"
    assert "backlog" in fm["tags"], "other tags survive"


# ===========================================================================
# Umbrellas: a landed consolidation closes the members it consolidated
# ===========================================================================

def _umbrella(isolated, uid, members, *, status="up_next"):
    p = write_item(isolated, uid, status=status)
    B.update_frontmatter(p, {"members": list(members)}, add_tags=("umbrella",))
    for m in members:
        mp = write_item(isolated, m, name=f"Member {m}")
        B.update_frontmatter(mp, {"group": uid}, add_tags=("grouped",))
    return p


MET = {"acceptance": "met", "landed": True, "deferred_to": [], "summary": "shipped", "spawned": []}


def test_a_settled_umbrella_landing_closes_every_open_member_with_the_sha(isolated):
    _umbrella(isolated, 50, [2, 5])
    _landed(50, "SM_50", "feedfacefeed", outcome=MET)
    out = B.close_settled_items(S.LEDGER_PATH)
    assert {r["item_id"]: r["closed"] for r in out} == {50: True, 2: True, 5: True}
    for m in (2, 5):
        fm = _fm(next(isolated.glob(f"{m}-*.md")))
        assert fm["status"] == "done" and fm["automod_landed"] == "feedfacefeed"
        assert "landed via umbrella #50" in fm["activity_log"][-1]
    ev = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "item_closed"]
    assert sorted(e["item_id"] for e in ev) == [2, 5] and all(e["by"] == "umbrella" for e in ev)


@pytest.mark.parametrize("outcome", [
    {"acceptance": "deferred", "landed": True, "deferred_to": [9], "summary": "", "spawned": []},
    {"acceptance": "not_met", "landed": True, "deferred_to": [], "summary": "", "spawned": [],
     "clause_outcomes": [{"clause": 1, "outcome": "not_met", "evidence": "", "deferred_to": []}]},
])
def test_not_met_and_deferred_on_an_umbrella_leave_members_folded(isolated, outcome):
    _umbrella(isolated, 50, [2, 5])
    _landed(50, "SM_50", "feedfacefeed", outcome=outcome)
    out = B.close_settled_items(S.LEDGER_PATH)
    assert [r["item_id"] for r in out] == [50] and out[0]["closed"] is False
    for m in (2, 5):
        fm = _fm(next(isolated.glob(f"{m}-*.md")))
        assert fm["status"] == "draft" and fm["group"] == 50


def test_member_closing_is_idempotent_and_respects_a_human_close(isolated):
    _umbrella(isolated, 50, [2, 5])
    B._apply_status(next(isolated.glob("5-*.md")), "done", "closed by hand first")
    _landed(50, "SM_50", "feedfacefeed", outcome=MET)
    out = B.close_settled_items(S.LEDGER_PATH)
    assert {r["item_id"] for r in out} == {50, 2}, "the human-closed member is left alone"
    assert B.close_settled_items(S.LEDGER_PATH) == [], "the sweep is idempotent"
    text = next(isolated.glob("5-*.md")).read_text()
    assert "landed via umbrella" not in text


def test_the_close_members_kill_switch(isolated):
    _umbrella(isolated, 50, [2, 5])
    _landed(50, "SM_50", "feedfacefeed", outcome=MET)
    out = B.close_settled_items(S.LEDGER_PATH, close_members=False)
    assert [r["item_id"] for r in out] == [50]
    assert _fm(next(isolated.glob("2-*.md")))["status"] == "draft"


def test_the_reconciler_never_lifts_a_grouped_member_to_up_next(isolated):
    _umbrella(isolated, 50, [2])
    # Even a confirmed verdict on the member does not lift it: its umbrella
    # carries the contract now.
    S.append_event({"event": "backlog_triage", "item_id": 2, "verdict": "confirmed",
                    "acceptance": "x"}, path=S.LEDGER_PATH)
    B.set_status(2, "up_next", "test: a human or an old verdict moved it")
    moved = B.reconcile_statuses(S.LEDGER_PATH)
    assert {"item_id": 2, "from": "up_next", "to": "draft"} in moved
    assert B.select_confirmed(S.LEDGER_PATH) is None or B.select_confirmed(S.LEDGER_PATH)[0].id != 2


def test_a_spent_umbrella_waits_for_its_unfold_and_members_stay_folded(isolated):
    """A spent umbrella is always unfolded by housekeeping
    (`unfold_spent_umbrellas`), so the reconciler parks it without telling a
    person: the tag would only come off again at the next pass."""
    _umbrella(isolated, 50, [2, 5])
    _confirm(50)
    _blocked_round(50, "SM_50", external=False)
    B.reconcile_statuses(S.LEDGER_PATH)
    fm = _fm(next(isolated.glob("50-*.md")))
    assert fm["status"] == "draft" and B.NEEDS_HUMAN_TAG not in fm["tags"]
    assert _fm(next(isolated.glob("2-*.md")))["group"] == 50


def test_unnecessary_on_an_umbrella_does_not_release_members(isolated, monkeypatch):
    import asyncio
    from workers.sources import autocode as I
    _umbrella(isolated, 50, [2, 5])
    _confirm(50)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, ""))

    async def turn(prompt, **kw):
        return {"text": "nothing to do\n\nSPAWNED: none\n", "session_id": "s", "stop_reason": "stop",
                "num_turns": 5, "errors": [],
                "structured": {"landed": False, "acceptance": "unnecessary", "clause_outcomes": [],
                               "deferred_to": [], "summary": "already true", "spawned": []}}
    monkeypatch.setattr(C, "run_prompt_in_session", turn)
    asyncio.run(I.execute(_Item()))
    fm = _fm(next(isolated.glob("50-*.md")))
    assert fm["status"] == "done" and B.NEEDS_HUMAN_TAG in fm["tags"]
    assert "unfold_umbrella" in fm["activity_log"][-2] or "unfold_umbrella" in fm["activity_log"][-1]
    assert _fm(next(isolated.glob("2-*.md")))["group"] == 50, "members are not released automatically"


def test_the_implement_prompt_renders_members_under_an_umbrella_within_the_cap(isolated):
    from workers.sources import autocode as I
    _umbrella(isolated, 50, [2, 5])
    for m in (2, 5):
        p = next(isolated.glob(f"{m}-*.md"))
        p.write_text(p.read_text() + "y" * 30_000)
    umbrella = next(i for i in B.all_items(None) if i.id == 50)
    block = I._members_block(umbrella)
    assert block.count("<member id=") == 2 and "umbrella" in block
    assert len(block) < 2 * (24_000 // 2) + 2_000
    plain = next(i for i in B.all_items(None) if i.id == 2)
    assert I._members_block(plain) == ""


def test_item_contract_appends_members_and_keeps_the_umbrella_clauses(isolated):
    from scripts.automod import review as RV
    p = _umbrella(isolated, 50, [2, 5])
    B.update_frontmatter(p, {"acceptance_clauses": ["the floor gates again"]})
    c = RV.item_contract(50, S.LEDGER_PATH)
    assert c["clauses"] == ["the floor gates again"] and c["members"] == [2, 5]
    assert "## Members (consolidated by group triage)" in c["body"]
    assert "### #2" in c["body"] and "Member 5" in c["body"]


def test_only_worktrees_under_lloyd_work_count_as_an_open_round(monkeypatch):
    """A round's scratch checkout at /tmp/wt484 blocked every implement poll
    for eleven hours on 2026-09-13. `git worktree list` reports every
    registration; only the loop's own count."""
    from pathlib import Path
    from workers.sources import autocode as I
    root = I._LOOP_WORKTREE_ROOT
    owned, stray = I._loop_worktrees([
        str(I.LIVE_ROOT),
        str(root / "SM_20260913_011137" / "home" / "lloyd"),
        str(root / "review_cal_544" / "home" / "lloyd"),
        "/tmp/wt484",
        "/srv/somebody-elses-checkout",   # not the live repo (which is filtered), not the loop's
    ])
    assert owned == [str(root / "SM_20260913_011137" / "home" / "lloyd"),
                     str(root / "review_cal_544" / "home" / "lloyd")]
    assert stray == ["/tmp/wt484", "/srv/somebody-elses-checkout"]


def test_a_stray_worktree_does_not_block_the_loop(monkeypatch):
    from workers.sources import autocode as I
    from scripts.automod import state as S, worktree as W
    monkeypatch.setattr(S, "is_enabled", lambda root: True)
    monkeypatch.setattr(S, "is_halted", lambda: False)
    monkeypatch.setattr(S, "is_broken", lambda: False)
    monkeypatch.setattr(S, "read_current", lambda: None)
    monkeypatch.setattr(S, "read_rollback_request", lambda: None)
    monkeypatch.setattr(W, "prune_orphans", lambda root: [str(I.LIVE_ROOT), "/tmp/wt484"])
    assert I._loop_is_free() == (True, "free")
    monkeypatch.setattr(W, "prune_orphans", lambda root: [
        str(I.LIVE_ROOT), str(I._LOOP_WORKTREE_ROOT / "SM_20260913_101500" / "home" / "lloyd")])
    ok, why = I._loop_is_free(1)
    assert ok is False and "1 worktree" in why


# ===========================================================================
# Review of the throughput branch, 2026-09-14: what `spent` does not know
# ===========================================================================

def test_an_item_whose_landing_is_in_flight_is_never_retriaged(isolated, monkeypatch, tmp_path):
    """After `automod_land` the turn ends and `finished` is written; `promoted`
    arrives only after the idle wait, a re-gate and the restart. In between the
    item reads `spent`, and re-triage re-judged a change about to go live."""
    import os
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    monkeypatch.setattr(S, "read_current", lambda: None)
    write_item(isolated, 940)
    _spent_after_review(940, round_id="SM_LAND")
    # #3926: a *.running marker now counts as live only when the pid at it
    # is an automod process. These fixtures plant a live pid that is not one
    # (this pytest process, or pid 1), and identity is not their subject —
    # tests/test_automod_marker_identity.py pins that leg. Liveness here stays
    # what it was: `pid_alive`, so a dead pid still reads stale.
    monkeypatch.setattr(S, "marker_pid_is_live",
                        lambda pid, started_at=None: S.pid_alive(pid))
    S.write_land_marker("SM_LAND", pid=os.getpid())
    assert B.retriage_spent_items(S.LEDGER_PATH) == []
    S.clear_land_marker("SM_LAND")
    monkeypatch.setattr(S, "read_current", lambda: {"round_id": "SM_LAND", "state": "landing"})
    assert B.retriage_spent_items(S.LEDGER_PATH) == [], "named by current.json"
    monkeypatch.setattr(S, "read_current", lambda: None)
    from scripts.automod import worktree as W
    (tmp_path / "wt").mkdir()
    monkeypatch.setattr(W, "worktree_path", lambda rid: tmp_path / "wt")
    assert B.retriage_spent_items(S.LEDGER_PATH) == [], "its worktree is still there"
    monkeypatch.setattr(W, "worktree_path", lambda rid: tmp_path / "gone")
    assert [r["item_id"] for r in B.retriage_spent_items(S.LEDGER_PATH)] == [940]


# ── No needs-human hand-off while the round is alive or a re-triage is owed ──
#
# The #904 measure over the live ledger (2026-09-24): of 103 needs-human
# hand-offs in a week, most were undone within the hour — by the loop's own
# re-triage (the turn-end reconcile parked items housekeeping re-triaged
# minutes later: #1240, 38 s), or by the reaper moving an item back to
# `up_next` once the round the reconciler had called spent was actually over
# (#1143 was parked at 02:46Z on 09-18 while its gate was on the tests rung).

def _second_spend(item_id, round_id):
    """An item whose one re-triage is used and whose next attempt is spent too."""
    S.append_event({"event": "backlog_retriage", "item_id": item_id, "ts": 1.0}, path=S.LEDGER_PATH)
    _spent_after_review(item_id, round_id=round_id)


@pytest.mark.parametrize("alive", ["gate", "land", "current", "worktree", "started"])
def test_no_hand_off_while_the_round_is_alive(isolated, monkeypatch, tmp_path, alive):
    """`items_with_unfinished_rounds` is what retriage and the umbrella unfold
    already skip; the reconciler's spent park reads the same set. Pinned on a
    SECOND spend, where a person really is next, so only the liveness guard
    can be what keeps the tag off."""
    import os
    from scripts.automod import worktree as W
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    monkeypatch.setattr(S, "read_current", lambda: None)
    monkeypatch.setattr(W, "worktree_path", lambda rid: tmp_path / "gone")
    write_item(isolated, 950)
    _second_spend(950, "SM_ALIVE")
    B.set_status(950, "in_progress", "its round is running")
    if alive == "gate":
        monkeypatch.setattr(S, "gate_in_progress", lambda rid: rid == "SM_ALIVE")
    elif alive == "land":
        # #3926: a *.running marker now counts as live only when the pid at it is
        # an automod process. This fixture plants a live pid that is not one (this
        # pytest process), and identity is not the subject here —
        # tests/test_automod_marker_identity.py pins that leg. Liveness stays what
        # it was: `pid_alive`, so a dead pid still reads stale.
        monkeypatch.setattr(S, "marker_pid_is_live",
                            lambda pid, started_at=None: S.pid_alive(pid))
        S.write_land_marker("SM_ALIVE", pid=os.getpid())
    elif alive == "current":
        monkeypatch.setattr(S, "read_current", lambda: {"round_id": "SM_ALIVE", "state": "landing"})
    elif alive == "worktree":
        (tmp_path / "wt").mkdir()
        monkeypatch.setattr(W, "worktree_path", lambda rid: tmp_path / "wt")
    else:  # a second turn opened on the item after the finished row
        S.append_event({"event": "backlog_implement", "item_id": 950, "phase": "started"},
                       path=S.LEDGER_PATH)
    assert 950 in B.items_with_unfinished_rounds(S.LEDGER_PATH)
    want = B.desired_statuses(S.LEDGER_PATH)[950]
    assert want[0] == "in_progress" and len(want) == 2, want
    assert B.reconcile_statuses(S.LEDGER_PATH) == [], "already in_progress: nothing moves"
    assert B.NEEDS_HUMAN_TAG not in B.item_by_id(950).tags and _owed_kinds(950) == []
    assert not [e for e in S.read_events(path=S.LEDGER_PATH)
                if e.get("event") == "status_moved" and e.get("to") == "draft"]

    # The round ends: now, and only now, the decision is owed (to owed-check).
    S.clear_land_marker("SM_ALIVE")
    monkeypatch.setattr(S, "gate_in_progress", lambda rid: False)
    monkeypatch.setattr(S, "read_current", lambda: None)
    monkeypatch.setattr(W, "worktree_path", lambda rid: tmp_path / "gone")
    if alive == "started":
        S.append_event({"event": "backlog_implement", "item_id": 950, "phase": "finished",
                        "round_id": "SM_ALIVE", "stop_reason": "stop"}, path=S.LEDGER_PATH)
    moved = B.reconcile_statuses(S.LEDGER_PATH)
    assert [(m["from"], m["to"]) for m in moved] == [("in_progress", "draft")]
    assert B.NEEDS_HUMAN_TAG not in B.item_by_id(950).tags
    assert _owed_kinds(950) == ["decide"]


def test_a_hand_off_while_the_round_is_alive_is_taken_back(isolated, monkeypatch, tmp_path):
    """An item the old rule already parked `draft` + needs-human under a live
    gate goes back to `in_progress` and loses the tag."""
    monkeypatch.setattr(S, "read_current", lambda: None)
    write_item(isolated, 951)
    _second_spend(951, "SM_G")
    B.set_status(951, "draft", "old rule", add_tags=(B.NEEDS_HUMAN_TAG,))
    monkeypatch.setattr(S, "gate_in_progress", lambda rid: rid == "SM_G")
    moved = B.reconcile_statuses(S.LEDGER_PATH)
    assert [(m["from"], m["to"]) for m in moved] == [("draft", "in_progress")]
    assert B.NEEDS_HUMAN_TAG not in B.item_by_id(951).tags


def test_no_hand_off_while_the_re_triage_is_owed(isolated, monkeypatch):
    """The turn-end reconcile runs without the re-triage pass beside it, so a
    first spend used to be parked needs-human and re-triaged at the next
    housekeeping pass. `second_life_owed` — the rule the review-disagreement
    announcement already reads — keeps the tag off until the second life is
    used; the second spend is a person's, as before."""
    monkeypatch.setattr(S, "read_current", lambda: None)
    write_item(isolated, 952)
    _spent_after_review(952, round_id="SM_1")
    B.set_status(952, "in_progress", "its turn was running")
    assert B.second_life_owed(B.item_by_id(952), S.LEDGER_PATH)
    moved = B.reconcile_statuses(S.LEDGER_PATH)        # what `execute` runs at turn end
    assert [(m["from"], m["to"]) for m in moved] == [("in_progress", "draft")]
    item = B.item_by_id(952)
    assert B.NEEDS_HUMAN_TAG not in item.tags
    assert "second life" in B._split_frontmatter(item.path.read_text())[0]["activity_log"][-1]
    # Housekeeping takes it from there, and nothing had to be taken back.
    assert [r["item_id"] for r in B.retriage_spent_items(S.LEDGER_PATH)] == [952]
    assert B.reconcile_statuses(S.LEDGER_PATH) == []
    # A second confirmation and a second spend: now a person decides.
    _spent_after_review(952, round_id="SM_2")
    assert not B.second_life_owed(B.item_by_id(952), S.LEDGER_PATH)
    B.reconcile_statuses(S.LEDGER_PATH)
    assert B.NEEDS_HUMAN_TAG not in B.item_by_id(952).tags
    assert _owed_kinds(952) == ["decide"]
    hand_offs = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "status_moved"
                 and e.get("owed")]
    assert len(hand_offs) == 1, "exactly one hand-off to owed-check, and it stuck"
    assert not any(e.get("needs_human") for e in S.read_events(path=S.LEDGER_PATH)
                   if e.get("event") == "status_moved"), "never a hand-off to a person"


def test_a_spend_waiting_on_an_open_blocker_is_still_handed_off(isolated, monkeypatch):
    """Re-triage waits for an open deferral target, and what it waits on is
    often a person's: #1342 and #731 deferred to each other on 2026-09-21 and
    Alan closed both from the needs-human pile. Holding the tag there would
    park them untagged for good, so a deferral keeps today's hand-off; the
    re-triage still follows once the blocker closes."""
    monkeypatch.setattr(S, "read_current", lambda: None)
    write_item(isolated, 954)
    write_item(isolated, 955, name="Its blocker")
    _confirm(954)
    S.append_event({"event": "backlog_implement", "item_id": 954, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": 954, "phase": "finished",
                    "round_id": None, "stop_reason": "stop",
                    "outcome": {"landed": False, "acceptance": "deferred", "deferred_to": [955]}},
                   path=S.LEDGER_PATH)
    assert B.implement_outcomes(S.LEDGER_PATH)[954][0] == "spent"
    assert B.retriage_spent_items(S.LEDGER_PATH) == [], "waits for #955"
    B.reconcile_statuses(S.LEDGER_PATH)
    assert _owed_kinds(954) == ["decide"]
    B.set_status(955, "done", "the blocker landed")
    assert [r["item_id"] for r in B.retriage_spent_items(S.LEDGER_PATH)] == [954]
    assert B.NEEDS_HUMAN_TAG not in B.item_by_id(954).tags
    assert _owed_kinds(954) == [], "re-triage took it back: the decision is moot"


def test_with_retriage_off_a_first_spend_is_owed_at_once(isolated, monkeypatch):
    """`retriage_spent: false` means no second life is coming, so waiting for
    one would strand the item. Housekeeping and the turn-end reconcile both
    pass the switch."""
    monkeypatch.setattr(S, "read_current", lambda: None)
    write_item(isolated, 953)
    _spent_after_review(953)
    B.reconcile_statuses(S.LEDGER_PATH, retriage_enabled=False)
    assert _owed_kinds(953) == ["decide"]
    seen = {}
    _housekeeping_counter(monkeypatch)
    monkeypatch.setattr(B, "reconcile_statuses", lambda ledger, **kw: seen.update(kw) or [])
    monkeypatch.setattr(B, "release_held_confirmations", lambda *a, **k: [])
    I._housekeeping({"retriage_spent": False})
    assert seen.get("retriage_enabled") is False


def test_a_marked_item_never_goes_to_up_next_before_its_second_triage(isolated):
    """A human reopen after the mark, or a landing that raced it, left the item
    `up_next` with no post-mark confirmation: in neither `ready_confirmed` nor
    the triage pool — stranded."""
    write_item(isolated, 941)
    _spent_after_review(941)
    B.retriage_spent_items(S.LEDGER_PATH)
    B.reopen_item(941, "a human wants another go", ledger=S.LEDGER_PATH)
    want = B.desired_statuses(S.LEDGER_PATH).get(941)
    assert want and want[0] == "draft", want
    B.reconcile_statuses(S.LEDGER_PATH)
    assert B.select_candidate(S.LEDGER_PATH).id == 941, "triage can reach it"


def test_a_turn_a_landing_drain_refused_is_not_an_attempt(isolated):
    """`started` then `skipped` read as `spent`: a turn that never ran lost its
    item — and, with re-triage, its contract."""
    write_item(isolated, 942, status="up_next")
    _confirm(942)
    for _ in range(3):
        S.append_event({"event": "backlog_implement", "item_id": 942, "phase": "started"},
                       path=S.LEDGER_PATH)
        S.append_event({"event": "backlog_implement", "item_id": 942, "phase": "skipped",
                        "reason": "landing in progress"}, path=S.LEDGER_PATH)
    assert 942 not in B.implement_outcomes(S.LEDGER_PATH)
    assert B.select_confirmed(S.LEDGER_PATH)[0].id == 942
    assert B.retriage_spent_items(S.LEDGER_PATH) == []


def test_a_live_round_row_declines_before_the_board_walk(isolated, monkeypatch, tmp_path):
    """`select_confirmed` is ~2 s over the live board; a decline retries every
    60 s. The queue is asked first."""
    from workers.queue import WorkQueue
    from workers.sources import DECLINED
    q = WorkQueue(tmp_path / "workers.db")
    _housekeeping_counter(monkeypatch)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (True, "free"))
    q.enqueue(I.NAME, "round", dedup_key=I.DEDUP_KEY)
    walked = []
    monkeypatch.setattr(B, "select_confirmed", lambda ledger: walked.append(1))
    assert asyncio.run(I.enqueue_if_due(q, {"interval_seconds": 900})) == DECLINED
    assert walked == [] and q.has_live(I.DEDUP_KEY)


def test_the_reaper_reaps_nothing_when_it_cannot_tell_which_sessions_are_busy(isolated, monkeypatch, tmp_path):
    import time as _t
    import app.sessions_io as sio
    write_item(isolated, 2)
    aborted = _reaper_env(monkeypatch, tmp_path, observed=False)

    def broken():
        raise RuntimeError("snapshot unavailable")
    monkeypatch.setattr(sio, "active_sessions_snapshot", broken)
    _finished()
    assert I.reap_abandoned_rounds(now=_t.time() + 1) == [] and aborted == []


# ===========================================================================
# A turn the backend restarted under
#
# 2026-09-15 04:48:34Z: systemd-oomd killed the whole unit two minutes into
# #1131's round. Everything came back in half a minute; the turn did not, and
# it had written `started` and nothing after — which is what a live turn
# looks like. The reaper reads only terminal rows, so the round stayed open
# and every autocode poll declined for thirteen and a half hours.
# ===========================================================================

def _started(item, ts):
    S.append_event({"event": "backlog_implement", "item_id": item, "phase": "started", "ts": ts},
                   path=S.LEDGER_PATH)


def _round_start(rid, ts, tmp_path, *, item=None):
    S.append_event({"event": "round_start", "round_id": rid, "ts": ts}, path=S.LEDGER_PATH)
    spec = {"code": {"base_commit": "abc"}}
    if item is not None:
        spec["item"] = {"id": item}
    d = tmp_path / "rounds" / rid
    d.mkdir(parents=True, exist_ok=True)
    (d / "run_spec.yaml").write_text(yaml.safe_dump(spec), encoding="utf-8")


def test_a_turn_the_backend_restarted_under_is_settled_and_its_round_reaped(isolated, monkeypatch, tmp_path):
    import time as _t
    write_item(isolated, 1131, status="in_progress")
    _confirm(1131)
    aborted = _reaper_env(monkeypatch, tmp_path, observed=False)
    now = _t.time()
    _started(1131, now - 150)
    _round_start("SM_OOM", now - 134, tmp_path, item=1131)
    boot = now - 100

    # Before: indistinguishable from a live turn, and invisible to the reaper.
    assert 1131 in B.items_with_unfinished_rounds(S.LEDGER_PATH)
    assert I.reap_abandoned_rounds() == [] and aborted == []

    out = I.settle_orphaned_turns(boot_ts=boot)
    assert [(r["item_id"], r["phase"], r["round_id"]) for r in out] == [(1131, "infra_failed", "SM_OOM")]
    assert B.implement_outcomes(S.LEDGER_PATH)[1131][0] == "infra", "a crash is not the item's attempt"
    assert "backend restarted" in next(isolated.glob("1131-*.md")).read_text()

    reaped = I.reap_abandoned_rounds()
    assert [r["round_id"] for r in reaped] == ["SM_OOM"] and aborted == ["SM_OOM"]
    assert B.select_confirmed(S.LEDGER_PATH)[0].id == 1131, "offered again"
    assert I.settle_orphaned_turns(boot_ts=boot) == [], "settled once, not on every pass"


def test_a_turn_started_after_the_boot_is_this_process_s_own(isolated, monkeypatch, tmp_path):
    import time as _t
    write_item(isolated, 2)
    _reaper_env(monkeypatch, tmp_path, observed=False)
    now = _t.time()
    _started(2, now - 5)
    assert I.settle_orphaned_turns(boot_ts=now - 60) == []
    # ...and a turn from before the boot that DID finish is not an orphan.
    write_item(isolated, 3)
    _started(3, now - 300)
    _finished("SM_DONE", item=3)
    assert I.settle_orphaned_turns(boot_ts=now - 60) == []


def test_the_next_items_live_round_is_never_blamed_on_a_dead_turn(isolated, monkeypatch, tmp_path):
    """`_round_opened_since` takes the last round at or after a time. After a
    restart that is the next item's live round, and the reaper would abort it."""
    import time as _t
    for i in (2, 3):
        write_item(isolated, i)
    aborted = _reaper_env(monkeypatch, tmp_path, observed=False)
    now = _t.time()
    boot = now - 100
    _started(2, now - 200)
    # In the dead turn's window, but bound to another item: not its round.
    _round_start("SM_HUMAN", now - 190, tmp_path, item=77)
    # After the boot: item 3's live round, and a human's round that binds no
    # item — only the boot bound keeps that one from the dead turn.
    _started(3, now - 50)
    _round_start("SM_LIVE", now - 40, tmp_path, item=3)
    _round_start("SM_AFTER", now - 30, tmp_path)

    out = I.settle_orphaned_turns(boot_ts=boot)
    assert [(r["item_id"], r["round_id"]) for r in out] == [(2, None)]
    assert I.reap_abandoned_rounds() == [] and aborted == []
    assert 3 in B.items_with_unfinished_rounds(S.LEDGER_PATH), "item 3 is untouched"


def test_outside_the_backend_nothing_is_settled(isolated, monkeypatch, tmp_path):
    """From a CLI every live turn started before the process did."""
    import time as _t
    import workers.pool as P
    write_item(isolated, 2)
    _started(2, _t.time() - 10_000)
    monkeypatch.setattr(P, "get_pool", lambda: None)
    assert I._backend_boot_ts() is None
    assert I.settle_orphaned_turns() == []


def test_the_backend_boot_is_the_process_not_the_pool(monkeypatch):
    """The enable route stops and restarts the pool in place, and a turn
    whose client went away keeps running in the backend."""
    import psutil
    import workers.pool as P
    monkeypatch.setattr(P, "get_pool", lambda: object())
    assert I._backend_boot_ts() == pytest.approx(psutil.Process().create_time())


def test_orphans_are_settled_at_the_first_poll_after_a_boot_and_only_then(isolated, monkeypatch, tmp_path):
    from workers.queue import WorkQueue
    q = WorkQueue(tmp_path / "workers.db")
    calls = _housekeeping_counter(monkeypatch)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (False, "a round is already open (1 worktree(s))"))
    monkeypatch.setitem(I._boot_settled, "done", False)
    settled = []
    monkeypatch.setattr(I, "settle_orphaned_turns",
                        lambda: settled.append(1) or [{"round_id": "SM_OOM"}])
    cfg = {"interval_seconds": 900}
    asyncio.run(I.enqueue_if_due(q, cfg))   # boot pass, housekeeping, and the held look: three
    assert settled == [1] and calls["reap"] == 3, "the boot pass reaps what it settled, at once"
    asyncio.run(I.enqueue_if_due(q, cfg))   # the second look is held too: one more
    assert settled == [1], "once per process"
    assert calls["reap"] == 4 and calls["board"] == 1


def test_a_failed_boot_pass_is_retried(isolated, monkeypatch, tmp_path):
    from workers.queue import WorkQueue
    q = WorkQueue(tmp_path / "workers.db")
    _housekeeping_counter(monkeypatch)
    monkeypatch.setattr(I, "_loop_is_free", lambda: (False, "busy"))
    monkeypatch.setitem(I._boot_settled, "done", False)
    tries = []

    def flaky():
        tries.append(1)
        if len(tries) == 1:
            raise OSError("ledger unreadable")
        return []
    monkeypatch.setattr(I, "settle_orphaned_turns", flaky)
    for _ in range(3):
        asyncio.run(I.enqueue_if_due(q, {"interval_seconds": 900}))
    assert len(tries) == 2


def test_a_zombie_marker_process_is_dead(tmp_path):
    """The detached land child is never waited on by lloyd-mcp; dead, it is a
    zombie `kill(pid, 0)` still answers, and its marker read as live."""
    import subprocess
    import time as _t
    child = subprocess.Popen(["true"])
    for _ in range(100):
        stat = Path(f"/proc/{child.pid}/stat").read_text()
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            break
        _t.sleep(0.02)
    assert S.pid_alive(child.pid) is False
    child.wait()


def test_a_string_tags_field_survives_the_writers(isolated):
    """The eval digest has written `tags` as a string that looks like a list;
    the writers iterated it one character per tag."""
    p = write_item(isolated, 943)
    p.write_text(p.read_text().replace("tags:\n- backlog\n", "tags: '[youtube-eval, ai-engineer]'\n", 1))
    B.tag_item(943, add=(B.RETRIAGE_TAG,))
    fm = yaml.safe_load(p.read_text().split("---")[1])
    assert fm["tags"] == ["youtube-eval", "ai-engineer", B.RETRIAGE_TAG]
    B.set_status(943, "up_next", "test")
    B.update_frontmatter(p, {"parent": 1}, remove_tags=("ai-engineer",))
    fm = yaml.safe_load(p.read_text().split("---")[1])
    assert fm["tags"] == ["youtube-eval", B.RETRIAGE_TAG] and fm["status"] == "up_next"


def _set_tags(path: Path, tags: list) -> None:
    """Give the item exactly these tags, through the module's own writer, so the
    fixture starts from a shape the loop really produces."""
    assert B.update_frontmatter(path, {"tags": list(tags)})
    assert B._split_frontmatter(path.read_text(encoding="utf-8"))[0]["tags"] == list(tags)


def _retag_as_a_string(path: Path) -> None:
    """Rewrite the item so its `tags` is the *string* that looks like a list — the
    shape `youtube_digest` shipped four of, and the reason `app/backlog_tags.py`
    exists. Same content, wrong YAML shape: the way a model answers the schema's
    array with prose."""
    fm, body = B._split_frontmatter(path.read_text(encoding="utf-8"))
    fm["tags"] = "[" + ", ".join(str(t) for t in fm["tags"]) + "]"
    _rewrite(path, fm, body)


def _untag(path: Path) -> None:
    """Drop the item's `tags` key entirely — the common shape for an item nobody
    has tagged, which a closer must not turn into `tags: []`."""
    fm, body = B._split_frontmatter(path.read_text(encoding="utf-8"))
    fm.pop("tags", None)
    _rewrite(path, fm, body)


def _rewrite(path: Path, fm: dict, body: str) -> None:
    """Re-dump front matter over the body, the way the module's own writers do —
    so these fixtures exercise the real YAML round trip, not a hand-rolled one."""
    path.write_text("---\n" + yaml.dump(fm, default_flow_style=False, allow_unicode=True,
                                        sort_keys=False) + "---\n" + body, encoding="utf-8")


def test_the_two_closers_normalise_a_string_tags_field_before_subtracting(isolated):
    """#1146 put a tag REMOVAL into `close_landed` and `record_verdict`, and a
    removal is the louder half of the `normalize_tags` rule: iterating a `tags`
    field YAML handed back as a string yields one character per tag, so subtracting
    `needs-human` from `tags: '[youtube-eval, needs-human]'` writes back a run of
    one-letter tags over the item's real ones. `tag_item` and `set_status` already
    observe the rule (`test_a_string_tags_field_survives_the_writers`); these two
    writers did not need to until this round made them edit tags. Both closers must
    land the item `done` with `needs-human` gone and the other tags intact as words.
    """
    # --- close_landed(close=True) -------------------------------------------
    p = write_item(isolated, 944, status="draft")
    _set_tags(p, ["youtube-eval", B.NEEDS_HUMAN_TAG, "spawned-by-autocode"])
    _retag_as_a_string(p)
    item = B.item_by_id(944)
    assert B.NEEDS_HUMAN_TAG in item.tags, "fixture starts tagged"
    B.close_landed(item, commit="c" * 40, round_id="SM_944", settled_at="s",
                   close=True, why="acceptance check met")
    fm = _fm(p)
    assert fm["status"] == "done"
    assert B.NEEDS_HUMAN_TAG not in fm["tags"], "the close removed the tag"
    assert fm["tags"] == ["youtube-eval", "spawned-by-autocode"], \
        f"the surviving tags must be words, not characters: {fm['tags']}"
    # --- record_verdict(close=True) -----------------------------------------
    p2 = write_item(isolated, 945, status="draft")
    _set_tags(p2, ["youtube-eval", B.NEEDS_HUMAN_TAG])
    _retag_as_a_string(p2)
    item2 = B.item_by_id(945)
    assert B.NEEDS_HUMAN_TAG in item2.tags, "fixture starts tagged"
    B.record_verdict(item2, "stale", "no live instance reproduces", close=True)
    fm2 = _fm(p2)
    assert fm2["status"] == "done" and B.NEEDS_HUMAN_TAG not in fm2["tags"]
    assert fm2["tags"] == ["youtube-eval"], \
        f"the close must subtract, not shred: {fm2['tags']}"


def test_a_close_never_invents_a_tags_field(isolated):
    """The removal has to stay a subtraction. An item with no `tags` key is the
    common shape, and a closer that wrote the list it computed unconditionally
    would add `tags: []` to every file it closed — the `changed` rule
    `update_frontmatter` enforces for exactly that reason. Since 2026-09-27 a
    passed `needs-human` is dropped too (what is owed is the `owed` list), so
    that close invents no key either."""
    p = write_item(isolated, 946, status="draft")
    _untag(p)
    assert "tags" not in _fm(p), "fixture carries no tags field"
    B.close_landed(B.item_by_id(946), commit="d" * 40, round_id="SM_946", settled_at="s",
                   close=True, why="acceptance check met")
    fm = _fm(p)
    assert fm["status"] == "done"
    assert "tags" not in fm, f"a plain close must not invent a tags field: {fm.get('tags')}"
    p2 = write_item(isolated, 947, status="draft")
    _untag(p2)
    B.close_landed(B.item_by_id(947), commit="e" * 40, round_id="SM_947", settled_at="s",
                   close=True, why="met, and a person owes a check",
                   tags=(B.NEEDS_HUMAN_TAG,))
    assert "tags" not in _fm(p2), "a passed needs-human is dropped, not written"


# ===========================================================================
# An orphan round: opened by a tool, named by no implement row (2026-09-17)
# ===========================================================================

def _orphan_round(rid, ts, tmp_path, *, item=None, opened_by="tool", session="s1"):
    row = {"event": "round_start", "round_id": rid, "ts": ts, "opened_by": opened_by}
    if session:
        row["session_id"] = session
    if item is not None:
        row["item_id"] = item
    S.append_event(row, path=S.LEDGER_PATH)
    d = tmp_path / "rounds" / rid
    d.mkdir(parents=True, exist_ok=True)
    (d / "run_spec.yaml").write_text(yaml.safe_dump({"code": {"base_commit": "abc"}}), encoding="utf-8")


def test_the_reaper_closes_a_tool_opened_round_no_implement_row_names(isolated, monkeypatch, tmp_path):
    """SM_20260917_003459: a person typed `continue` into the autocode session
    after its round was reaped; the turn opened a new round and died. No
    implement row named it, so nothing could close it and `_loop_is_free`
    read the loop as busy until a human aborted it."""
    import time as _t
    write_item(isolated, 1199, status="in_progress")
    # `closes_worktree` because this node's last line is the BOARD's state after both
    # reaps, and the unfinished-round guard the reaper now consults reads worktree
    # existence: with a shared tree left standing, the second close would correctly read
    # the item as still mid-round (of the first round, whose tree the fixture never took
    # away) and hold the status. Per-round trees is the world the guard reasons about.
    aborted = _reaper_env(monkeypatch, tmp_path, observed=False,
                          closes_worktree=True, rounds=("SM_PREV", "SM_ORPHAN"))
    _finished("SM_PREV", session="s1", item=1199)
    now = _t.time() + 1
    _orphan_round("SM_ORPHAN", now - I.ORPHAN_ROUND_MIN_AGE_SECONDS - 5, tmp_path, item=1199)
    # SM_PREV is reaped by the first pass (its own row), SM_ORPHAN by the second.
    out = I.reap_abandoned_rounds(now=now)
    assert sorted(aborted) == ["SM_ORPHAN", "SM_PREV"]
    rec = [e for e in S.read_events(path=S.LEDGER_PATH)
           if e.get("event") == "round_abandoned" and e["round_id"] == "SM_ORPHAN"][0]
    assert rec["item_id"] == 1199 and "orphan" in rec["reason"] and rec["branch"] == "automod/SM_ORPHAN"
    assert B.item_by_id(1199).status == "up_next"
    assert I.reap_abandoned_rounds(now=now) == [], "reaped once"
    assert {r["round_id"] for r in out} == {"SM_ORPHAN", "SM_PREV"}


def test_an_orphan_is_left_while_young_busy_or_a_persons(isolated, monkeypatch, tmp_path):
    import time as _t
    write_item(isolated, 1199)
    now = _t.time()
    aborted = _reaper_env(monkeypatch, tmp_path, observed=False, busy=("s-busy",))
    _orphan_round("SM_YOUNG", now - 30, tmp_path, item=1199)                              # opener just returned
    _orphan_round("SM_BUSY", now - 7200, tmp_path, item=1199, session="s-busy")            # turn still running
    _orphan_round("SM_CLI", now - 7200, tmp_path, item=1199, opened_by="cli", session="")  # a person's round
    S.append_event({"event": "round_start", "round_id": "SM_LEGACY", "ts": now - 7200,
                    "item_id": 1199}, path=S.LEDGER_PATH)                                  # no opened_by at all
    assert I.reap_abandoned_rounds(now=now) == [] and aborted == []
    # A round some implement row names is the first pass's business, not this one's.
    _orphan_round("SM_NAMED", now - 7200, tmp_path, item=1199)
    S.append_event({"event": "backlog_implement", "item_id": 1199, "phase": "started",
                    "round_id": "SM_NAMED", "session_id": "s1"}, path=S.LEDGER_PATH)
    assert I.reap_abandoned_rounds(now=now) == [] and aborted == []


def test_a_tool_opened_round_records_who_opened_it(monkeypatch, tmp_path):
    """`R.start` stamps `opened_by` and the session on the ledger row, and the
    MCP tool passes `tool` plus the calling session; the CLI passes nothing
    and reads `cli`."""
    import inspect
    from scripts.automod import round as R
    sig = inspect.signature(R.start)
    assert sig.parameters["opened_by"].default == "cli" and "session_id" in sig.parameters
    src = inspect.getsource(R.start)
    assert '"opened_by": opened_by' in src and '"session_id": session_id' in src
    from agent_mcp import automod as A
    asrc = inspect.getsource(A)
    assert 'opened_by="tool"' in asrc and "current_session_id.get" in asrc


# ===========================================================================
# The prompts carry the two rules #1199 taught (2026-09-17)
# ===========================================================================

def test_the_implement_prompt_says_abort_on_a_late_refusal_and_never_restart():
    p = I.PROMPT.format(**{k: "x" for k in _format_keys(I.PROMPT)})
    # The late-refusal rule is rendered in minutes since 2026-12-24 (iterations
    # never bound a round); with the resume arm off it is still the abort.
    assert "{late_refusal}" in I.PROMPT
    import workers.sources.autocode as _I
    off = _I._source_cfg
    try:
        _I._source_cfg = lambda name: {"resume_refused_gates": False}
        rule = _I._late_refusal_rule()
    finally:
        _I._source_cfg = off
    assert "minutes of your clock left is an abort" in rule
    assert "`automod_abort` (branch kept" in rule
    assert "Never restart an engine or a service from a round" in p
    assert len(I.PROMPT) < 6_300, "the template's bound (tests/test_prompt_pacing_and_ordering.py)"


def test_the_triage_prompt_forbids_pinning_an_invariant_the_tree_does_not_hold():
    assert "A clause pins the change, never an invariant the tree does not already hold." in M.PROMPT
    assert "byte-identical" in M.PROMPT and "#1199" in M.PROMPT


def test_absence_greps_are_scoped_to_lloyds_own_code_in_both_prompts():
    """#747: #540's "returns zero matches" grep returned 740, every hit in a
    vendored tree. Triage names the trees; implement, at its length bound,
    names the command that excludes them all."""
    for tree in (".venvs", "llama.cpp", "qmd", "node_modules", ".git"):
        assert f"--exclude-dir={tree}" in M.PROMPT, tree
    assert "`git grep`" in M.PROMPT
    assert "Absence greps: `git grep`, not `grep -r`." in I.PROMPT


def _format_keys(template: str) -> set[str]:
    import string
    return {f for _, f, _, _ in string.Formatter().parse(template) if f}



# ===========================================================================
# A landing in flight is a round in flight (2026-09-17)
# ===========================================================================

def test_an_item_whose_landing_is_mid_drain_stays_in_progress(isolated, monkeypatch):
    """#1199: the turn's `finished` row landed at 03:21:56Z, `promoted` at
    03:23:19Z, and the reconcile in between parked it needs-human as spent."""
    write_item(isolated, 1199, status="in_progress")
    _confirm(1199)
    S.append_event({"event": "backlog_implement", "item_id": 1199, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": 1199, "phase": "finished",
                    "round_id": "SM_LAND", "stop_reason": "stop",
                    "outcome": {"landed": True, "acceptance": "met"}}, path=S.LEDGER_PATH)
    monkeypatch.setattr(S, "land_in_progress", lambda rid: {"pid": 1} if rid == "SM_LAND" else None)
    status, why, *rest = B.desired_statuses(S.LEDGER_PATH)[1199]
    assert status == "in_progress" and "in flight" in why, (status, why)
    moves = B.reconcile_statuses(S.LEDGER_PATH)
    assert all(m["to"] == "in_progress" for m in moves), moves
    assert B.item_by_id(1199).status == "in_progress" and B.NEEDS_HUMAN_TAG not in B.item_by_id(1199).tags
    # The promoter died without a `promoted` row: the marker is gone, and the
    # old reading (spent, a human decides) is the right one again.
    monkeypatch.setattr(S, "land_in_progress", lambda rid: None)
    status, why, *rest = B.desired_statuses(S.LEDGER_PATH)[1199]
    assert status == "draft" and rest == [], "its re-triage is owed before a person is"
    status, why, *rest = B.desired_statuses(S.LEDGER_PATH, retriage_enabled=False)[1199]
    assert status == "draft" and rest == [True]
    # The promotion recorded: under observation, and still in progress.
    monkeypatch.setattr(S, "land_in_progress", lambda rid: None)
    S.append_event({"event": "promoted", "round_id": "SM_LAND", "commit": "d" * 40}, path=S.LEDGER_PATH)
    status, why, *rest = B.desired_statuses(S.LEDGER_PATH)[1199]
    assert status == "in_progress" and "observation" in why


# ── #3684: a settled promotion stops being called "under observation" ──────

SETTLE_SHA = "9e371e" + "0" * 34


def _promoted_but_unswept(isolated, item_id, rid, commit):
    """An open item whose round finished, promoted `commit`, and whose landing
    sweep has not run — the state between the guardian's `settled` row and the
    `item_landed` row."""
    write_item(isolated, item_id, status="in_progress")
    _confirm(item_id)
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "finished",
                    "round_id": rid, "stop_reason": "stop",
                    "outcome": {"landed": True, "acceptance": "met"}}, path=S.LEDGER_PATH)
    S.append_event({"event": "promoted", "round_id": rid, "commit": commit}, path=S.LEDGER_PATH)


def test_a_settled_promotion_is_not_called_under_observation(isolated):
    """#3684 clauses 1 and 3. The guardian appended `settled` for the promoted
    commit and the landing sweep has still not appended `item_landed`, so the
    reason must say the promotion settled and that row is unwritten — no form of
    "observ" — while the destination stays `in_progress`.

    The window is every landing, not a corner. #3684's triage on 2026-11-01 joined
    each `settled` commit to the later `item_landed` row naming the same commit
    over the live ledger and measured 362 joins over 375 settled rows at median
    gap 744 s, max 1707 s and zero rows with a 0 s gap; the gate's review re-ran
    that join the same day at 365 joins over 381 settled rows with the same
    median and max. The counts grow with the ledger, so they are dated — what
    they establish is the non-zero gap. For all of it `promotion_ruling` was
    handing a writer that tried to move the item, and owed-check was reading,
    that the guardian had not ruled yet — the opposite of what the ledger says.
    Settling changes nothing about the promotion, so only the sentence moves
    here: `closing`, not the status, is where a settled-but-unswept landing is
    decided."""
    _promoted_but_unswept(isolated, 9001, "SM_SETTLE", SETTLE_SHA)
    status, why, *rest = B.desired_statuses(S.LEDGER_PATH)[9001]
    assert status == "in_progress" and "observation" in why, \
        "promoted with no `settled` row is the case the phrase is reserved for"
    S.append_event({"event": "settled", "commit": SETTLE_SHA}, path=S.LEDGER_PATH)
    status, why, *rest = B.desired_statuses(S.LEDGER_PATH)[9001]
    assert status == "in_progress", "the settlement changes the sentence, not the destination"
    assert "observ" not in why, why
    assert "settled" in why and "item_landed" in why, \
        f"it must name the ruling and the row still unwritten: {why!r}"
    # `reconcile_statuses` stores the reason through `why[:200]` into the
    # `status_moved` row, so a longer sentence arrives cut.
    assert len(why) <= 200, f"reason is {len(why)} chars, past the [:200] store: {why!r}"


def test_the_settled_reason_survives_the_status_moved_row_whole(isolated):
    """#3684 clause 4: `reconcile_statuses` stores the reason through `why[:200]`
    into the `status_moved` row, so a sentence past 200 characters reaches a human
    or a worker cut mid-thought. The settled reason is 69 characters, and this
    reads the LEDGER ROW rather than the tuple: the row is what the activity log
    and `board_decisions` show.

    It also pins the definition the reason now defers to — the steward prompt
    literal in `workers/sources/board_steward.py` still reserves "under
    observation" for a promotion with no `settled` row and no rollback, which is
    the case this round deliberately left alone (the prompt is not in this diff)."""
    _promoted_but_unswept(isolated, 9003, "SM_LONG", SETTLE_SHA)
    S.append_event({"event": "settled", "commit": SETTLE_SHA}, path=S.LEDGER_PATH)
    moves = B.reconcile_statuses(S.LEDGER_PATH)
    assert [m["to"] for m in moves] == ["in_progress"], moves
    rows = [e for e in S.read_events(path=S.LEDGER_PATH)
            if e.get("event") == "status_moved" and e.get("item_id") == 9003]
    assert len(rows) == 1, rows
    reason = rows[0]["reason"]
    assert reason == ("landed; the promotion settled, the item_landed row is not written yet"), \
        f"the [:200] store cut or changed the sentence: {reason!r}"
    assert len(reason) == 69, f"69 characters is the budgeted size, got {len(reason)}"
    prompt = (Path(__file__).resolve().parents[1] / "workers" / "sources"
              / "board_steward.py").read_text(encoding="utf-8")
    assert "A promotion still under \\\nobservation (promoted, no `settled` row and no rollback yet)" in prompt, \
        "the prompt definition this reason defers to moved; clause 4 forbids editing it here"


def test_a_second_unsettled_promotion_keeps_the_observation_sentence(isolated):
    """#3684 clause 2, from the other side: the item's earlier promotion settled
    but a newer one on top of it has no `settled` row and no rollback. That IS a
    promotion under observation, so the old sentence stays and the settled one
    does not overwrite it."""
    _promoted_but_unswept(isolated, 9002, "SM_FIRST", "f" * 40)
    S.append_event({"event": "settled", "commit": "f" * 40}, path=S.LEDGER_PATH)
    assert "observ" not in B.desired_statuses(S.LEDGER_PATH)[9002][1]
    S.append_event({"event": "backlog_implement", "item_id": 9002, "phase": "finished",
                    "round_id": "SM_SECOND", "stop_reason": "stop",
                    "outcome": {"landed": True, "acceptance": "met"}}, path=S.LEDGER_PATH)
    S.append_event({"event": "promoted", "round_id": "SM_SECOND", "commit": "e" * 40},
                   path=S.LEDGER_PATH)
    status, why, *rest = B.desired_statuses(S.LEDGER_PATH)[9002]
    assert status == "in_progress" and "observation" in why, \
        f"a promotion the guardian has not ruled on keeps the phrase: {why!r}"


# ── #1210: a landed-`met` item closes; `draft` stops meaning "finished" ───

SHA40 = "cc652cc652cc" + "0" * 28

MET_OUTCOME = {"acceptance": "met", "landed": True, "deferred_to": [],
               "summary": "shipped", "spawned": [], "clause_outcomes": []}


def test_a_landed_met_item_closes_with_what_it_still_owes(isolated):
    """#1210 clause 1. The sweep closed a met landing only when nobody owed a
    check, so a met landing with a human clause fell to `draft` + `needs-human`
    — the pool single-item triage reads. Six landed items sat there on
    2026-09-17, #1199 among them. Now it closes, stamps `completed` like any
    other close, and records the check on its `owed` list (2026-09-27; it was
    the tag, which nothing came back for)."""
    p = write_item(isolated, 650)
    B.update_frontmatter(p, {"human_clauses": ["Alan confirms the dashboard shows it"]})
    _landed(650, "SM_650", "aa650aa650aa", outcome=MET_OUTCOME)
    out = B.close_settled_items(S.LEDGER_PATH)
    assert out == [{"item_id": 650, "closed": True, "acceptance": "met"}]
    fm = _fm(p)
    assert fm["status"] == "done", "closed, not parked in the triage pool"
    assert fm.get("completed"), "a close stamps completed, as every other close does"
    assert B.NEEDS_HUMAN_TAG not in (fm.get("tags") or [])
    assert [e["what"] for e in O.entries_of(fm)] == ["Alan confirms the dashboard shows it"], \
        "the owed check survives the closure"
    ev = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "item_landed"][-1]
    assert ev["closed"] is True and ev["human_clauses"], "the ledger names what is owed"


def test_the_reconciler_never_moves_a_landed_met_item_back_to_draft(isolated):
    """#1210 clause 2. The reconcile pass emitted ('draft', 'landed with every
    clause met; the code is live and a person still owes it: …') for a landed-met
    item — that is the row that wrote #1199 back to `draft` 43 seconds after its
    own `item_landed`. A `met` landing now appears in the pass's output only as
    `done`, and only for an item that reached `draft` by some other route."""
    p = write_item(isolated, 651)
    B.update_frontmatter(p, {"human_clauses": ["Alan confirms it"]})
    _landed(651, "SM_651", "bb651bb651bb", outcome=MET_OUTCOME)
    B.close_settled_items(S.LEDGER_PATH)
    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert 651 not in want, "an item the sweep closed is not a move the pass proposes"
    assert B.item_by_id(651).status == "done"


def test_a_landed_met_item_found_in_draft_is_closed_naming_its_commit(isolated):
    """#1210 clause 2, the carry for the items already sitting there. The six
    landed-met drafts on the live board were written by the old rule, so the
    pass cannot simply abstain — it closes them, and the ledger reason names the
    landing commit so a reader can tell who decided.

    The sha is 40 hex, because that is what the ledger stores: a short one fits
    the `[:200]` the `status_moved` row applies, and a real one only fits if the
    reason text is budgeted around it."""
    p = write_item(isolated, 652)
    # A long owed-check text is what makes this a budget test: the sweep stores
    # its own reason at [:300] and the pass stores the move at [:200], so an
    # unbudgeted reason pushes the sha past the cut.
    B.update_frontmatter(p, {"human_clauses": [
        "Alan confirms the lloyd backlog page renders in under two seconds with the new "
        "memoization, that the board steward still cannot set `done`, and that the six "
        "items this rule parked in draft closed with their owed checks named"]})
    _landed(652, "SM_652", SHA40, outcome=MET_OUTCOME)
    B.close_settled_items(S.LEDGER_PATH)
    B.update_frontmatter(p, {"status": "draft"})          # the legacy parked state
    B.reconcile_statuses(S.LEDGER_PATH, None)
    fm = _fm(p)
    assert fm["status"] == "done" and fm.get("completed")
    assert B.NEEDS_HUMAN_TAG not in (fm.get("tags") or [])
    assert "check" in _owed_kinds(652), "what it owed is still owed"
    moved = [e for e in S.read_events(path=S.LEDGER_PATH)
             if e.get("event") == "status_moved" and e.get("item_id") == 652]
    assert moved and moved[-1]["to"] == "done"
    assert SHA40 in moved[-1]["reason"], (
        f"the row must name the landing commit through the [:200] the pass applies: "
        f"{moved[-1]['reason']!r}")
    assert not [e for e in moved if e.get("to") == "draft"], "no move to draft at all"


def test_a_landed_not_met_or_deferred_item_keeps_its_own_destination(isolated):
    """#1210 clause 3. The change is confined to the `met` landing: `not_met` is
    still offered once more for exactly those clauses and `deferred` still parks
    in `draft` with no tag, naming the ids it waits on.

    The `not_met` item's one unattended attempt is spent, so `up_next` here
    means `desired_statuses` really did route on acceptance: its not_met branch
    consults `spent_review` only when the acceptance is empty, so a spent
    attempt must not push it to draft."""
    write_item(isolated, 653)
    write_item(isolated, 654)
    _spent_after_review(653)
    _landed(653, "SM_653", "dd653dd653dd", outcome={
        "acceptance": "not_met", "landed": True, "deferred_to": [], "summary": "",
        "spawned": [], "clause_outcomes": [
            {"clause": 1, "outcome": "not_met", "evidence": "", "deferred_to": []}]})
    _landed(654, "SM_654", "dd654dd654dd", outcome={
        "acceptance": "deferred", "landed": True, "deferred_to": [999], "summary": "",
        "spawned": [], "clause_outcomes": []})
    B.close_settled_items(S.LEDGER_PATH)
    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[653][0] == "up_next", "not_met is offered again, not closed"
    assert want[654][0] == "draft" and len(want[654]) == 2 and "#999" in want[654][1]
    B.reconcile_statuses(S.LEDGER_PATH, None)
    assert B.item_by_id(653).status == "up_next", "not_met is re-offered, never closed"
    assert B.item_by_id(654).status == "draft", "deferred stays parked in draft"
    assert B.NEEDS_HUMAN_TAG not in _fm(isolated / "654-a-thing.md")["tags"]


def test_the_unparsed_write_guard_costs_a_parseable_item_nothing(isolated):
    """#1020's other half: the guard refuses only what it could not parse.

    Every backlog writer that dumps a parsed dict back now shares
    `_unparsed_guard`, which refuses a file opening with a `---` fence whose front
    matter yielded no keys. A guard that also fired on healthy files would
    paralyse the board — its `False` is indistinguishable from a refused move —
    so the ordinary status move is pinned against the shipped guard: `set_status`
    returns True, the reason lands on the last activity line, and `updated` is
    stamped. `tests/test_frontmatter_parsing.py` pins the refusal side.
    """
    path = write_item(isolated, 790)
    before = _fm(path)
    assert "updated" not in before, "the fixture starts unstamped"
    assert B.set_status(790, "up_next", "test: confirmed") is True
    after = _fm(path)
    assert after["status"] == "up_next"
    assert len(after["activity_log"]) == 1
    assert "test: confirmed" in after["activity_log"][-1]
    assert after["updated"], "the move stamps `updated`"
    assert after["board"] == "lloyd" and after["priority"] == "medium"
    assert "Do the thing." in path.read_text(), "the body survives the rewrite"


# ===========================================================================
# A close takes `needs-human` off the item it closes (#1146 claim 2)
# ===========================================================================
#
# The tag rides the *move* into `draft` that a spent attempt makes, and until
# #1146 no path removed it on the way back out. So an item whose round landed
# clean and closed stayed `done` **and** needing a human, indefinitely: #392,
# #399 and #413 for days apiece until the human sweep commit `52ed4e99` cleared
# them by hand, then #498 (closed 2026-09-16T17:59Z by a `close=True` landing)
# and #1194 (closed 2026-09-17T15:38Z) inside the two days after the item was
# filed. Every needs-human count and every sweep then had to exclude closed items
# by hand before it could say anything about what a person actually owes.
#
# What the tag must survive is the other half, pinned below too: a landing that
# still owes a person's check keeps it, which is #1210's ruling — a met landing
# with human clauses *closes* rather than parking in `draft`, and the tag is the
# only thing on the item saying what is owed. So the rule is neither "a close
# strips the tag" nor "a close keeps it"; it is "a close strips the tag unless
# something is still owed", where what is owed is read from the caller's tags and
# from the item's own `human_clauses`, never guessed.

def _spent_item(isolated, item_id: int) -> Path:
    """An item parked by a spent attempt: tagged, and nothing owed but a close."""
    p = write_item(isolated, item_id, status="draft")
    assert B.update_frontmatter(p, {"tags": [B.NEEDS_HUMAN_TAG, "spawned-by-autocode"]})
    return p


def test_close_landed_takes_the_needs_human_tag_off_the_item_it_closes(isolated):
    """#1146 clause 3. A landing that settled with nobody owed anything.

    This is #498 and #1194: the item was tagged when its attempt spent itself,
    the landing then settled clean, `close_landed(close=True)` set `done` — and
    left the tag, because this writer only ever added tags. `done` + needs-human
    is the state that made every needs-human number on the board wrong.
    """
    p = _spent_item(isolated, 700)
    item = B.item_by_id(700)
    assert B.NEEDS_HUMAN_TAG in item.tags, "fixture starts tagged"

    out = B.close_landed(item, commit="aa700aa650aa", round_id="SM_700",
                         settled_at="2026-09-20T00:00:00+00:00", close=True,
                         why="every clause met; the code is live")
    assert out is not None and out.exists()
    fm = _fm(p)
    assert fm["status"] == "done"
    assert fm.get("completed"), "closing still stamps completed"
    assert B.NEEDS_HUMAN_TAG not in (fm.get("tags") or []), \
        "a clean close left the item needing a human that nothing needs"
    assert "spawned-by-autocode" in (fm.get("tags") or []), \
        "only the tag that is no longer owed goes; the provenance tags stay"


def test_a_close_that_still_owes_a_check_keeps_it_owed(isolated):
    """#1146 clause 3, the half that must not regress: the owed check survives
    — on the `owed` list, and a tag the caller passes is dropped (2026-09-27).

    `close_settled_items` closes a met landing that has human clauses and passes
    `tags=(NEEDS_HUMAN_TAG,)` to say so (#1210 — it used to park the item in
    `draft`, which is the pool single-item triage reads, and six landed items sat
    there on 2026-09-17). A strip keyed on the close alone would erase exactly the
    signal that ruling added, so a tag the caller brings with it is kept.
    """
    p = _spent_item(isolated, 701)
    B.update_frontmatter(p, {"human_clauses": ["Alan confirms the dashboard shows it"]})
    item = B.item_by_id(701)

    out = B.close_landed(item, commit="aa701aa650aa", round_id="SM_701",
                         settled_at="2026-09-20T00:00:00+00:00", close=True,
                         why="every clause met; a person still owes the check",
                         tags=(B.NEEDS_HUMAN_TAG,))
    assert out is not None
    fm = _fm(p)
    assert fm["status"] == "done"
    assert B.NEEDS_HUMAN_TAG not in (fm.get("tags") or []), "no tag, even when a caller passes it"
    assert [e["what"] for e in O.entries_of(fm)] == ["Alan confirms the dashboard shows it"]
    assert fm["human_clauses"] == ["Alan confirms the dashboard shows it"]


def test_a_close_on_an_item_carrying_human_clauses_owes_them_unasked(isolated):
    """The other owed-check source: what the item records, not what the caller passes.

    A caller may close without saying "a human owes this", and the tag must still
    stay if the item itself carries `human_clauses` — otherwise the survival of
    that signal depends on every caller remembering to pass a tag, which is the
    same fragility that let the tag outlive its purpose to begin with.
    """
    p = _spent_item(isolated, 702)
    B.update_frontmatter(p, {"human_clauses": ["run the probe against live traffic"]})
    item = B.item_by_id(702)

    assert B.close_landed(item, commit="aa702aa650aa", round_id="SM_702",
                          settled_at="2026-09-20T00:00:00+00:00", close=True,
                          why="landed; the owed check is on the item") is not None
    fm = _fm(p)
    assert fm["status"] == "done"
    assert [e["what"] for e in O.entries_of(fm)] == ["run the probe against live traffic"], \
        "the item's own owed check survived a caller that passed nothing"


def test_close_settled_items_closes_a_spent_attempt_without_the_stale_tag(isolated):
    """The production path, not just the writer.

    A spent attempt parks the item `draft` + needs-human; the landing later
    settles `met` with no human clauses; the closer is `close_settled_items`,
    which decides the close and the tags and calls `close_landed`. Both of #1146's
    live instances arrived this way, so this is the sequence the board actually
    runs — and the assertion is the acceptance probe's own second condition: an
    item whose status is `done` carries `needs-human` only while it owes a check.
    """
    p = _spent_item(isolated, 703)
    assert B.update_frontmatter(p, {"status": "in_progress"}) is True
    _landed(703, "SM_703", "aa703aa650aa", outcome=MET_OUTCOME)

    out = B.close_settled_items(S.LEDGER_PATH, boards=("lloyd",))
    assert {"item_id": 703, "closed": True, "acceptance": "met"} in out
    fm = _fm(p)
    assert fm["status"] == "done"
    assert B.NEEDS_HUMAN_TAG not in (fm.get("tags") or []), \
        "the sweep left a closed item in the pile a person has to walk"


def test_record_verdict_takes_the_needs_human_tag_off_the_item_it_closes(isolated):
    """#1146 clause 4. The triage close, which is where #399 arrived.

    `already_done` is the verdict that says the work already shipped, and #399
    carried `needs-human` from its spent attempt straight through that close into
    `done`. A retiring verdict is the judgement that there is no work here, which
    is the opposite of an owed check, so this branch drops the tag outright:
    `human_clauses` is written only by a `confirmed` verdict, and a `confirmed`
    verdict does not close here.
    """
    p = write_item(isolated, 704, status="up_next")
    assert B.update_frontmatter(p, {"tags": [B.NEEDS_HUMAN_TAG, "spawned-by-triage"]})
    item = B.item_by_id(704)

    out = B.record_verdict(item, "already_done",
                           "the same check already landed in #690", close=True)
    assert out is not None
    fm = _fm(p)
    assert fm["status"] == "done" and fm.get("completed")
    assert fm["autotriage_retired"] == "already_done"
    assert B.NEEDS_HUMAN_TAG not in (fm.get("tags") or []), \
        "a verdict that retires the item left it needing a human"
    assert "spawned-by-triage" in (fm.get("tags") or []), "provenance stays"


def test_a_confirmed_verdict_leaves_the_needs_human_tag_on(isolated):
    """The control: a verdict that does not close must not touch the tag.

    Otherwise the strip above could be satisfied by "clear the tag whenever this
    function runs", which would erase the spent-attempt signal on the very items
    that still need it: a `confirmed` verdict moves the item into the implement
    pool, and an owed check recorded earlier has to outlive that move.
    """
    p = write_item(isolated, 705, status="draft")
    assert B.update_frontmatter(p, {"tags": [B.NEEDS_HUMAN_TAG]})
    item = B.item_by_id(705)

    assert B.record_verdict(item, "confirmed", "the premise still holds",
                            acceptance_clauses=["the probe reports zero"]) is not None
    fm = _fm(p)
    assert fm["status"] != "done", "a confirmed verdict does not close the item"
    assert B.NEEDS_HUMAN_TAG in (fm.get("tags") or [])


# ── #1221 clause 5: no board reader keeps a private unanchored fence split ────────

_REPO_ROOT = Path(__file__).resolve().parent.parent

#: The three programs that read a board item's markdown. A fourth reader of
#: markdown-shaped front matter exists (`app/routers/memory.py`, the Memory tab) and
#: is recorded as a finding on #1221 rather than folded into this list silently: it
#: reads vault notes generally, not the board, and its half of the fix is a separate
#: change with its own blast radius — it was the clause that refused the round which
#: first wrote the shared rule.
_BOARD_READERS = (
    "app/routers/backlog.py",      # the Mission Control board route
    "agent_mcp/backlog.py",        # the backlog_* MCP tools
    "scripts/automod/backlog.py",  # the triage/implement loop
)


def test_no_board_reader_keeps_a_private_unanchored_fence_split():
    """The rule lives once, so a re-inlined copy cannot re-open the lock.

    #1146's defect was three readers each finding the end of a front-matter block
    with their own substring split — `str.split` on the bare fence, with or without
    a trailing newline. #1221's fifth clause is that none of the three keeps such a
    call, because the shared anchored rule in `app.frontmatter` is what healed all
    twenty-one locked items, and a module that quietly grows its own copy back
    re-locks them with nothing else in the diff changing.

    Two checks, because a grep can go quiet in more than one honest way. The literal
    call shape is searched for, but a re-inlined split written with the limit
    dropped, or the fence in single quotes, would slip past it — so the AST is
    walked too: no `.split(...)` call in these three modules may take a string
    literal whose stripped value is the fence. And a check that passes because a
    module stopped reading board markdown at all would be worthless, so each of the
    three must still call the shared helper by name.
    """
    import ast

    for rel in _BOARD_READERS:
        src = (_REPO_ROOT / rel).read_text(encoding="utf-8")
        assert 'split("---"' not in src and "split('---'" not in src, (
            f"{rel} went back to ending the block on the bare fence substring")

        for node in ast.walk(ast.parse(src)):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "split"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and node.args[0].value.strip() == "---"):
                raise AssertionError(
                    f"{rel}:{node.lineno} splits on a bare fence literal again")

        assert "split_frontmatter" in src, (
            f"{rel} no longer calls the shared anchored rule; the two checks above "
            "would also pass on a module that had stopped reading board markdown, "
            "which is not the guarantee this test is for")


# ===========================================================================
# A landing a reset took off main is not a landing (2026-09-21)
#
# A regression check blamed a802b979 (#763) while 1e219da9 (#1038) sat on top of
# it under observation. The guardian reset from 1e219da9 to their common parent
# c1ca704e and wrote `rollback_succeeded {commit: 1e219da9}`, so every reader
# that took that one commit as "what was reverted" still saw a802b979 as a
# settled landing. #763 closed as landed a minute after its change was gone;
# an hour later #939 (dbec85aa) closed six minutes before the same thing
# happened to it. `state.reverted_commits` is the one definition now, and
# `reopen_reverted_landings` gives back what was already closed.
# ===========================================================================

C1, A8, E1 = "c1ca704e" + "0" * 32, "a802b979" + "0" * 32, "1e219da9" + "0" * 32
DB, ED = "dbec85aa" + "0" * 32, "edc8ec60" + "0" * 32
MET = {"acceptance": "met", "landed": True, "deferred_to": [], "summary": "done", "spawned": []}


def _promote(item_id, rid, commit, parent, *, settle=True):
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "finished",
                    "round_id": rid, "stop_reason": "stop", "num_turns": 40, "outcome": MET},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "promoted", "round_id": rid, "commit": commit, "parent": parent},
                   path=S.LEDGER_PATH)
    if settle:
        S.append_event({"event": "settled", "commit": commit}, path=S.LEDGER_PATH)


def _regression_rollback(blamed, head, target):
    """What the check and the guardian wrote, field for field."""
    S.append_event({"event": "rollback_requested", "trigger": "regression",
                    "target": target, "commit": blamed}, path=S.LEDGER_PATH)
    S.append_event({"event": "rollback_succeeded", "trigger": "regression", "commit": head,
                    "restored": target, "target": target, "route": "reset",
                    "head_before": head}, path=S.LEDGER_PATH)


def test_reverted_commits_counts_what_a_reset_removed_without_naming_it():
    rows = [{"event": "promoted", "commit": C1, "parent": "e7bb4280"},
            {"event": "promoted", "commit": A8, "parent": C1},
            {"event": "promoted", "commit": E1, "parent": A8},
            {"event": "rollback_requested", "commit": A8, "target": C1},
            {"event": "rollback_succeeded", "commit": E1, "restored": C1,
             "route": "reset", "head_before": E1}]
    assert S.reverted_commits(rows) == {A8, E1}


def test_a_revert_route_takes_only_its_commit():
    rows = [{"event": "promoted", "commit": A8, "parent": C1},
            {"event": "promoted", "commit": E1, "parent": A8},
            {"event": "rollback_requested", "commit": A8, "target": C1},
            {"event": "rollback_succeeded", "commit": A8, "restored": "f00d", "route": "revert",
             "head_before": E1}]
    assert S.reverted_commits(rows) == {A8}


def test_a_rollback_that_names_no_restore_point_does_not_walk_to_the_root():
    """The promoter's inline rollback carries `restored`; an older row may not,
    and walking the parent chain without a stop would revert every ancestor."""
    rows = [{"event": "promoted", "commit": C1, "parent": "e7bb4280"},
            {"event": "promoted", "commit": A8, "parent": C1},
            {"event": "rollback_succeeded", "commit": A8}]
    assert S.reverted_commits(rows) == {A8}


def test_a_landing_reset_away_under_a_later_promotion_does_not_close(isolated):
    """The first incident's order: the rollback is on the ledger before the
    closer runs. Neither item closes, and #763 is re-offered naming its commit."""
    write_item(isolated, 763, status="up_next")
    write_item(isolated, 1038, status="up_next")
    _promote(763, "SM_763", A8, C1)
    _promote(1038, "SM_1038", E1, A8, settle=False)
    _regression_rollback(A8, E1, C1)
    assert B.close_settled_items(S.LEDGER_PATH) == []
    verdict, detail = B.implement_outcomes(S.LEDGER_PATH)[763]
    assert verdict == "rolled_back" and A8[:12] in detail
    assert B.implement_outcomes(S.LEDGER_PATH)[1038][0] == "rolled_back"
    assert B.reopen_reverted_landings(S.LEDGER_PATH) == []


def test_an_item_closed_before_its_landing_was_reverted_is_reopened(isolated):
    """The second incident's order: #939 closed on settle, then the check
    reverted it. It goes back to `up_next` with the commit to cherry-pick."""
    p = write_item(isolated, 939, status="up_next")
    _promote(939, "SM_939", DB, C1)
    assert B.close_settled_items(S.LEDGER_PATH)[0]["closed"] is True
    assert _fm(p)["status"] == "done"
    _promote(1038, "SM_1038b", ED, DB, settle=False)
    _regression_rollback(DB, ED, C1)

    out = B.reopen_reverted_landings(S.LEDGER_PATH)
    assert out == [{"item_id": 939, "commit": DB, "to": "up_next", "verdict": "rolled_back"}]
    fm = _fm(p)
    assert fm["status"] == "up_next"
    assert fm[B.REVERTED_MARKER] == DB and B.LANDED_MARKER not in fm
    assert "was reverted by the guardian" in fm["activity_log"][-1]
    assert "cherry-pick" in fm["activity_log"][-1]
    ev = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "item_reopened"]
    assert ev and ev[-1]["item_id"] == 939 and ev[-1]["by"] == "rollback"
    assert B.reopen_reverted_landings(S.LEDGER_PATH) == [], "once"
    assert 939 in {i.id for i in B.open_items(None)}


def test_an_item_a_human_closed_is_never_reopened(isolated):
    """No `item_landed` close of that commit on the ledger, no reopen: the loop
    will not reopen an item a person closed."""
    p = write_item(isolated, 940, status="up_next")
    _promote(940, "SM_940", DB, C1)
    B.set_status(940, "draft", "test")
    fm, body = B._split_frontmatter(p.read_text())
    fm["status"], fm[B.LANDED_MARKER] = "done", DB
    p.write_text(f"---\n{yaml.dump(fm)}---\n{body}")
    _regression_rollback(DB, DB, C1)
    assert B.reopen_reverted_landings(S.LEDGER_PATH) == []
    assert _fm(p)["status"] == "done"


def test_board_pass_reopens_a_reverted_landing(isolated, monkeypatch):
    from scripts.automod import round as RD
    p = write_item(isolated, 941, status="up_next")
    _promote(941, "SM_941", DB, C1)
    B.close_settled_items(S.LEDGER_PATH)
    _regression_rollback(DB, DB, C1)
    out = RD.board_pass()
    assert out["reopened_reverted"] == [941]
    assert _fm(p)["status"] == "up_next"


def test_a_rollback_row_without_a_route_counts_only_its_commit():
    """The 2026-09-06 row: `restored` but no `route` and no `head_before`. The
    first cut walked it through the promotion's human parent, which a hand
    restore had put back on `main`, and called that commit reverted."""
    rows = [{"event": "promoted", "commit": "a6c0ebae", "parent": "7b86ffd4"},
            {"event": "rollback_succeeded", "commit": "a6c0ebae", "restored": "fc253ffe",
             "trigger": "crash"}]
    assert S.reverted_commits(rows) == {"a6c0ebae"}


def test_a_reset_walk_never_counts_a_commit_the_loop_did_not_promote():
    rows = [{"event": "promoted", "commit": A8, "parent": "hand0001"},
            {"event": "promoted", "commit": E1, "parent": A8},
            {"event": "rollback_succeeded", "commit": E1, "restored": C1, "route": "reset",
             "head_before": E1}]
    assert S.reverted_commits(rows) == {A8, E1}


def test_a_reverted_landing_back_on_main_is_not_reopened(isolated, monkeypatch):
    """The ledger says reverted; git says it is on `main` again (a hand
    restore). The item stays closed."""
    p = write_item(isolated, 942, status="up_next")
    _promote(942, "SM_942", DB, C1)
    B.close_settled_items(S.LEDGER_PATH)
    _regression_rollback(DB, DB, C1)
    monkeypatch.setattr(B, "_on_live_main", lambda c: True)
    assert B.reopen_reverted_landings(S.LEDGER_PATH) == []
    assert _fm(p)["status"] == "done"


# ===========================================================================
# Rehearsing the close sweep (#1675): `backlog_dir` and `dry_run`
# ===========================================================================

#: The keys an `item_landed` ledger row carries. Measured over the 241 such rows in
#: `~/.local/state/lloyd-automod/promotions.jsonl` since `7e054cdd` shipped, and
#: beside the writer itself: a dry row is that row unsaved, so it is graded against
#: the same fields rather than a thinner shape invented for the rehearsal.
LANDED_ROW_FIELDS = {"item_id", "closed", "acceptance", "reason", "round_id",
                     "commit", "vault", "acceptance_source", "human_clauses"}

#: A round that judged the acceptance unmet. `summary` and `clause_outcomes` are
#: not decoration: `outcome_carries_no_claim` treats an outcome that asserts
#: nothing as no outcome at all, and a bare `acceptance: not_met` with an empty
#: summary reaches the sweep as *"the round recorded no structured outcome"* — a
#: row with the wrong reason that still happens to be `closed=False`.
NOT_MET = {"acceptance": "not_met", "landed": True, "deferred_to": [],
           "summary": "clause 1 still red at HEAD", "spawned": [],
           "clause_outcomes": [{"clause": 1, "outcome": "not_met",
                                "evidence": "grep still returns 4 hits"}]}

#: The `met` landing that also owes a check: the only shape that reaches the third
#: write a rehearsal has to hold back. The debt is the *item's* — `human_clauses` in
#: its front matter is where triage and the round record what only a person or a
#: later job can settle, and a `met` close mints one owed entry per clause
#: (`backlog.py:4942-4943`). Plain `MET` closes an item and mints nothing, so with it
#: the owed half of the byte-for-byte node below compares an empty list with an empty
#: list and passes whatever the sweep does.
MET_WITH_A_CHECK = {"acceptance": "met", "landed": True, "deferred_to": [],
                    "summary": "shipped; the live-ledger count is still owed",
                    "spawned": []}

#: What #601 owes in the items below: a post-landing check, in the front-matter key
#: the sweep reads (`human_clauses_of`, called at `backlog.py:4814`).
OWED_CHECK = "run the dry run against the live ledger once and compare the count"


def _sha(n: int) -> str:
    """A 12-hex commit per item id, so a landing reads as a real promotion."""
    return format(n, "x") * 4


def _board(d: Path, *specs) -> dict[int, Path]:
    """Write items into `d`, which need not be the module's `BACKLOG_DIR`.

    Each spec is `write_item`'s kwargs plus `id`, and three front-matter keys the
    sweep reads: `members` and `group` for the umbrella relation, and
    `human_clauses`, which is what turns on the owed entries a `met` landing mints —
    the third write a rehearsal has to hold back.
    """
    out: dict[int, Path] = {}
    for spec in specs:
        spec = dict(spec)
        item_id = spec.pop("id")
        extra = {k: spec.pop(k) for k in ("members", "group", "human_clauses")
                 if k in spec}
        path = write_item(d, item_id, **spec)
        if extra.get("members"):
            B.update_frontmatter(path, {"members": list(extra["members"])},
                                 add_tags=("umbrella",))
        if extra.get("group"):
            B.update_frontmatter(path, {"group": extra["group"]}, add_tags=("grouped",))
        if extra.get("human_clauses"):
            B.update_frontmatter(path, {"human_clauses": list(extra["human_clauses"])})
        out[item_id] = path
    return out


def test_backlog_dir_decides_which_board_the_sweep_reads(isolated, tmp_path):
    """#1675 clause 1: the candidate set comes from the board the caller names.

    Before the parameter existed, the read fell through to the module constant
    `BACKLOG_DIR`, and the only way to point the sweep at a copy was to monkeypatch
    that constant — available to a test fixture and to nobody standing at a terminal
    who wants to see what a changed sweep would do before it runs.

    Three settled `met` landings, one item of each shape:

      601 on both boards — which copy moves shows which board was read;
      602 only in the copy, and acted on, because a copy may carry work the live
          board does not, which is the point of the parameter;
      603 only on the live board, and untouched, though its landing is identical.

    A board *inside* `D` rather than a copy of one, because the clause is about
    resolution: an item whose id exists only in `D` is the only thing that can tell
    `backlog_dir` from `BACKLOG_DIR`, and an empty scratch board answers identically
    to a sweep pointed at a directory that does not exist.

    The live board's bytes are the proof: had the read not moved, 601 and 603 would
    both carry a landed marker.

    #50 and #2 pin the second read. An umbrella's member lookup is its own
    `open_items` call (`backlog.py:4951`), so a `backlog_dir` threaded into only the
    candidate read would resolve members from the live tree — invisible here unless
    the two boards differ about #2, which they do: the live #2 already carries a
    landed marker and the sweep skips a marked member, so only a member read that
    actually moved can produce the fold row asserted below.
    """
    copy = tmp_path / "copy"
    copy.mkdir()
    live = _board(isolated, {"id": 601}, {"id": 603},
                  {"id": 2, "name": "Member 2"})
    B.update_frontmatter(live[2], {B.LANDED_MARKER: "ffff11112222"})
    in_copy = _board(copy, {"id": 601}, {"id": 602},
                     {"id": 50, "status": "up_next", "members": [2]},
                     {"id": 2, "name": "Member 2", "group": 50})
    for item_id in (601, 602, 603, 50):
        _landed(item_id, f"SM_{item_id}", _sha(item_id), outcome=MET)
    live_before = {p: p.read_bytes() for p in live.values()}

    out = B.close_settled_items(S.LEDGER_PATH, backlog_dir=copy)

    assert sorted(r["item_id"] for r in out) == [2, 50, 601, 602], out
    fold = [r for r in out if r["item_id"] == 2][0]
    assert fold["via"] == 50 and fold["closed"] is True, fold
    assert _fm(in_copy[601])["status"] == "done" and _fm(in_copy[602])["status"] == "done"
    assert _fm(in_copy[2])["status"] == "done", "the folded member is not the copy's"
    assert {p: p.read_bytes() for p in live.values()} == live_before, (
        "the sweep wrote the board named by the module constant as well as the one "
        "named by the caller, so the read never moved")


def test_a_dry_run_reports_each_landing_with_the_ledger_row_it_would_write(isolated):
    """#1675 clause 2: the report is the ledger row, decided and not yet written.

    One of every acceptance the sweep can be handed, all settled, in one call:

      `met`             -> `closed=True`, the only acceptance that closes anything;
      `not_met`         -> `closed=False`, noted and left for a human;
      no outcome at all -> `closed=False` with `acceptance: None`, which is how a
                           round predating the finalizer already reads on the ledger.

    Every row carries the fields an `item_landed` row carries, so a rehearsal is read
    with the same eyes as the record it stands in for. `reason` is asserted to its
    exact string per acceptance because it is the sentence a person decides on: a
    rehearsal that said only True/False would not tell them why an item stays open.
    """
    _board(isolated, {"id": 601}, {"id": 602}, {"id": 603})
    _landed(601, "SM_601", _sha(601), outcome=MET)
    _landed(602, "SM_602", _sha(602), outcome=NOT_MET)
    _landed(603, "SM_603", _sha(603), outcome=None)

    rows = B.close_settled_items(S.LEDGER_PATH, dry_run=True)

    decided = {r["item_id"]: r for r in rows}
    assert sorted(decided) == [601, 602, 603]
    for row in rows:
        assert LANDED_ROW_FIELDS <= set(row), (row["item_id"], sorted(row))
        assert row["written"] is False, row
    assert decided[601]["closed"] is True and decided[601]["acceptance"] == "met"
    assert decided[602]["closed"] is False and decided[602]["acceptance"] == "not_met"
    # `None`, not a string: a round that predates the finalizer records no verdict,
    # and the row must say so the way the ledger row says it — inventing "none" for
    # the rehearsal would make the two records unreadable side by side.
    assert decided[603]["closed"] is False and decided[603]["acceptance"] is None
    # Each `reason` to its exact string, taken from the writer's branches
    # (`backlog.py:4855-4881`) rather than paraphrased: this sentence is what a
    # person decides on, and a rehearsal whose reason reads plausibly but does not
    # match the record it stands in for is the failure mode to catch here.
    assert decided[601]["reason"] == ("the round reported the acceptance check met"
                                     " — done")
    assert decided[601]["round_id"] == "SM_601" and decided[601]["commit"] == _sha(601)
    # NOT_MET names clause 1 in its own clause list, and `unmet_clauses` puts that
    # in the reason — the rehearsal has to carry the pointer, not just the verdict.
    assert decided[602]["reason"] == (
        "the round landed but reported the acceptance check not met (clause(s) [1]); "
        "offered again for those")
    assert decided[603]["reason"] == (
        "the round recorded no structured outcome, and the review rung did not grade "
        "every clause met; owed-check decides")


def test_a_dry_run_writes_no_marker_no_status_no_section_no_owed_row(isolated):
    """#1675 clause 3: "reports without writing" owes three effects, not one.

    `close_landed` is not a single write. It stamps `automod_landed` and `updated`
    and rewrites the whole file from its raw front matter, it appends a
    `## Automod landed — <date>` body section, and on a close it flips `status` to
    `done` and sets `completed`; the sweep then mints owed entries for a `met` landing
    carrying post-landing clauses, and appends the `item_landed` row. A dry path that
    held back only the status flip would still stamp the marker — and the marker is
    precisely what makes the next real sweep skip that landing as already-noted, so
    such a rehearsal would quietly cancel the landings it was there to rehearse.

    So the assertion is on bytes, per item file, plus the ledger beside them — and it
    is made non-vacuous by the live call that follows: the same sweep, un-rehearsed,
    changing every one of those bytes and minting the owed entry. Silence before that
    control is nothing; silence beside it is evidence.

    #601 is the landing that reaches all three writes: `MET_WITH_A_CHECK` on an item
    carrying `human_clauses`, which is how a `met` close comes to mint an owed entry
    at all. With a plain `MET` it would still stamp, still flip the status and still
    append the landed section, and the owed assertion below would be comparing an
    empty list with an empty list.
    """
    items = _board(isolated, {"id": 601, "human_clauses": [OWED_CHECK]},
                   {"id": 50, "status": "up_next", "members": [2]},
                   {"id": 2, "name": "Member 2", "group": 50})
    _landed(601, "SM_601", _sha(601), outcome=MET)
    _landed(50, "SM_50", _sha(50), outcome=MET)
    before = {p: p.read_bytes() for p in items.values()}
    ledger_before = len(S.read_events(path=S.LEDGER_PATH))

    dry = B.close_settled_items(S.LEDGER_PATH, dry_run=True)
    assert {r["item_id"] for r in dry} == {50, 2, 601}, "nothing was there to rehearse"

    assert {p: p.read_bytes() for p in items.values()} == before
    for path in items.values():
        text = path.read_text(encoding="utf-8")
        fm = B._split_frontmatter(text)[0]
        assert "## Automod landed" not in text, path.name
        assert "automod_landed" not in fm and "completed" not in fm, path.name
        assert fm["status"] != "done", path.name
        assert O.entries_of(fm) == [], path.name
    assert len(S.read_events(path=S.LEDGER_PATH)) == ledger_before, "a dry row was saved"

    assert B.close_settled_items(S.LEDGER_PATH) != [], "the control found nothing to do"
    assert {p: p.read_bytes() for p in items.values()} != before
    landed = _fm(items[601])
    assert landed["status"] == "done" and landed["automod_landed"] == _sha(601)
    assert "## Automod landed" in items[601].read_text(encoding="utf-8")
    owed_after = O.entries_of(landed)
    assert [e["kind"] for e in owed_after] == ["check"], owed_after
    assert [e["what"] for e in owed_after] == [OWED_CHECK], owed_after
    assert O.entries_of(_fm(items[50])) == [], (
        "the umbrella closes met with nothing owed, so it must mint nothing")
    assert _fm(items[2])["status"] == "done"
    assert len(S.read_events(path=S.LEDGER_PATH)) > ledger_before


def test_the_rehearsal_predicts_the_closures_the_real_sweep_writes(isolated):
    """#1675 clause 4: the dry report has to agree with the sweep it predicts.

    One ledger, one board, two calls — the rehearsal first, so the real sweep still
    has its landings to act on, then the same call un-rehearsed. Compared on `closed`,
    item for item, because that one field decides whether an item stops being
    re-triaged for ever.

    The set covers both sides of the decision and both row shapes: a `met` landing, a
    `not_met` one, and an umbrella with the member it folds. And the real sweep's
    True/False is checked against the status on disk, so what is compared is a
    prediction and a fact, not two return values nodding at each other.
    """
    items = _board(isolated, {"id": 601}, {"id": 602},
                   {"id": 50, "status": "up_next", "members": [2]},
                   {"id": 2, "name": "Member 2", "group": 50})
    _landed(601, "SM_601", _sha(601), outcome=MET)
    _landed(602, "SM_602", _sha(602), outcome=NOT_MET)
    _landed(50, "SM_50", _sha(50), outcome=MET)

    rehearsal = {r["item_id"]: r["closed"]
                 for r in B.close_settled_items(S.LEDGER_PATH, dry_run=True)}
    real = {r["item_id"]: r["closed"] for r in B.close_settled_items(S.LEDGER_PATH)}

    assert rehearsal == real, {"dry": rehearsal, "real": real}
    assert real == {601: True, 602: False, 50: True, 2: True}
    for item_id, will_close in real.items():
        assert (_fm(items[item_id])["status"] == "done") is will_close, item_id


# ===========================================================================
# A landing that leaves an item open still writes what that item owes (#1910)
#
# #1896 (vault land 90f33684, 2026-09-30T12:03:11Z): triage wrote four
# post-landing checks into the item's front-matter `human_clauses`, the sweep
# read them — they are exactly the `human_clauses` array on the `item_landed`
# row it stamped — and wrote nothing to the board, because both owed writers
# were gated on the landing *closing*: `close_landed`'s
# `if close and fm.get("human_clauses")` and the sweep's
# `if acc == "met" and (human or paths_owed)`. The item told the ledger what it
# owed and told the board nothing, so the owed-check job saw only the single
# `decide` entry the status move minted, and #1725 and #1896 had to be closed by
# hand sweeps that re-read the front matter themselves.
# ===========================================================================

def test_a_landing_that_leaves_the_item_open_still_owes_its_recorded_checks(isolated):
    """#1910 clause 4: the four checks #1896 recorded and never received."""
    items = _board(isolated, {"id": 1896, "status": "up_next", "human_clauses": [OWED_CHECK]})
    _landed(1896, "SM_1896", _sha(1896), outcome=NOT_MET)

    assert B.close_settled_items(S.LEDGER_PATH) == [
        {"item_id": 1896, "closed": False, "acceptance": "not_met"}]
    fm = _fm(items[1896])
    assert fm["status"] != "done", "a `not_met` still closes nothing"
    assert [(e["kind"], e["what"]) for e in O.entries_of(fm)] == [("check", OWED_CHECK)], \
        "a left-open landing still puts the item's own checks on its owed list"

    # The status move's decision entry rides beside them, not instead of them —
    # and that entry alone is the whole owed list #1896 actually had.
    O.add_owed(items[1896], ["a human rules which clause to re-offer"], kind="decide")
    assert [e["kind"] for e in O.entries_of(_fm(items[1896]))] == ["check", "decide"]

    # The `met` landing that later closes the same item owes them once, not twice:
    # three writers can reach this one list (this sweep, `close_landed`'s unasked
    # write at close, and the sweep's own `met` branch), and the dedupe is what
    # stops the owed-check job being asked the same check twice.
    _landed(1896, "SM_1896b", "ffeeffeeffee", outcome=MET)
    assert B.close_settled_items(S.LEDGER_PATH) == [
        {"item_id": 1896, "closed": True, "acceptance": "met"}]
    closed = _fm(items[1896])
    assert closed["status"] == "done"
    assert [e["what"] for e in O.entries_of(closed) if e["kind"] == "check"] == [OWED_CHECK], \
        "owed exactly once across the left-open write and the close"


# ── #2691: a vault land refused because HEAD already held its paths ─────────

def test_a_held_by_head_close_records_the_taking_sha_as_its_landing(isolated):
    """#2691 clause 2: the item closed by the refusal route carries the sha that
    took its paths — the same full sha in the `automod_landed` marker, on the
    `item_landed` row that closed it, in its activity note and in its body.

    #2684 on 2026-10-14 is the measured instance: its bytes reached `main` in
    `b0248328` at 07:12:26Z through the pipeline's pre-flight sweep, its vault
    review graded all five clauses `met` at 07:14:03Z, its own `automod_vault_land`
    refused at 07:22:27Z naming that sha in `held_by`, and at 07:27:42Z the item
    moved to `draft` with "its one unattended attempt is spent" because no reader
    existed. Two more triage passes were spent on content durable since 07:12:26Z.
    """
    taking = _sha(2684)
    path = "skills/retrieval-eval/SKILL.md"
    p = write_item(isolated, 2684, status="in_progress")
    S.append_event({"event": "backlog_triage", "item_id": 2684, "verdict": "confirmed",
                    "surface": "vault", "check": "ls", "evidence": "e", "acceptance": "a; b",
                    "acceptance_clauses": ["the stage-list line is updated", "the digest names its source"]}, path=S.LEDGER_PATH)
    S.append_event({"event": "vault_review", "item_id": 2684, "kind": "pass",
                    "blocking": False, "verdict_shortfall": "", "paths": [path],
                    "clauses": [{"clause": 1, "verdict": "met"},
                                {"clause": 2, "verdict": "met"}]}, path=S.LEDGER_PATH)
    S.append_event({"event": "vault_land", "ok": False, "item_id": 2684, "commit": None,
                    "review": "skipped", "review_reason": "the grader does not run on a refusal",
                    "paths": [path], "held_by": {path: taking}}, path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": 2684, "phase": "finished",
                    "round_id": None, "surface": "vault", "vault_commits": [],
                    "stop_reason": "stop", "num_turns": 48, "outcome": None},
                   path=S.LEDGER_PATH)
    assert B.held_by_head_landing(S.read_events(path=S.LEDGER_PATH), 2684)["commit"] == taking
    got = {g["item_id"]: g for g in B.close_settled_items(S.LEDGER_PATH)}
    assert got[2684]["closed"] is True, got[2684]
    fm = _fm(p)
    assert fm["status"] == "done" and fm["automod_landed"] == taking
    ev = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "item_landed"][-1]
    assert ev["commit"] == taking, "the closing row names the same sha the marker does"
    assert ev["kind"] == "held_by_head" and ev["vault"] is True and ev["acceptance"] == "met", ev
    assert taking in fm["activity_log"][-1], "the note says whose commit the content is in"
    assert taking in p.read_text(), "the body section the close writes names it too"
    assert [m for m in S.read_events(path=S.LEDGER_PATH)
            if m.get("event") == "status_moved" and m.get("to") == "draft"] == []


# ── The landing finalizer is the SECOND closer (#3017) ──────────────────────
#
# `owed.close_item` is not the only route by which the loop closes an item. This
# sweep closes on the round's own report of the acceptance check, and it is the
# route the most recent carrier of the PS-3 apply actually went out by:
# `grep "closed by owed-check" backlog/2998-*.md` finds no match, while #2998's
# body carries THIS branch's verbatim `**Closed.**` sentence — "the round reported
# every acceptance clause met, so the item closes; still owed, for the owed-check
# job". A guard living on only one of two write surfaces is no guard, so the same
# predicate `owed.hand_run_pending` is read here: one measurement, one answer.


def _hand_run_on(path, receipt):
    """Stamp a pending hand-run and the apply debt on an item, the way its round
    would leave them: the block plus a `human_clauses` debt and a `human_paths`
    half the loop may never write."""
    B.update_frontmatter(path, {
        "hand_run": {"set": ["OCR-Assisted ASR -> ASR"],
                     "cmd": "cd ~/lloyd && .venvs/lloyd/bin/python "
                            "scripts/memory/link_stranded_entities.py --min-facts 10 "
                            "--sample 0 --out "
                            "~/lloyd-data/_pipeline/stranded-proposals-<UTCts>.jsonl --apply",
                     "receipt": receipt, "since": "2026-10-19T09:02:39Z"},
        "human_clauses": ["an attended write-permitted session runs the fresh dry run "
                          "then --apply"]})


#: This round's own report: every clause met, plus the one path the loop may never
#: write. Named apart from the file's `MET_OUTCOME` at :4165 — a second module-level
#: binding of that name would silently re-shape the older tests that pass it.
HAND_RUN_MET_OUTCOME = {"acceptance": "met", "landed": True, "deferred_to": [], "spawned": [],
               "summary": "shipped the receipt gate",
               "clause_outcomes": [{"clause": 1, "outcome": "met", "evidence": "green",
                                    "deferred_to": []}],
               "human_paths": ["~/lloyd-data/_pipeline/vault-derived/kg.sqlite"]}


def test_a_round_reporting_every_clause_met_still_cannot_close_a_pending_hand_run(isolated):
    """#3017 clause 4: an item whose `hand_run.receipt` exits non-zero stays open
    when a round reports its acceptance met, and what it owed in paths is recorded
    on its `owed` list rather than lost with the close."""
    held = write_item(isolated, 3017, status="up_next")
    _hand_run_on(held, "exit 1")
    done = write_item(isolated, 3018, status="up_next")
    _hand_run_on(done, "exit 0")
    _landed(3017, "SM_3017", "f00d3017f00d", outcome=dict(HAND_RUN_MET_OUTCOME))
    _landed(3018, "SM_3018", "f00d3018f00d", outcome=dict(HAND_RUN_MET_OUTCOME))
    assert B.close_settled_items(S.LEDGER_PATH) == [
        {"item_id": 3017, "closed": False, "acceptance": "met"},
        {"item_id": 3018, "closed": True, "acceptance": "met"}], \
        "the failing receipt holds the close; the passing one closes as it always did"
    fm = _fm(held)
    assert fm["status"] != "done" and not fm.get("completed")
    acts = "\n".join(str(a) for a in (fm.get("activity_log") or []))
    assert "hand_run is still unexecuted" in acts
    assert "receipt 'exit 1' exited 1" in acts, \
        "the refusal names the failing receipt, not just that it refused"
    body = held.read_text()
    assert "**Left open.**" in body and "**Closed.**" not in body
    assert "still owed, for the owed-check job" in held.read_text(), \
        ("the owed sentence the branch that closed #2998 writes is still written to the "
         "item, so refusing the close loses the debt's record of itself")
    entries = O.entries_of(fm)
    assert any(e["kind"] == "path" and "kg.sqlite" in e["what"] for e in entries), \
        "#1910: a path the loop may not write is owed whether or not this closed"
    assert any(e["kind"] == "check" and "--apply" in e["what"] for e in entries)
    assert "hand_run" in fm, "and the block itself survives the sweep untouched"
    closed = _fm(done)
    assert closed["status"] == "done" and closed.get("completed"), \
        "the exit code is the guard, not the presence of a block"
    ev = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "item_landed"]
    assert [e["closed"] for e in ev] == [False, True], "the ledger row says it too"


# ── #3289: an item whose hand-run receipt still fails is held at dispatch ────

#: #3163's own shape: a stranded-pipeline carrier whose whole contract is a
#: command an attended session must run over runtime data, naming the runtime
#: path in its text as every carrier does.
_PS5_SET = "stranded-pipeline PS-4 -> ~/lloyd-data/_pipeline/ps-tasks"
_PS5_CMD = "test -e ~/lloyd-data/_pipeline/ps-tasks/PS-5.md"


def _carrier(d: Path, item_id: int, *, receipt: str | None = "exit 1",
             cmd: str | None = _PS5_CMD) -> Path:
    """A confirmed `up_next` carrier, its `hand_run:` block as specified.

    `receipt=None` leaves the key off (the #3017 ruling: an absent receipt is
    pending, never a clean zero), and `cmd=None` writes the item with no block at
    all, which is the #3027 case — a contract that merely names a runtime path
    and still expects a diff.
    """
    path = d / f"{item_id}-ps-5-apply-carrier.md"
    fm = {"status": "up_next", "priority": "low", "board": "lloyd",
          "created": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
          "tags": ["backlog", "spawned-by-pipeline-steward"]}
    if cmd is not None:
        block = {"since": "2026-10-25T00:00:00Z", "set": _PS5_SET, "cmd": cmd,
                 "schema": "a filed task with a mechanical check",
                 "report": "~/lloyd-data/_pipeline/ps-tasks/PS-5-report.md"}
        if receipt is not None:
            block["receipt"] = receipt
        fm["hand_run"] = block
    path.write_text(f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n"
                    "# PS-5 apply carrier\n\n"
                    "Blocks #3021. Contract: re-run the stranded apply over "
                    "`~/lloyd-data/_pipeline/ps-tasks`, verify the schema on disk, "
                    "write the report, and rule `PS-5` into RULED.\n",
                    encoding="utf-8")
    _confirm(item_id, acceptance="- re-run the apply, verify the schema on disk, "
                                 "write the report, rule PS-5 into RULED")
    return path


def test_a_carrier_whose_hand_run_receipt_fails_is_never_offered_to_a_round(isolated):
    """Clauses 1 + 2: the receipt decides the offer, both directions.

    #3027 is why this is a bug and not a nicety: it made runtime-data heads
    readable through a round's home, and the moment an item's whole clause was
    an unexecuted `hand_run:` write, dispatch started offering it. Three rounds
    were spent on exactly that (#3163 twice, #3167 once), each ending in the
    implementer's own "No diff can satisfy…" — an implement turn that runs the
    hand-run command is not an attended session by definition, so the offer
    could never be taken.

    The assertion is on `ready_confirmed`'s PAIRS and on `select_confirmed`, not
    on one of them: `select_confirmed` only re-orders this list and the board
    steward's `steward_pick` is restricted to it, so `ready_confirmed` is the
    single choke point — and the depth gate and `board_health` count the same
    list, which is the other reason a fix belongs here and nowhere downstream.

    The positive control is the same item with `receipt: exit 0` written as a
    SECOND file, not by editing the first: the point is that the carrier is held
    by its receipt alone, so an identical contract that has been run must be
    offered, and nothing about the file's name or path may decide it.
    """
    held = _carrier(isolated, 3163)
    done = _carrier(isolated, 3164, receipt="exit 0",
                    cmd="test -e /etc/hostname")
    assert held != done

    ids = [item.id for item, _ in B.ready_confirmed(S.LEDGER_PATH)]
    assert 3164 in ids, f"the carrier whose receipt passed was not offered: {ids}"
    assert 3163 not in ids, (
        "a carrier whose receipt exits 1 is still offered a round, which is the "
        f"turn that cannot succeed: {ids}")

    picked = B.select_confirmed(S.LEDGER_PATH)
    assert picked is not None and picked[0].id == 3164, (
        f"select_confirmed returned {None if picked is None else picked[0].id}")

    # And the same file, receipt flipped in place: held again, immediately.
    done.write_text(done.read_text(encoding="utf-8").replace("receipt: exit 0",
                                                             "receipt: exit 1"),
                    encoding="utf-8")
    ids = [item.id for item, _ in B.ready_confirmed(S.LEDGER_PATH)]
    assert 3164 not in ids, (
        "editing only the `receipt:` line left the item offerable, so the skip "
        f"keyed on something other than the exit code: {ids}")
    assert B.select_confirmed(S.LEDGER_PATH) is None, (
        "with both carriers held a round was still picked")


def test_the_dispatch_hold_keys_on_the_receipt_and_never_on_the_path(isolated):
    """Clause 3: #3027's property survives, and an unproven block is held.

    Two half-clauses, both needed. A carrier's contract ALWAYS names a runtime
    path — that is what makes it a carrier — so a skip that keyed on the path
    would re-break #3027: an item that merely mentions `~/lloyd-data/...` and
    still expects a diff must be offered, or the round that could fix it is
    blocked by the item's prose rather than by its receipt.

    The other half is the no-`receipt` block. #3017 ruled that an absent receipt
    is pending, never a clean zero, and the two closers already refuse to close
    over it; dispatch has to give the same answer or a block nobody has run yet
    is offered a round and an unattended session ends up deciding whether to run
    it. One predicate, three readers: this asserts the dispatch answer IS
    `owed.hand_run_pending`'s answer, so the pair cannot drift apart into a
    fourth opinion of what a failing receipt means.
    """
    _carrier(isolated, 3165, cmd=None)                  # names the path, no block
    _carrier(isolated, 3166, receipt=None)              # cmd, receipt never run
    _carrier(isolated, 3167, receipt="exit 1")          # the held one

    ids = [item.id for item, _ in B.ready_confirmed(S.LEDGER_PATH)]
    assert 3165 in ids, (
        "an item naming ~/lloyd-data/... with no hand_run block was withheld, "
        "which is #3027's readable-heads property undone by prose: " + str(ids))
    assert 3166 not in ids, (
        f"a block with no `receipt:` was offered: {ids}")
    assert 3167 not in ids, f"a failing receipt was offered: {ids}"

    for item_id, offered in ((3165, True), (3166, False), (3167, False)):
        fm, _ = B._split_frontmatter(
            (isolated / f"{item_id}-ps-5-apply-carrier.md").read_text(encoding="utf-8"))
        pending, _why = O.hand_run_pending(fm)
        assert bool(pending) is not offered, (
            f"item {item_id}: dispatch said offered={offered} while the closers' "
            f"own predicate says hand_run_pending={bool(pending)}")


def test_being_held_at_dispatch_writes_nothing_to_the_item_or_the_ledger(isolated):
    """Clause 4: a hold is an absence from a list, not an event.

    `ready_confirmed` is not only the dispatcher: the triage-depth gate
    (`app/autonomy.py`) and `board_health` count it on every board poll. A skip
    that stamped the item — an `owed` entry, a tag, an activity line — would let
    a health readout mutate the board hundreds of times a day and would make the
    hold look like a ruling nobody made. So the item must be byte-unchanged
    apart from what triage itself wrote, still `up_next`, and the ledger must
    hold nothing new.

    It must also stay VISIBLE: `owed.hand_runs()` is the readout an attended
    session reads, and holding an item at dispatch while dropping it from that
    list would turn a loud debt into a silent one — which is the failure #3017
    was filed over. Held-by-receipt and parked-by-marker stay distinguishable
    precisely because one appears there and the other does not.
    """
    path = _carrier(isolated, 3168)
    before_text = path.read_text(encoding="utf-8")
    before_events = len(S.read_events(path=S.LEDGER_PATH))

    assert 3168 not in [i for i, _ in B.ready_confirmed(S.LEDGER_PATH)]
    assert B.select_confirmed(S.LEDGER_PATH) is None
    # The same call a board poll makes, twice more: a health readout counting
    # this list must not accumulate anything by reading it.
    B.board_health(S.LEDGER_PATH)
    B.ready_confirmed(S.LEDGER_PATH)

    fm, _ = B._split_frontmatter(path.read_text(encoding="utf-8"))
    assert fm.get("status") == "up_next", (
        f"being held moved it out of the pool on its own: {fm.get('status')!r}")
    assert "owed" not in fm, f"the hold minted an owed entry: {fm.get('owed')!r}"
    assert fm.get("tags") == ["backlog", "spawned-by-pipeline-steward"], (
        f"the hold retagged it: {fm.get('tags')!r}")
    assert "## Activity" not in path.read_text(encoding="utf-8"), (
        "the hold wrote the item an activity line, so a board-health poll would "
        "leave a trail of them")
    assert path.read_text(encoding="utf-8") == before_text, "the file changed at all"
    assert len(S.read_events(path=S.LEDGER_PATH)) == before_events, (
        "the dispatch pass appended ledger events for a held item")

    listed = [r["item_id"] for r in O.hand_runs()]
    assert 3168 in listed, (
        f"the held carrier vanished from the hand_runs readout: {listed} — a "
        "debt nobody is offered a round for and nobody can see is how #3017's "
        "silent closure came back")


# ── #3461: the reconciler's met-landing branch is the THIRD closer ───────────
#
# `owed.close_item` (#3017) and the landing sweep (`close_settled_items`,
# "#3017: THE SECOND CLOSER") both read `owed.hand_run_pending`.
# `desired_statuses`'s met-landing branch is a third route to `done` and read
# neither, and the ledger shows the two disagreeing: on 2026-10-25 the sweep
# refused #3320 at 19:05:27 (`item_landed` with `"closed": false` and a reason
# opening "its hand_run is still unexecuted") and the reconcile closed it at
# 19:05:30 with that same refusal as its reason. Closing also took it out of
# `open_items`, which took it out of `owed.hand_runs()` — the one readout an
# attended session reads — so the 314-row dedup restore lost its only executor.
# A guard on one of two write surfaces is no guard; this is the third surface
# reading the same predicate, and the fourth (the umbrella member-fold) beside it.

def _met_landing_row(item_id, commit, *, closed, reason):
    """Append the `item_landed` row the sweep writes, so the reconciler is read
    against the row shape it actually reads rather than a summary of it."""
    S.append_event({"event": "item_landed", "item_id": item_id, "closed": closed,
                    "acceptance": "met", "round_id": f"SM_{item_id}", "commit": commit,
                    "vault": False, "reason": reason, "acceptance_source": "round",
                    "human_clauses": []}, path=S.LEDGER_PATH)


def _landed_draft(isolated, item_id, commit, *, name="A thing"):
    """An open (`draft`) item carrying a landing marker: the state the sweep
    leaves when it refuses to close, and the legacy state #1210 closes."""
    p = write_item(isolated, item_id, status="draft", name=name)
    B.update_frontmatter(p, {"automod_landed": commit})
    return p


def test_a_met_landing_never_closes_a_carrier_whose_hand_run_receipt_fails(isolated):
    """#3461 clause 1: the third closer reads the shared predicate.

    Two shapes, because the branch must be held by the RECEIPT and not by the
    row. The first is #3320's live sequence — the sweep runs, refuses, and the
    reconcile that follows must agree. The second hands the branch a row that
    says `closed: true` (the shape every sweep wrote before #3017's guard) with
    the receipt still exiting 1: only `hand_run_pending` can stop it there, and
    if that is the guard the fix installed, the first case would pass without it.
    """
    carrier = write_item(isolated, 3320, status="in_progress")
    _hand_run_on(carrier, "exit 1")
    _landed(3320, "SM_3320", SHA40, outcome=dict(MET_OUTCOME))
    assert B.close_settled_items(S.LEDGER_PATH) == [
        {"item_id": 3320, "closed": False, "acceptance": "met"}], \
        "the sweep holds it, as #3017 made it do"

    want = B.desired_statuses(S.LEDGER_PATH, None)
    status, why = want[3320][0], want[3320][1]
    assert status == "draft", (
        f"the reconcile proposed {status!r} for the item the sweep had just "
        f"refused — that is the 19:05:30 row that false-closed #3320: {why!r}")
    assert "hand_run" in why and "exit 1" in why and "exited 1" in why, (
        f"the proposed reason must carry the failing receipt command and the "
        f"reading running it produced, so a reader can tell held from untried: {why!r}")
    B.reconcile_statuses(S.LEDGER_PATH, None)
    fm = _fm(carrier)
    assert fm["status"] != "done" and not fm.get("completed")
    assert "hand_run" in fm, "the block survives the reconcile untouched"
    listed = [r["item_id"] for r in O.hand_runs()]
    assert 3320 in listed, (
        f"a reconcile that holds the item still dropped it from hand_runs(): {listed}")

    held = _landed_draft(isolated, 3321, SHA40)
    _hand_run_on(held, "exit 1")
    _met_landing_row(3321, SHA40, closed=True, reason="the round reported the acceptance check met")
    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[3321][0] == "draft", (
        f"a row saying `closed: true` outran the failing receipt: {want[3321][1]!r}")


def test_the_reconciler_never_proposes_done_when_the_landing_row_says_closed_false(isolated):
    """#3461 clause 2: one landing, one verdict — the sweep's.

    No `hand_run:` block on these items: the only evidence is the row, which is
    exactly how a sweep refusal can be undone by a `closed` field the reconciler
    never reads. `closed: false` must move the item to `draft` naming the sweep's
    refusal; `closed: true` is the same landing that settled, and #1210 still
    closes it — the guard keys on the flag, not on a met landing having once been
    refused.
    """
    held = _landed_draft(isolated, 3322, SHA40)
    sweep_reason = ("its hand_run is still unexecuted — receipt 'exit 1' exited 1 "
                    "— so the item stays open as the standing carrier")
    _met_landing_row(3322, SHA40, closed=False, reason=sweep_reason)
    settled = _landed_draft(isolated, 3323, SHA40)
    _met_landing_row(3323, SHA40, closed=True, reason="the round reported the acceptance check met")

    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[3322][0] == "draft", (
        f"the reconciler closed a landing the sweep wrote `closed: false` for: "
        f"{want[3322][1]!r}")
    assert "the landing sweep refused" in want[3322][1] \
        and "still unexecuted" in want[3322][1], (
        f"the move must say it came from the sweep and carry the sweep's own "
        f"refusal, or the two closers read as independent: {want[3322][1]!r}")
    assert want[3323][0] == "done" and SHA40 in want[3323][1], (
        "the control: `closed: true` is a settled landing and still closes, naming "
        f"the commit: {want[3323]!r}")
    B.reconcile_statuses(S.LEDGER_PATH, None)
    assert _fm(held)["status"] == "draft" and not _fm(held).get("completed")
    assert _fm(settled)["status"] == "done" and _fm(settled).get("completed")


def test_a_met_landing_that_settled_still_closes_whether_or_not_a_receipt_passed(isolated):
    """#3461 clause 3: the hold stops held carriers only.

    #1210's rule — a met landing is CLOSED — is the purpose of the branch, so
    every settled shape has to survive the guard: no `hand_run:` block at all
    (the overwhelming majority of landings), and a block whose receipt exits 0
    (the run was made). Neither may be parked in `draft`, or the fix trades one
    silent board for a stall of every landing.
    """
    plain = _landed_draft(isolated, 3324, SHA40, name="Plain landing")
    _met_landing_row(3324, SHA40, closed=True, reason="the round reported the acceptance check met")
    run = _landed_draft(isolated, 3325, SHA40, name="Run landing")
    _hand_run_on(run, "exit 0")
    _met_landing_row(3325, SHA40, closed=True, reason="the round reported the acceptance check met")

    want = B.desired_statuses(S.LEDGER_PATH, None)
    for iid, path in ((3324, plain), (3325, run)):
        status, why = want[iid][0], want[iid][1]
        assert status == "done", f"{iid} stopped closing: {why!r}"
        assert SHA40 in why, f"the move must name the landing commit: {why!r}"
    B.reconcile_statuses(S.LEDGER_PATH, None)
    for path in (plain, run):
        fm = _fm(path)
        assert fm["status"] == "done" and fm.get("completed"), \
            f"{path.name} was not closed by the pass"


def test_the_reconcile_shells_out_only_for_the_items_carrying_a_receipt(isolated, monkeypatch):
    """The cost caveat, pinned: `desired_statuses` runs at every turn end.

    `_receipt_passes` runs the receipt in a subprocess with a ~10 s bound, so a
    guard evaluated per open item would put that cost on every board read. It is
    evaluated inside the `acc == "met"` branch, on the front matter that loop
    already read, and `hand_run_pending` returns before touching a subprocess
    for an item with no block. This counts the calls: 100 open landings and one
    carrier must cost exactly one receipt run.
    """
    calls = []

    def fake(receipt):
        calls.append(receipt)
        return False, "exited 1: fake reading"

    monkeypatch.setattr(O, "_receipt_passes", fake)
    for iid in range(3400, 3410):
        _landed_draft(isolated, iid, SHA40, name=f"Landing {iid}")
        _met_landing_row(iid, SHA40, closed=True, reason="the round reported the acceptance check met")
    carrier = _landed_draft(isolated, 3410, SHA40, name="Carrier landing")
    _hand_run_on(carrier, "exit 1")
    _met_landing_row(3410, SHA40, closed=True, reason="the round reported the acceptance check met")

    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert len(calls) == 1, (
        f"the receipt ran {len(calls)} times for 11 open landings, one of which "
        "carries a hand_run block")
    assert want[3410][0] == "draft"
    for iid in range(3400, 3410):
        assert want[iid][0] == "done"


def test_an_umbrella_fold_holds_a_member_whose_hand_run_receipt_fails(isolated):
    """#3461 claim 6's fourth closer: the member-fold inside the same sweep.

    `close: True, acceptance: "met"` written from the UMBRELLA's landing, on a
    member the sweep only read to skip already-landed members — and `ready_confirmed`
    skips grouped items before its own #3289 hold, so a grouped carrier was held
    by neither surface. One landing, one predicate: a member whose receipt exits
    non-zero is not folded, keeps its block, and says why.
    """
    _umbrella(isolated, 50, [2, 5])
    held = next(isolated.glob("2-*.md"))
    _hand_run_on(held, "exit 1")
    _landed(50, "SM_50", "feedfacefeed", outcome=dict(MET))
    out = B.close_settled_items(S.LEDGER_PATH)
    assert {r["item_id"]: r["closed"] for r in out} == {50: True, 2: False, 5: True}, (
        f"the fold closed a member the sweep's own predicate holds: {out}")
    fm = _fm(held)
    assert fm["status"] != "done" and not fm.get("completed")
    assert fm.get("group") == 50, "held, not unfolded"
    assert "hand_run" in fm, "the member keeps the block that holds it"
    acts = "\n".join(str(a) for a in (fm.get("activity_log") or []))
    assert "hand_run" in acts and "exit 1" in acts and "exited 1" in acts, (
        f"the hold must name the failing receipt on the item: {acts!r}")
    assert not [e for e in S.read_events(path=S.LEDGER_PATH)
                if e.get("event") == "item_closed" and e.get("item_id") == 2], \
        "no close was recorded for the held member"
    closed = _fm(next(isolated.glob("5-*.md")))
    assert closed["status"] == "done" and closed["automod_landed"] == "feedfacefeed", \
        "the member with nothing holding it folds as it always did"


# ===========================================================================
# #3600 — a reap must not hand back an item another of its rounds is mid
# ===========================================================================

REAP_REASON = "its round was abandoned; back in the pool"


def _board_notes(item_id, isolated) -> list[str]:
    """The item's `board` activity journal, as the reaper writes it: `note_item` appends
    activity-log lines under the `board` where, and there is no `Item.notes` — a node that
    read a field that does not exist would pass by never finding the note it asserts."""
    fm = B._split_frontmatter(next(isolated.glob(f"{item_id}-*.md")).read_text(encoding="utf-8"))[0]
    log = fm.get("activity_log") or {}
    return log.get("board") if isinstance(log, dict) else log


def _live_promoted_round(item, live, *, commit="f" * 40):
    """Ledger rows for `live`: an implement round of `item` that was promoted and has NOT
    settled — #3524's `SM_20261029_150548`, promoted 16:47:56Z and settled 17:30:07Z, with
    the reaper putting the item back in the pool at 17:27:05Z in between. No `settled` row
    and no `rollback_succeeded` row, because the absence of both is exactly what
    `_live_promoted_rounds` counts as unsettled. The turn is over and its worktree is gone
    (the fixture gives a round only the trees it is told about), which is the real shape of
    a change sitting on `main` awaiting its observation window."""
    _started(item, 1_000.0)
    _finished(live, session="s-live", item=item)
    S.append_event({"event": "promoted", "round_id": live, "commit": commit,
                    "item_id": item, "target": "main"}, path=S.LEDGER_PATH)


def test_a_reap_holds_the_item_while_another_round_of_it_is_unsettled(isolated, monkeypatch,
                                                                    tmp_path):
    """The #3524 shape. The reaper closed one round of the item and, in the same breath,
    put the item back in the pool while a second round of it sat promoted-and-unsettled on
    `main`. The wrong status is walked back by the next reconciler pass (its unfinished-round
    branch at `backlog.py:5895`), so what is pinned here is that the move never happens:
    readiness holds an item only while a gate or landing is RUNNING, so through that window
    the item was offerable and could be given a fresh round while its earlier change was
    still under observation.

    The status is set to `in_progress` AFTER `_confirm` on purpose — `_confirm` itself ends
    by moving the item to `up_next`, so reading `up_next` after a reap without doing that
    would prove nothing about who wrote it."""
    import time as _t
    from workers.sources import autocode as I
    write_item(isolated, 3524, status="in_progress")
    _confirm(3524)
    B.set_status(3524, "in_progress", "running SM_REAPED")
    _live_promoted_round(3524, "SM_LIVE")
    aborted = _reaper_env(monkeypatch, tmp_path, observed=False,
                          closes_worktree=True, rounds=("SM_REAPED",))
    _started(3524, 2_000.0)
    _finished("SM_REAPED", session="s-gone", item=3524)
    assert B.select_confirmed(S.LEDGER_PATH) is None, "poolable, but the status kept it out"

    out = I.reap_abandoned_rounds(now=_t.time() + 1)
    assert aborted == ["SM_REAPED"] and {r["round_id"] for r in out} == {"SM_REAPED"}, \
        "the dead round is still closed — only the board move is withheld"
    assert B.item_by_id(3524).status == "in_progress", \
        "the reap moved an item whose other round is promoted and unsettled"
    assert B.select_confirmed(S.LEDGER_PATH) is None, \
        "the item is offerable while SM_LIVE's landing is under observation"

    board = _board_notes(3524, isolated)
    assert any("automod round SM_REAPED abandoned" in n for n in board), \
        "the reaper's own note went missing with the move: a closed round must still be " \
        "findable from its item"
    skip = [n for n in board if "was LEFT UNCHANGED" in n]
    assert len(skip) == 1, f"expected one note holding the move, got {skip}"
    for want in ("SM_LIVE", "SM_REAPED", "up_next", "unfinished"):
        assert want in skip[0], f"{want!r} missing from the hold note: {skip[0]}"


def test_the_guard_names_the_older_round_the_unfinished_state_belongs_to(
        isolated, monkeypatch, tmp_path):
    """The note is read by a person opening the item, and `unfinished_rounds` reports the
    OLDER round when that is where the state lives — which is #3524's case exactly: the
    reaped round had nothing running in it, the promoted-and-unsettled landing sat in the
    earlier one. Naming `SM_REAPED` would send the reader to the round that was just closed.
    The wording is the shared `ROUND_STATES` vocabulary the board steward renders from, so
    the note and the steward's line for the same item cannot describe two different states."""
    import time as _t
    from workers.sources import autocode as I
    write_item(isolated, 3525, status="in_progress")
    _confirm(3525)
    B.set_status(3525, "in_progress", "running SM_REAPED")
    _live_promoted_round(3525, "SM_LIVE")
    aborted = _reaper_env(monkeypatch, tmp_path, observed=False,
                          closes_worktree=True, rounds=("SM_REAPED",))
    _started(3525, 2_000.0)
    _finished("SM_REAPED", session="s-gone", item=3525)
    assert I.reap_abandoned_rounds(now=_t.time() + 1)
    assert aborted == ["SM_REAPED"]
    skip = [n for n in _board_notes(3525, isolated) if "was LEFT UNCHANGED" in n]
    assert len(skip) == 1, skip
    assert "round `SM_LIVE` is unfinished" in skip[0], skip[0]
    assert "promoted" in skip[0] and "not settled" in skip[0], skip[0]


def test_the_reaper_asks_the_shared_predicate_and_keeps_no_round_rule_of_its_own(
        isolated, monkeypatch, tmp_path):
    """The decision is `items_with_unfinished_rounds'`, not a copy of it: reporting the item
    from a stub of that ONE function is enough to hold the move, with no promoted row, no
    second round and no gate anywhere in the fixture. That is what makes the file-scanned
    assertion below worth having — a local re-derivation over promoted rows, worktree
    existence and the gate/landing markers would keep passing this node while the two
    answers disagreed, which is how the board steward's prompt and this machine writer came
    apart before `75b221c3` fixed only the prompt's half.

    The positive control is the pair to it: with the predicate reporting nothing, the same
    call moves the item, so the stub is not holding it by accident."""
    import time as _t
    from scripts.automod import backlog as BL
    from workers.sources import autocode as I
    write_item(isolated, 3600, status="in_progress")
    _confirm(3600)
    B.set_status(3600, "in_progress", "running SM_REAPED")
    # Both rounds need a tree of their own: `_reapable` refuses a round with no worktree,
    # so a control that reused the first node's map would silently reap nothing and the
    # "the guard moved it anyway" half would be reading an untouched board.
    aborted = _reaper_env(monkeypatch, tmp_path, observed=False,
                          closes_worktree=True, rounds=("SM_REAPED", "SM_REAPED2"))
    _started(3600, 2_000.0)
    _finished("SM_REAPED", session="s-gone", item=3600)
    monkeypatch.setattr(BL, "items_with_unfinished_rounds", lambda ledger: {3600})
    assert I.reap_abandoned_rounds(now=_t.time() + 1), "the round was not reaped at all"
    assert aborted == ["SM_REAPED"]
    assert B.item_by_id(3600).status == "in_progress", \
        "the reaper moved the item although the shared predicate said it was mid-round"

    write_item(isolated, 3601, status="in_progress")
    _confirm(3601)
    B.set_status(3601, "in_progress", "running SM_REAPED2")
    _started(3601, 2_000.0)
    _finished("SM_REAPED2", session="s-gone2", item=3601)
    monkeypatch.setattr(BL, "items_with_unfinished_rounds", lambda ledger: set())
    assert I.reap_abandoned_rounds(now=_t.time() + 1)
    assert B.item_by_id(3601).status == "up_next", \
        "the guard holds even when the predicate reports nothing"

    # The scan is of the two functions this change owns, not of the whole module. The file
    # already reads worktree existence and the gate/landing markers in `_reapable` and
    # `_loop_is_free`, written before this item existed, and rewriting those is not what
    # clause 3 asks; what it asks is that the DECISION added here be the predicate's. A
    # file-wide ban would have to fail on pre-existing code, and a test that fails on
    # someone else's line is a test someone will delete.
    import ast
    src = (_REPO_ROOT / "workers" / "sources" / "autocode.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    bodies = {n.name: ast.get_source_segment(src, n) or "" for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef)
              and n.name in ("_reap_round", "_unfinished_round_note")}
    assert set(bodies) == {"_reap_round", "_unfinished_round_note"}, \
        "the reaper's decision moved somewhere this scan does not look"
    assert "items_with_unfinished_rounds" in bodies["_unfinished_round_note"], \
        "the reaper stopped consulting #3546's predicate"
    for mine in ("_live_promoted_rounds", "_reverted_commits", "_landing_records",
                 "land_in_progress", "gate_in_progress", "worktree_path", "gate_passed_at",
                 "_unsettled_promotions"):
        for fname, body in bodies.items():
            assert mine not in body, (
                f"`{mine}` appears in `{fname}`: liveness arithmetic restated there is a "
                "second answer to `is this item mid-round`, and the two drifting apart is "
                "the incident this guard closes")


def test_a_reaped_round_with_no_other_live_round_still_returns_its_item(isolated, monkeypatch,
                                                                       tmp_path):
    """The common case, unchanged: nothing else is mid-round, so the item goes back to the
    pool carrying the reason text it always has — the half a person reads to tell a reap
    from a close. This is the paired control for the guard nodes above: each of them
    monkeypatches the predicate or seeds a promoted row, so none of them proves what the
    reaper does on an ordinary dead round."""
    import time as _t
    from workers.sources import autocode as I
    write_item(isolated, 1201, status="in_progress")
    _confirm(1201)
    B.set_status(1201, "in_progress", "running SM_ONLY")
    aborted = _reaper_env(monkeypatch, tmp_path, observed=False,
                          closes_worktree=True, rounds=("SM_ONLY",))
    _started(1201, 2_000.0)
    _finished("SM_ONLY", session="s-gone", item=1201)
    assert I.reap_abandoned_rounds(now=_t.time() + 1)
    assert aborted == ["SM_ONLY"]
    assert B.item_by_id(1201).status == "up_next"
    fm = B._split_frontmatter(next(isolated.glob("1201-*.md")).read_text(encoding="utf-8"))[0]
    moved = [e for e in fm.get("activity_log") or []
             if e.endswith("→ up_next: " + REAP_REASON)]
    assert moved, f"no status move carrying the reaper's reason: {fm.get('activity_log')}"
    assert B.select_confirmed(S.LEDGER_PATH)[0].id == 1201, \
        "moved on the board but still not offerable"
    board = _board_notes(1201, isolated)
    assert not any("was LEFT UNCHANGED" in n for n in board), \
        f"the guard wrote a hold note on a clean reap: {board}"


def test_the_orphan_reap_loop_moves_an_item_with_no_other_live_round(isolated, monkeypatch,
                                                                    tmp_path):
    """Clause 4's second call site. The guard sits inside `_reap_round`, which the
    finished-turn loop (autocode.py:649) and the tool-opened-orphan loop (:646) both reach,
    so the common case has to be alive at both — a guard written in the first loop instead
    would have left the orphan path moving items unguarded, and that path is the one that
    closes the rounds no implement row names."""
    import time as _t
    from workers.sources import autocode as I
    write_item(isolated, 1202, status="in_progress")
    _confirm(1202)
    B.set_status(1202, "in_progress", "running SM_ORPHAN")
    aborted = _reaper_env(monkeypatch, tmp_path, observed=False,
                          closes_worktree=True, rounds=("SM_ORPHAN",))
    now = _t.time() + 1
    _orphan_round("SM_ORPHAN", now - I.ORPHAN_ROUND_MIN_AGE_SECONDS - 5, tmp_path, item=1202)
    assert I.reap_abandoned_rounds(now=now), "the orphan loop reaped nothing"
    assert aborted == ["SM_ORPHAN"]
    assert B.item_by_id(1202).status == "up_next"
    fm = B._split_frontmatter(next(isolated.glob("1202-*.md")).read_text(encoding="utf-8"))[0]
    moved = [e for e in fm.get("activity_log") or []
             if e.endswith("→ up_next: " + REAP_REASON)]
    assert moved, f"no status move carrying the reaper's reason: {fm.get('activity_log')}"
    board = _board_notes(1202, isolated)
    assert not any("was LEFT UNCHANGED" in n for n in board), \
        f"the guard wrote a hold note on a clean reap: {board}"


# ===========================================================================
# #3683 — a re-offer must not contradict the round state the machine wrote itself
#
# On 2026-11-01 three items had their implement turn die at `turn_timeout` (3540 s)
# with the round's worktree still standing, and `desired_statuses` handed each back
# to the pool 2-3 seconds later as `offered again — incomplete` while its own board
# line carried `round_state=worktree` / `worktree+gate`: #3418 turn ended 02:12:41Z →
# `status_moved … offered again — incomplete` 02:12:43Z → moved BACK to
# `in_progress` by the reconciler's own landing-marker read 02:16:13Z → `item_landed`
# 02:32:10Z; #3456 14:26:11Z → 14:26:16Z → landed 14:56:46Z; #3508 19:23:35Z →
# 19:23:38Z → landed 20:04:27Z. Each was re-offered for work its OWN round finished
# minutes later. The unfinished-round guard sat only in the `spent` branch, so every
# other verdict — `incomplete`, `external`, `review_retry`, `reopened` — fell through
# to the re-offer with no liveness question asked at all. The board steward, shown
# that contradiction and holding an unconditional rule (while any round state holds
# the item stays `in_progress` and is NEVER proposed `up_next`), recorded the
# disagreement: those 4 are all of the instances after `36bb4aac`, and the whole of
# the 0.7851-vs-0.90 gap this class can move — clearing all four of the window's 121
# judged leaves 99/121 = 0.8182, still UNDER the floor, which is why no node here
# claims the floor is crossed.
# ===========================================================================

TIMEOUT_STOP = "turn_timeout"


def _turn_ran_out_of_clock(item, rid):
    """One implement turn that died at the wall clock without reaching a verdict —
    #3418's `stop_reason=turn_timeout` at 3540 s. No promotion, no gate row, no landing
    marker: `implement_outcomes` therefore reads `incomplete`, the verdict whose re-offer
    this item is about, and the only thing making the round unfinished is its state on
    disk. `num_turns` 250 is the round's real iteration budget, not a cap the rule reads.
    """
    _started(item, 2_000.0)
    S.append_event({"event": "backlog_implement", "item_id": item, "phase": "finished",
                    "round_id": rid, "session_id": f"s-{item}",
                    "stop_reason": TIMEOUT_STOP, "num_turns": 250}, path=S.LEDGER_PATH)


def _round_state(monkeypatch, tmp_path, *, standing=True, gate_live=False):
    """The round's live state, on the ONE surface `items_with_unfinished_rounds` reads.

    `standing=True` is the round's worktree on disk — the state the reaper takes away
    when it closes the round (`round.abort` is `W.remove(rid, keep_branch=True)`), which
    is why a hold keyed on it decays instead of pinning an item for good.
    `standing=False` removes the directory, so the same call answers "no tree".
    `gate_live` is the other half of #3508's `round_state=worktree+gate`.
    `read_current` is pinned to None so the pass cannot see the live round this very
    session opened.
    """
    import shutil
    from scripts.automod import worktree as W
    wt = tmp_path / "wt"
    if standing:
        wt.mkdir(exist_ok=True)
    else:
        shutil.rmtree(wt, ignore_errors=True)
    monkeypatch.setattr(W, "worktree_path", lambda rid: wt)
    monkeypatch.setattr(S, "read_current", lambda: None)
    monkeypatch.setattr(S, "gate_in_progress",
                        lambda rid: gate_live and rid.startswith("SM_"))
    return wt


def test_an_item_whose_turn_ran_out_of_clock_is_not_re_offered_while_its_tree_stands(
        isolated, monkeypatch, tmp_path):
    """Clause 1 — #3418's shape on the machine's side. The turn timed out, its worktree
    stands, so `items_with_unfinished_rounds` counts the item mid-round; the pass that
    wrote the `offered again — incomplete` move at 02:12:43Z must write no such thing.
    Asserting the reconcile writes NO move at all is the point of the node: the item was
    already `in_progress`, so the row the loop is fixed for is a row that stops existing
    rather than one that gets corrected a few minutes later."""
    write_item(isolated, 3418, status="in_progress")
    _confirm(3418)
    # AFTER `_confirm`, which ends by moving the item to `up_next`: the board state at
    # 02:12:41Z was `in_progress`, because the round was running. Setting it in the
    # `write_item` call would leave the item `up_next` and the reconcile's own move back
    # to `in_progress` would read as the defect this node is about.
    B.set_status(3418, "in_progress", "round SM_20261101_011407 running")
    _turn_ran_out_of_clock(3418, "SM_20261101_011407")
    _round_state(monkeypatch, tmp_path)

    assert B.implement_outcomes(S.LEDGER_PATH)[3418][0] == "incomplete", \
        "the fixture must be the incident's own verdict — the re-offer is what was written"
    assert 3418 in B.items_with_unfinished_rounds(S.LEDGER_PATH), \
        "the worktree stands: the shared predicate calls this round unfinished"

    want = B.desired_statuses(S.LEDGER_PATH)[3418]
    assert want[0] == "in_progress", f"the machine still wants {want[0]!r}: {want}"
    assert len(want) == 2, f"a hold is not an owed decision: {want}"
    assert not want[1].startswith("offered again"), want

    assert B.reconcile_statuses(S.LEDGER_PATH) == [], \
        "the pass that moved #3418 to up_next two seconds after its turn died still moves it"
    assert not [e for e in S.read_events(path=S.LEDGER_PATH)
                if e.get("event") == "status_moved"], "a status_moved row was written anyway"


def test_the_re_offer_hold_is_the_shared_predicate_s_decision_and_no_liveness_rule_of_its_own(
        isolated, monkeypatch, tmp_path):
    """Clause 2 — the decision belongs to `items_with_unfinished_rounds` and to nothing
    else in this function. Stubbing that ONE function is enough to produce the hold and,
    in the control, enough to produce the re-offer WHILE THE WORKTREE IS STILL STANDING:
    if `desired_statuses` tested the tree for itself, the control would hold and this node
    would fail. That is the pair #3600's reaper guard uses for the same reason — a local
    re-derivation would keep passing the stub nodes while the two answers disagreed, and
    the two answers drifting apart is the incident class.

    The scan covers `desired_statuses`' own body and bans the two signals a re-offer
    could have re-derived (worktree existence, the gate marker) plus the promotion helper.
    It deliberately does NOT ban `land_in_progress` or `_reverted_commits`: both were
    already read here before this item existed — the landing-marker gap closed #1197 and
    #1199 on 2026-09-17, the revert set feeds the `observing` branch — and a guard that
    fails on somebody else's line is a guard somebody deletes."""
    from scripts.automod import backlog as BL
    write_item(isolated, 3508, status="in_progress")
    _confirm(3508)
    _turn_ran_out_of_clock(3508, "SM_20261101_182616")
    _round_state(monkeypatch, tmp_path, gate_live=True)

    asked: list[bool] = []

    def held(ledger, *, history=None, count_kept_promotions=True):
        asked.append(count_kept_promotions)
        return {3508}

    monkeypatch.setattr(BL, "items_with_unfinished_rounds", held)
    assert B.desired_statuses(S.LEDGER_PATH)[3508][0] == "in_progress", \
        "the predicate is not what decides the hold"
    assert set(asked) == {True}, (
        f"the re-offer hold stopped asking the shared predicate with the promotion arm on "
        f"(#4629 gave it an arm set; only the spent park may narrow it): {asked}")

    monkeypatch.setattr(BL, "items_with_unfinished_rounds",
                        lambda ledger, *, history=None, count_kept_promotions=True: set())
    want = B.desired_statuses(S.LEDGER_PATH)[3508]
    assert want[0] == "up_next" and want[1].startswith("offered again — incomplete"), \
        f"the stub is holding by something besides itself: {want}"

    import ast
    src = (_REPO_ROOT / "scripts" / "automod" / "backlog.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef)
              and n.name == "desired_statuses")
    body = ast.get_source_segment(src, fn) or ""
    assert "items_with_unfinished_rounds" in body, \
        "the pass stopped asking #3546's predicate, so the hold is somebody else's arithmetic"
    for mine in ("worktree_path", "gate_in_progress", "_live_promoted_rounds"):
        assert mine not in body, (
            f"`{mine}` is read inside `desired_statuses`: a second liveness test there is a "
            "second answer to `is this round over`, and the drift between two such answers is "
            "the incident this item closes (`68425af5` and `36bb4aac` both name that drift)")


def test_the_hold_releases_the_moment_the_round_is_over_and_the_re_offer_reads_as_before(
        isolated, monkeypatch, tmp_path):
    """Clause 3 — the release edge, #3456's shape. The same fixture with the tree removed
    (what `round.abort` = `W.remove(rid, keep_branch=True)` does when the reaper closes the
    round) has to read `up_next` again with `offered again — incomplete` in its reason and
    have the reconcile WRITE that move. Without this half, a worktree an abort failed to
    remove would hold the item out of the pool for good — the exact objection
    `items_being_gated_or_landed`'s own docstring raises against a bare worktree, and the
    reason that predicate stays narrow while this hold leans on the shared one."""
    write_item(isolated, 3456, status="in_progress")
    _confirm(3456)
    # `in_progress` again after `_confirm` moved it (see the #3418 node): the release
    # edge is only worth having if the item is sitting where the hold leaves it, so the
    # `up_next` move below has to be earned back.
    B.set_status(3456, "in_progress", "round SM_20261101_132930 running")
    _turn_ran_out_of_clock(3456, "SM_20261101_132930")
    _round_state(monkeypatch, tmp_path)
    assert B.desired_statuses(S.LEDGER_PATH)[3456][0] == "in_progress", "the fixture holds"
    assert B.reconcile_statuses(S.LEDGER_PATH) == [], "the hold writes no move either"

    _round_state(monkeypatch, tmp_path, standing=False)
    assert 3456 not in B.items_with_unfinished_rounds(S.LEDGER_PATH), \
        "tree, gate and landing all gone, yet the shared predicate still counts the round"
    want = B.desired_statuses(S.LEDGER_PATH)[3456]
    assert want[0] == "up_next", f"a hold outlived its round: {want}"
    assert "offered again — incomplete" in want[1], want
    moved = B.reconcile_statuses(S.LEDGER_PATH)
    assert [m["to"] for m in moved] == ["up_next"], moved


def test_an_ended_round_keeps_every_re_offer_it_already_had(isolated, monkeypatch, tmp_path):
    """Clause 4, first half — the two other re-offer verdicts, on a round that IS over.
    `external` (the gate refused it on pre-existing breakage) and `review_retry` (the
    review rung sent the implementation back with the premise sound) must keep exactly the
    status and the reason text they have today: the branch this item adds fires only when
    the shared predicate counts the round, so a verdict on a dead round is untouched."""
    write_item(isolated, 446, status="in_progress")
    _confirm(446)
    _blocked_round(446, "SM_446", external=True, stop_reason="stop")
    write_item(isolated, 487, status="in_progress")
    _confirm(487)
    _started(487, 1_000.0)
    S.append_event({"event": "backlog_implement", "item_id": 487, "phase": "finished",
                    "round_id": "SM_487", "session_id": "s487", "stop_reason": "stop",
                    "num_turns": 60}, path=S.LEDGER_PATH)
    S.append_event({"event": "gate", "round_id": "SM_487", "rung": "review", "ok": False,
                    "review_retry": True, "review_findings": "clause 2 has no node"},
                   path=S.LEDGER_PATH)
    _round_state(monkeypatch, tmp_path, standing=False)

    outcomes = B.implement_outcomes(S.LEDGER_PATH)
    assert (outcomes[446][0], outcomes[487][0]) == ("external", "review_retry"), outcomes
    for iid, verdict in ((446, "external"), (487, "review_retry")):
        want = B.desired_statuses(S.LEDGER_PATH)[iid]
        assert want[0] == "up_next", (iid, want)
        assert want[1].startswith(f"offered again — {verdict}"), (iid, want)


def test_the_hold_changes_no_dispatch_decision_for_the_item_the_pool_already_refused(
        isolated, monkeypatch, tmp_path):
    """Clause 4, second half — #3508's shape (`round_state=worktree+gate`), and the claim
    the risk bound rests on read as a measurement rather than as prose. Both columns are
    run against the SAME code: the first takes the status the OLD branch wrote (`up_next`,
    set here by hand) and shows the pool refused the item anyway, because
    `ready_confirmed` reads `items_being_gated_or_landed` — a predicate this diff does not
    touch. The second takes the status the hold writes. Same pick, both times, so no round
    that was going to run stops running and none that was refused starts.

    Scope of the claim, stated because the item states it and a later reader re-runs it:
    the pool already refused the item while a GATE or LANDING marker was live. In the bare
    `round_state=worktree` shape (#3418, between its turn ending and the landing marker
    appearing) the pre-existing `busy` set did not hold it, so there the hold closes a real
    — if brief — offerable window rather than changing nothing. See the round's findings."""
    write_item(isolated, 3508, status="in_progress")
    _confirm(3508)
    _turn_ran_out_of_clock(3508, "SM_20261101_182616")
    _round_state(monkeypatch, tmp_path, gate_live=True)
    write_item(isolated, 3509, status="up_next")
    _confirm(3509)
    assert 3508 in B.items_being_gated_or_landed(S.LEDGER_PATH), \
        "this node is about the gate-live shape; without the marker the pool never refused it"

    for status in ("up_next", "in_progress"):
        B.set_status(3508, status, f"dispatch column: {status}")
        assert [i.id for i, _ in B.ready_confirmed(S.LEDGER_PATH)] == [3509], status
        assert B.select_confirmed(S.LEDGER_PATH)[0].id == 3509, status


# ── #3791: a carrier is never proposed at the pool status ───────────────────
#
# `ready_confirmed` refuses to OFFER a round over an unexecuted `hand_run:`
# receipt (#3289), and `desired_statuses` proposed `up_next` for exactly those
# items. The reconciler therefore wrote a status that nothing can pick up, and
# the board steward — told by its own line that a confirmed item is one the loop
# MAY implement — answered `draft` and was scored as disagreeing with the
# machine. Measured at triage on the live window: 8 of its 19 disagreement rows
# were these four items (#3433 #3537 #3656 #3704) over two scored ticks, each
# with `hand_run_pending` reading held and `desired_statuses` reading
# `('up_next', 'triage confirmed it with an acceptance check')`.
#
# The fix is one predicate at every route to the pool status, so the two
# surfaces cannot hold different answers to "can dispatch act on this item". The
# nodes below are the pair's agreement, not one side's list.

_LIVE_RECEIPT = "exit 1"


def test_a_confirmed_carrier_is_parked_at_draft_and_the_reconciler_writes_it(isolated):
    """#3791 clause 1: the pool status asks the dispatcher's question, and the
    park reaches the board.

    #3433's own shape: confirmed with an acceptance, `up_next` on the board, a
    `hand_run:` block whose receipt exits 1. The table must answer `draft`, and
    the reason must name the RECEIPT and what running it said — not the item's
    paths, which is the sentence that would park #3027's readable-heads case by
    its prose instead of by its receipt. Then `reconcile_statuses` is run for
    real, because a table nobody writes is not what the steward was scored
    against: the board line, the `status_moved` row and the dispatcher all read
    the file this call leaves behind.
    """
    _carrier(isolated, 3433, receipt=_LIVE_RECEIPT)

    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[3433][0] != B.IMPLEMENT_POOL_STATUS, (
        f"the table still wants the pool status for a carrier the dispatcher "
        f"refuses: {want[3433]}")
    assert want[3433][0] == "draft", want[3433]
    why = want[3433][1]
    assert _LIVE_RECEIPT in why and "exited 1" in why, (
        f"the reason does not name the receipt and its reading, so a reader "
        f"cannot tell a held item from one nobody attempted: {why!r}")
    assert "ps-tasks" not in why, (
        f"the reason cites the item's paths rather than the receipt measurement: "
        f"{why!r}")

    moved = B.reconcile_statuses(S.LEDGER_PATH, None)
    assert {"item_id": 3433, "from": "up_next", "to": "draft"} in moved, moved
    fm, _ = B._split_frontmatter((isolated / "3433-ps-5-apply-carrier.md").read_text(
        encoding="utf-8"))
    assert fm["status"] == "draft", fm
    assert B.desired_statuses(S.LEDGER_PATH, None)[3433][0] == "draft", (
        "the park is not idempotent, so the reconciler will fight it every pass")


def test_the_pool_park_keys_on_the_receipt_and_never_on_the_paths(isolated):
    """#3791 clause 2: #3027's case and every paid carrier stay dispatchable.

    Three items, three shapes, and the two directions of the clause. #3657
    carries no `hand_run:` block at all — its body merely NAMES a runtime path,
    which is #3027's readable-heads case — and stays `up_next`: parking it on its
    prose is the failure that item exists to prevent. #3658's receipt exits
    0 — the attended run happened, the debt is paid — and likewise stays
    `up_next`, so a round can still take it. #3659 is the clause's other side: a
    block whose `receipt:` was never run is pending, never a clean zero (#3017),
    and is parked.

    A park keyed on "the item mentions ~/lloyd-data" or on "the item carries a
    `hand_run:` block" would redden this node, because #3657 and #3659 differ in
    nothing but the block's receipt line and must land on opposite sides. The
    receipt is flipped in place on #3658 at the end: the same file, with nothing
    but the `receipt:` line changed, must go the other way.
    """
    _carrier(isolated, 3657, cmd=None)                  # names the path, no block
    paid = _carrier(isolated, 3658, receipt="exit 0", cmd="test -e /etc/hostname")
    _carrier(isolated, 3659, receipt=None)              # block, receipt never run
    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[3657][0] == B.IMPLEMENT_POOL_STATUS, want[3657]
    assert want[3658][0] == B.IMPLEMENT_POOL_STATUS, want[3658]
    # #3659 is the opposite half and belongs to clause 2's other sentence: a
    # block whose receipt was never run IS pending (#3017: never a clean zero),
    # so it is NOT offered the pool status while the two above are.
    assert want[3659][0] == "draft", want[3659]

    paid.write_text(paid.read_text(encoding="utf-8").replace("receipt: exit 0",
                                                             "receipt: exit 1"),
                    encoding="utf-8")
    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[3658][0] == "draft", (
        "flipping only the receipt line left the pool status standing, so the "
        f"park keyed on something other than the measurement: {want[3658]}")
    assert want[3657][0] == B.IMPLEMENT_POOL_STATUS, want[3657]


def test_no_item_the_pool_refuses_is_one_the_table_wants_at_the_pool_status(isolated):
    """#3791 clause 3: the two surfaces hold one answer, over one board.

    One fixture board, four items, and the clause read as the universal it is:
    for every item on this board, if `ready_confirmed` does not offer it, then
    `desired_statuses` must not want it at `IMPLEMENT_POOL_STATUS` either. The
    two functions are called over the same board and the same ledger, once, so
    the assertion is about the pair and not about a fixture that was chosen to
    agree with itself.

    The board deliberately carries BOTH halves of the receipt question — a
    pending-receipt carrier and a passing-receipt carrier, differing in nothing but
    their id and the one `receipt:` line — plus a no-block item naming a runtime
    path and a block whose receipt was never run. The non-vacuity guards come
    first: if the pool offered nothing the loop below would be an empty
    conjunction, and if the passing carrier were refused the loop would be
    satisfied by a pool that refuses everything.
    """
    _carrier(isolated, 4101, receipt="exit 1")          # pending: refused
    _carrier(isolated, 4102, receipt="exit 0", cmd="test -e /etc/hostname")   # paid
    _carrier(isolated, 4103, cmd=None)                  # no block at all
    _carrier(isolated, 4104, receipt=None)              # block, never run
    ids = {4101, 4102, 4103, 4104}

    offered = {i.id for i, _ in B.ready_confirmed(S.LEDGER_PATH)}
    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert 4102 in offered and 4103 in offered, (
        f"the pool stopped offering the items it must offer, which would make the "
        f"loop below vacuous: {sorted(offered)}")
    assert 4101 in ids - offered, "the pending carrier was offered, so #3289 is undone"
    assert want[4102][0] == B.IMPLEMENT_POOL_STATUS, want[4102]
    assert want[4103][0] == B.IMPLEMENT_POOL_STATUS, want[4103]

    for iid in sorted(ids - offered):
        got = want.get(iid)
        assert got is not None, f"#{iid} is on the board but the table has no answer"
        assert got[0] != B.IMPLEMENT_POOL_STATUS, (
            f"#{iid}: the pool refuses it and the table wants {got[0]!r} — that is "
            f"the pair #3791 was filed over: {got}")


# ── #4284: a retiring close refuses to un-publish an unexecuted hand_run ───────
#
# Every other closer in the module asks whether a carrier's receipt passes —
# `_close_settled_items`, `desired_statuses`, `ready_confirmed`, `owed.close_item` —
# and `record_verdict`'s RETIRING branch, the one that takes an item to `done` on a
# `stale`/`already_done` triage, asked nothing. `owed.hand_runs` skips
# `CLOSED_STATUSES` by design ("a CLOSED item holding an unexecuted run is the exact
# state this exists to make impossible"), so that one branch was a route from a live
# carrier to a run nobody can launch, with the `hand_run:` block left in a closed file
# nothing reads. The nodes below pin the four things that must now be true.

#: #4066's block, the shape Alan wrote by hand on 2026-11-18 with no reader in the
#: repo: `hand_run_waived: {set, cmd, since, waived, waived_why}`. The `waived_why` is
#: the whole of it — `waived:` alone is a timestamp anyone could type.
_WAIVED_WHY = ("the runtime never started, so its supervisor entry is moot; the pair "
               "set in `hand_run` above cannot come live by any route")


def _patch(path, **keys):
    """Rewrite an item's front matter with these keys, body untouched.

    `update_frontmatter` serialises a value to a scalar, so a nested block like
    #4066's `hand_run_waived` has to go in as a mapping or the reader sees a string
    and answers "" for it.
    """
    _, fm_text, body = path.read_text(encoding="utf-8").split("---\n", 2)
    fm = yaml.safe_load(fm_text)
    fm.update(keys)
    path.write_text("---\n" + yaml.dump(fm, default_flow_style=False) + "---\n"
                    + body, encoding="utf-8")


def _waived(path, why: str | None = _WAIVED_WHY):
    """Give the carrier a written waiver, in #4066's shape.

    `why=None` leaves `waived_why` off the block entirely and `why=""` writes it empty;
    both are the case that must NOT open the gate, and they are why this takes the
    reason as an argument rather than a flag.
    """
    block = {"set": _PS5_SET, "cmd": _PS5_CMD, "since": "2026-10-25T00:00:00Z",
             "waived": "2026-11-18T17:11:42.975876"}
    if why is not None:
        block["waived_why"] = why
    _patch(path, hand_run_waived=block)


def _retire(path, verdict: str = "stale"):
    """The unguarded call, exactly as the three live routes make it."""
    return B.record_verdict(B.load_item(path), verdict,
                            "the premise predates the rename", close=True)


def test_a_retiring_close_refuses_a_carrier_whose_receipt_still_fails(isolated):
    """Clause 1: `stale` + close=True on a red receipt moves nothing.

    Before this the branch wrote `status: done`, `completed` and
    `autotriage_retired` and the carrier vanished from `owed.hand_runs` — the loss
    #3966 and #4043 were retired with their runs unrun, which triage showed was
    rail-authoring in their case and is only structural here. What must survive is
    the verdict itself: triage said `stale`, and the item is not reopened by this.
    """
    p = _carrier(isolated, 4284)
    _patch(p, tags=["backlog", "spawned-by-pipeline-steward", "needs-human"])

    assert _retire(p) is None, "the closer still returned a path for a close it did not do"

    fm = _fm(p)
    assert fm["status"] == "up_next", f"the carrier moved to {fm['status']!r}"
    assert "completed" not in fm, fm.get("completed")
    assert "autotriage_retired" not in fm, fm.get("autotriage_retired")
    assert "needs-human" in fm.get("tags", []), "the carrier keeps its human tag"
    assert any("**stale**" in str(e) for e in fm["activity_log"]), \
        "a refused CLOSE must not swallow the verdict that was actually recorded"

    line = str(fm["activity_log"][-1])
    assert "REFUSED" in line and "hand-run" in line, line
    assert "exit 1" in line and "exited 1" in line, \
        f"the refusal must carry the receipt and its reading: {line}"


def test_a_written_waiver_opens_the_retiring_close_and_an_empty_one_does_not(isolated):
    """Clause 2: the exemption is a stated reason, and nothing narrower than one.

    #4066's block is Alan's own shape, unread by code until now. A block that carries
    only `waived:` — the timestamp half — would make the exemption a bare boolean
    whoever held the file could type, so both the missing key and the empty string
    have to keep the hold.
    """
    good = _carrier(isolated, 4281)
    empty = _carrier(isolated, 4282)
    missing = _carrier(isolated, 4283)
    _waived(good)
    _waived(empty, why="")
    _waived(missing, why=None)

    assert _retire(good) == good
    fm = _fm(good)
    assert fm["status"] == "done" and fm.get("completed") and \
        fm.get("autotriage_retired") == "stale", fm["status"]

    for path, label in ((empty, "empty `waived_why`"), (missing, "no `waived_why` key")):
        assert _retire(path) is None, f"a {label} waived the close"
        assert _fm(path)["status"] == "up_next", f"a {label} moved the carrier"


def test_a_retiring_close_still_closes_a_carrier_whose_receipt_passes(isolated):
    """Clause 3: the hold fires on a red receipt, never on the presence of a block.

    #3060's verdict close was legitimate — its receipt printed `PAIRS_LIVE=2/2` and
    exited 0 — and a guard that held every carrier would strand a discharged run's
    item open forever, which is a worse bug than the one being fixed.
    """
    p = _carrier(isolated, 4285, receipt="exit 0")

    assert _retire(p, "already_done") == p

    fm = _fm(p)
    assert fm["status"] == "done" and fm.get("completed"), fm["status"]
    assert fm.get("autotriage_retired") == "already_done"
    assert not any("REFUSED" in str(e) for e in fm["activity_log"]), \
        "a discharged carrier must not be told it was held"


def test_a_refused_retiring_close_leaves_the_launch_readout_untouched(isolated):
    """Clause 4: `owed.hand_runs()` is identical across the refusal.

    This is the whole point of the guard rather than a status check: the readout an
    attended session launches from reads OPEN items only, so the close and the loss of
    the run are the same event. Asserting the list is unchanged is asserting the run
    is still launchable, which no front-matter assertion says.
    """
    carrier = _carrier(isolated, 4286)
    discharged = _carrier(isolated, 4287, receipt="exit 0")
    before = O.hand_runs()
    # The readout lists a carrier only while its receipt fails, so the discharged
    # #4287 is absent BEFORE the calls too: its absence must not be mistaken for this
    # guard working, which is why the node also asserts the held one is present.
    assert [h["item_id"] for h in before] == [4286], before

    assert _retire(carrier) is None
    assert _retire(discharged) == discharged

    assert O.hand_runs() == before, (
        f"a refused close changed the launch readout: {before} -> {O.hand_runs()}")


# ===========================================================================
# The arm that fires on an ABSENT row survives #4471's abstention (clause 3)
#
# `status_pass_store_mismatch` is a new abstention in front of every arm of
# `desired_statuses`. The arm that parks an untriaged item is the only one that fires on a row
# being MISSING rather than on one being FOUND, so it is the arm an over-broad abstention would
# kill silently — in the direction that stops the board being tidied, not the direction that
# stops it being parked. #4471's own measurement is why the narrowing is safe the other way: of
# the 158 items a redirected pass parked on 2026-11-21, 158 carried a `backlog_triage` row with
# `verdict: confirmed` in the merged corpus and ZERO had no triage row at all. Every park that
# window produced was this arm firing on the wrong store, and the case it exists for had not
# happened even once.
# ===========================================================================

def test_the_never_triaged_arm_still_parks_on_the_board_s_own_store(isolated, monkeypatch):
    """#4471 clause 3: a healthy store holding other items' `backlog_triage` rows, an open
    `up_next` item with no triage row of its own — the park still answers, and is written."""
    monkeypatch.setattr(B, "PRODUCTION_BOARD_DIR", isolated)
    monkeypatch.setattr(B, "PRODUCTION_STORE_DIR", S.LEDGER_PATH.parent)
    write_item(isolated, 9310); _confirm(9310)         # the store's own history
    write_item(isolated, 9311); _confirm(9311)
    write_item(isolated, 9312, status="up_next")       # nobody ever triaged this one

    assert not B.status_pass_store_mismatch(S.LEDGER_PATH), (
        "the store belonging to the board a pass is writing is never the refused one")
    want = B.desired_statuses(S.LEDGER_PATH, None)
    assert want[9312][:2] == ("draft", "never triaged; autotriage reads draft"), (
        "the arm #4471 narrows still catches the case it exists for")
    moved = [(m["item_id"], m["from"], m["to"])
             for m in B.reconcile_statuses(S.LEDGER_PATH, None)]
    assert moved == [(9312, "up_next", "draft")], (
        "and the pass writes that move, booking its row in the store it read")


#: "Long after the turn ended", for the reaper nodes above that pass `now=`. Twenty
#: minutes is the fixed grace `workers.sources.autocode` carried as
#: `ABANDON_GRACE_SECONDS` until 2026-11-22; nothing in production had read that
#: constant since the grace became `autocode.abandon_grace_seconds` (default 0), and
#: these four call sites were its only readers. The number is kept so each node still
#: asks about a moment past any grace a config could plausibly set.
_PAST_ANY_GRACE = 20 * 60


# ── #4610: a terminal implement row with `round_id: null` named no round ──────
#
# Both mid-round guards joined an item to its live round through the `round_id`
# on the item's own implement rows, so a terminal row that reported
# `round_id: null` left them answering "no round, so nothing is running" while
# the item's own landing was still writing. Measured at triage on 2026-11-26:
# 104 of the 1228 `backlog_implement` rows are terminal with a null round id
# (101 `finished`, 3 `infra_failed`), 95 of them `surface=vault`. `retriage_spent_items`
# filters only on `items_with_unfinished_rounds`, so a `backlog_retriage` row
# landed over a running landing. The four nodes below are the hold, its vault
# half, its bound, and its release.

def _null_round_row(item_id):
    """An implement history whose terminal row names no round — the #4610 shape.

    `_landed(..., vault=True)` already writes this row for a vault land; this is
    the same row without the promotion, so the guards see a spent-or-spending
    terminal turn with no round to ask about.
    """
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "started"},
                   path=S.LEDGER_PATH)
    S.append_event({"event": "backlog_implement", "item_id": item_id, "phase": "finished",
                    "round_id": None, "stop_reason": "stop", "num_turns": 40},
                   path=S.LEDGER_PATH)


def _scratch_round_store(monkeypatch, tmp_path):
    """Isolate the round store and the vault-marker dir for a live-marker node.

    Left alone, the guards would read the real `rounds/` and `vault_lands/`,
    where another round's marker is a fact about the machine and not about the
    test. `marker_pid_is_live`'s automod-identity leg is not the subject here
    (`tests/test_automod_marker_identity.py` pins it), so liveness stays what
    the neighbouring guard fixtures use: `pid_alive`.
    """
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    monkeypatch.setattr(S, "VAULT_LAND_DIR", tmp_path / "vault_lands")
    monkeypatch.setattr(S, "read_current", lambda: None)
    monkeypatch.setattr(S, "marker_pid_is_live",
                        lambda pid, started_at=None: S.pid_alive(pid))
    return tmp_path / "rounds"


def _code_marker(rid, *, item, kind="land", pid=None):
    """A gate/land marker for `rid` whose `run_spec.yaml` binds `item` (None = an
    item-less round). The marker record itself carries no item id
    (`state.write_gate_marker` stores pid/started_at/started_iso/head/by,
    `state.write_land_marker` pid/started_at/started_iso/by), which is exactly
    why the join has to go through the spec.
    """
    import os
    import yaml as _yaml
    (S.ROUNDS_DIR / rid).mkdir(parents=True, exist_ok=True)
    spec = {"objective": "a thing", "code": {"base_commit": "0" * 40}}
    if item is not None:
        spec["item"] = {"id": int(item)}
    (S.ROUNDS_DIR / rid / "run_spec.yaml").write_text(_yaml.dump(spec), encoding="utf-8")
    pid = os.getpid() if pid is None else pid
    (S.write_gate_marker if kind == "gate" else S.write_land_marker)(rid, pid=pid)


def _dead_pid() -> int:
    """A pid the kernel has handed back: spawned, waited, gone."""
    import subprocess
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


@pytest.mark.parametrize("source", ["land", "gate", "current"])
def test_a_null_round_id_item_whose_round_is_live_is_held_by_both_guards(
        isolated, monkeypatch, tmp_path, source):
    """#4610 clause 1: the item's terminal row names no round, yet its landing is
    running — so `retriage_spent_items` must not be allowed to re-judge it.

    All three code-side sources of the shared helper are the same claim from a
    different file, so all three are asked here: a live `land.running`, a live
    `gate.running`, and a `current.json` round the guardian is still observing.
    `items_being_gated_or_landed` is the one that had no fallback at all, so it
    is asserted in the same breath as `items_with_unfinished_rounds`.
    """
    _scratch_round_store(monkeypatch, tmp_path)
    write_item(isolated, 9401)
    _null_round_row(9401)
    if source == "current":
        (S.ROUNDS_DIR / "SM_9401").mkdir(parents=True, exist_ok=True)
        (S.ROUNDS_DIR / "SM_9401" / "run_spec.yaml").write_text(
            yaml.dump({"item": {"id": 9401}}), encoding="utf-8")
        monkeypatch.setattr(S, "read_current",
                            lambda: {"round_id": "SM_9401", "state": "landing"})
    else:
        _code_marker("SM_9401", item=9401, kind=source)

    assert 9401 in B.items_with_unfinished_rounds(S.LEDGER_PATH), \
        f"a {source} marker naming the item left it releasable"
    assert 9401 in B.items_being_gated_or_landed(S.LEDGER_PATH), \
        f"ready_confirmed would have offered a second round over its own {source}"

    # The release edge, in the same fixture: the hold is the marker, not the row.
    monkeypatch.setattr(S, "read_current", lambda: None)
    S.clear_gate_marker("SM_9401")
    S.clear_land_marker("SM_9401")
    assert 9401 not in B.items_with_unfinished_rounds(S.LEDGER_PATH)
    assert 9401 not in B.items_being_gated_or_landed(S.LEDGER_PATH)


def test_a_null_round_id_item_with_a_live_vault_land_marker_is_held_by_both_guards(
        isolated, monkeypatch, tmp_path):
    """#4610 clause 2: the vault half, which is 95 of the 104 rows and needs no
    `run_spec.yaml` join at all — `state.write_vault_land_marker` has been keyed
    by item since #4583, and neither guard was reading it.

    No code gate or land marker exists in this fixture: the vault marker alone
    has to carry it, which is the whole reason the shared helper asks the
    item-keyed marker directly instead of only walking round directories.
    """
    rounds = _scratch_round_store(monkeypatch, tmp_path)
    write_item(isolated, 9402)
    _null_round_row(9402)
    S.write_vault_land_marker(item_id=9402, paths=["backlog/9402-a-thing.md"])
    assert not list(rounds.glob("*/land.running")) and not list(rounds.glob("*/gate.running")), \
        "this node is about the vault marker alone"
    assert S.vault_land_in_progress(item_id=9402) is not None, "the marker is not live"

    assert 9402 in B.items_with_unfinished_rounds(S.LEDGER_PATH), \
        "a vault item mid-landing is invisible to retriage's only liveness filter"
    assert 9402 in B.items_being_gated_or_landed(S.LEDGER_PATH)

    S.clear_vault_land_marker(item_id=9402)
    assert 9402 not in B.items_with_unfinished_rounds(S.LEDGER_PATH)
    assert 9402 not in B.items_being_gated_or_landed(S.LEDGER_PATH)


def test_a_marker_bound_to_another_item_or_to_a_dead_pid_holds_nothing(
        isolated, monkeypatch, tmp_path):
    """#4610 clause 3 — the bound that keeps a null-rid item from being frozen by
    somebody else's round, or by a marker nobody owns.

    Two shapes that must both release: a live marker whose `run_spec.yaml` binds
    a DIFFERENT item, and a marker naming this item whose pid is gone (the
    leftover `gate.running`/`land.running` files #3926 leaves on disk on
    purpose). The positive control at the end changes only the binding, so a
    broken scan cannot pass this node by finding nothing.
    """
    _scratch_round_store(monkeypatch, tmp_path)
    write_item(isolated, 9403)
    _null_round_row(9403)

    _code_marker("SM_OTHER", item=9404)            # another item's live landing
    assert 9403 not in B.items_with_unfinished_rounds(S.LEDGER_PATH)
    assert 9403 not in B.items_being_gated_or_landed(S.LEDGER_PATH)

    S.clear_land_marker("SM_OTHER")
    _code_marker("SM_STALE", item=9403, pid=_dead_pid())   # its own marker, dead owner
    assert 9403 not in B.items_with_unfinished_rounds(S.LEDGER_PATH), \
        "a dead pid is a leftover, not a landing"
    assert 9403 not in B.items_being_gated_or_landed(S.LEDGER_PATH)

    _code_marker("SM_MINE", item=9403)             # only the binding changed
    assert 9403 in B.items_with_unfinished_rounds(S.LEDGER_PATH), \
        "the positive control: the scan works, so the two releases above are the bindings"
    assert 9403 in B.items_being_gated_or_landed(S.LEDGER_PATH)


def test_a_null_round_id_item_with_nothing_live_is_released_and_still_re_triaged(
        isolated, monkeypatch, tmp_path):
    """#4610 clause 4 — the release edge, which is the reason this is a hold and
    not a freeze. 101 of the 104 null-rid rows are ordinary completed turns that
    opened no round the guards could reach (a vault land that has since
    finished, a turn whose round-start row is missing), and each of them is still
    owed its re-triage: `retriage_spent_items` must write its mark exactly as it
    did before the hold existed.
    """
    _scratch_round_store(monkeypatch, tmp_path)
    write_item(isolated, 9405)
    _null_round_row(9405)

    assert 9405 not in B.items_with_unfinished_rounds(S.LEDGER_PATH), \
        "a round-less finished row froze an item that has nothing running"
    assert 9405 not in B.items_being_gated_or_landed(S.LEDGER_PATH)
    assert B.implement_outcomes(S.LEDGER_PATH)[9405][0] == "spent"

    out = B.retriage_spent_items(S.LEDGER_PATH)
    assert [r["item_id"] for r in out] == [9405], "the re-triage itself was withheld"
    mark = [e for e in S.read_events(path=S.LEDGER_PATH)
            if e.get("event") == "backlog_retriage"][-1]
    assert mark["item_id"] == 9405 and not mark.get("round_id"), \
        "the mark a round-less item gets carries no round"



# ---------------------------------------------------------------------------
# #4804 clause 4 — a triage re-open onto a spent-and-parked item must outlive the pass
# ---------------------------------------------------------------------------

def test_a_re_opened_triage_target_survives_the_status_pass(isolated):
    """A triage verdict routes a surviving finding onto an item the loop had parked
    `draft` because its one unattended attempt was spent. A bare status write is walked
    back on the next poll: `desired_statuses` re-derives the spend from the ledger, not
    from the file. So the re-open must be the one that books a `backlog_implement`
    `phase: reopened` row — the same writer owed-check uses — because that row, after
    the spend, is what the pass reads as `offered again` instead of `draft`."""
    from workers.sources import autotriage as AT

    p = write_item(isolated, 9, days_old=300, name="Draft owner")
    _spent_after_review(9)
    B.reconcile_statuses(S.LEDGER_PATH, None)
    assert _fm(p).get("status") == "draft", "the pass parked the spent item"
    assert B.desired_statuses(S.LEDGER_PATH).get(9, ("draft",))[0] == "draft", \
        "the fixture must reproduce the parked state the re-open has to beat"

    assert AT.reopen_for_routed_findings([9], triaged_id=4804) == {
        "reopened": [9], "reopen_refused": []}
    assert _fm(p).get("status") == "up_next"
    rows = [json.loads(l) for l in S.LEDGER_PATH.read_text(encoding="utf-8").splitlines() if l]
    assert [r for r in rows if r.get("event") == "backlog_implement"
            and r.get("item_id") == 9 and r.get("phase") == "reopened"], \
        "the re-open has to be the ledger-backed one, or the next pass unmakes it"
    want = B.desired_statuses(S.LEDGER_PATH).get(9)
    assert want[0] == "up_next", f"the pass still wants it parked: {want}"

    B.reconcile_statuses(S.LEDGER_PATH, None)
    assert _fm(p).get("status") == "up_next", \
        "the finding the verdict routed here is off the board again"
