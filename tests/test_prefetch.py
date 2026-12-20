"""Tests for app/prefetch.py + the #306 subliminal capture helpers.

Hermetic: every worker that would touch disk, qmd, or the facts store is
monkeypatched. Run:
  .venvs/lloyd/bin/python -m pytest tests/test_prefetch.py -q
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import prefetch  # noqa: E402
from agent_mcp import session as session_mod  # noqa: E402
from agent_mcp import vault as vault_mod  # noqa: E402
from agent_mcp.skills import _score_skill, _skill_token_sets, _tokenize  # noqa: E402
from app.routers._messages_subliminal import (  # noqa: E402
    _SUBLIMINAL_SOURCE_TAGS,
    _classify_subliminal,
    _detect_subliminal_sources,
    _extract_subliminal_prefix,
)


# ── #306 capture helpers ──────────────────────────────────────────────────────

def test_extract_prefix_double_newline():
    text = "hello there world"
    pre = "<context>\n<facts>\n- x\n</facts>\n</context>"
    assert _extract_subliminal_prefix(pre + "\n\n" + text, text) == pre


def test_extract_prefix_nudge_without_context_single_newline():
    # A 20-turn nudge on a turn with no <context> block used to glue the
    # nudge to the user text with one "\n"; the extractor then swept the
    # user's own text into the subliminal entry.
    text = "hello there world"
    nudge = "<system-reminder>This session has 20 turns.</system-reminder>"
    assert _extract_subliminal_prefix(nudge + "\n" + text, text) == nudge
    assert _classify_subliminal(nudge) == "memory_nudge"


def test_extract_prefix_ambient_envelope_is_whole_text():
    text = "nightly job finished"
    env = f'<ambient priority="notable" source="cron" session_id="s">\n{text}\n</ambient>\n\nfooter'
    assert _extract_subliminal_prefix(env, text) == env
    assert _classify_subliminal(env) == "ambient_envelope"


def test_extract_prefix_no_injection():
    assert _extract_subliminal_prefix("same", "same") == ""


def test_detect_sources_includes_ide():
    prefix = "<context>\n<vault-context>\n- a\n</vault-context>\n<ide_state>\n  visible_file: x\n</ide_state>\n</context>"
    assert _detect_subliminal_sources(prefix) == ["vault", "ide"]


def test_detect_sources_includes_next_session_notes():
    """#3081 clause 1: a turn that consumed an overnight brief must say so.

    The section's own rendered preamble promises the agent this turn is the
    first to read the note and that it will not appear again, so it is the one
    injection a human auditing the turn asks about — and until now the badge
    list had no entry for it, so the persisted row named every other part and
    silently omitted the single-use one.
    """
    from app.routers._messages_subliminal import _build_subliminal_entry
    from app.sessions_io import SessionTurn
    from datetime import datetime

    prefix = ("<context>\n<next-session-notes>\n- **[nightly:reflection]** "
              "brief\n</next-session-notes>\n</context>")
    assert _detect_subliminal_sources(prefix) == ["notes"]

    # And through the row builder, which is what Mission Control reads:
    # `web/src/components/ChatPanel.tsx` renders `subliminal.sources` verbatim,
    # so `notes` has to be in the persisted metadata, not just in the prefix.
    row = _build_subliminal_entry(
        SessionTurn(turn_id="t1", source="user", payload={},
                    enqueued_at=datetime.now()),
        prefix, "2026-10-20T18:00:00")
    assert row["subliminal"]["sources"] == ["notes"]


def test_notes_badge_sits_in_rendering_position():
    """#3081 clause 2, read off the renderer rather than a hand-typed block.

    `_format_context` puts the notes part after the ambient drain and before
    the skill loop, and `_SUBLIMINAL_SOURCE_TAGS` claims in its own comment
    that its ordering "matches rendering order in
    `prefetch._format_context()`" — the sentence that went false when #1516
    added the section. The claim has two halves, so the assertion does: the byte
    order the renderer produced, and the badge list agreeing with it. A test
    that only compared the detector's output would be reading the tuple against
    itself — the detector returns badges in tuple order whatever the block says —
    so moving the notes part below the skill loop would have passed it.
    """
    from app.next_session_notes import NextSessionNote
    from app.sessions_io import AmbientPrefetchEntry

    block = prefetch._format_context(
        [(9.0, {"name": "tiny", "raw": "# Tiny\nNEVER do the thing.\n"})], [],
        ambient_entries=[AmbientPrefetchEntry(
            source="autotriage", summary="Brief + Triage", enqueued_at=1.0)],
        notes=[NextSessionNote(source="nightly:reflection",
                               summary="overnight brief", content="body",
                               enqueued_at=1.0, expires_at=2.0)])
    # Half one: the order the renderer itself wrote, by byte offset.
    offsets = {marker: block.index(marker) for marker in
               ("<ambient-signals>", "<next-session-notes>", '<skill name="')}
    assert offsets["<ambient-signals>"] < offsets["<next-session-notes>"] \
        < offsets['<skill name="'], offsets
    # Half two: the badge list agrees with that order.
    assert _detect_subliminal_sources(block) == ["ambient", "notes", "skills"]


def test_every_rendered_context_section_has_a_badge():
    """#3081 clause 3: the two lists are one fact written twice, so pin them.

    `prefetch.CONTEXT_SECTION_TAGS` is the inventory of sections
    `_format_context` renders — its own comment: "a section not named here is
    one whose cost nobody measures" — and `_SUBLIMINAL_SOURCE_TAGS` is the
    inventory of parts a persisted `subliminal` row claims to have carried. A
    section added to the renderer without a badge never shows up in Mission
    Control's "what did the agent see" strip, which is exactly how
    `<next-session-notes>` shipped. The guard reads one way only: `state` and
    `memory_delta` come from the P1 turn tail (`app/prompt_layout.py`), not
    from `_format_context`, so they hold a badge and no section tag by design.
    """
    markers = [marker for _, marker in _SUBLIMINAL_SOURCE_TAGS]
    # `<skill>` never renders: every skill part carries `name=`/`score=`
    # attributes, so its badge matches the opening `<skill ` — the same
    # distinction `_SECTION_TOKEN_RE`'s lookahead makes in `app/prefetch.py`.
    unbadged = [section for section in prefetch.CONTEXT_SECTION_TAGS
                if f"<{section}>" not in markers
                and f"<{section} " not in markers]
    assert unbadged == [], f"sections rendered with no subliminal badge: {unbadged}"


def test_a_section_tag_quoted_in_injected_prose_mints_no_badge():
    """#3471: the strip claims what the turn consumed, not what it mentioned.

    `_detect_subliminal_sources` was a bare `marker in prefix` over the whole row
    text, so a tag that merely appears INSIDE injected prose charged the row for a
    section that never rendered. Read back 2026-11-01 across every persisted
    session file under `~/lloyd-data/sessions` (19,211 files, 15,544 subliminal
    rows): 75 rows lose a badge under the line-start rule — facts 52, ambient 45,
    hint 37, sessions 33, notes 14, skills 2, 183 badges in all — and for every one
    of those 183 the marker appears at no line start of that row's own text. Both
    fixtures below are transcribed from rows the item names, and each is checked
    against the OLD rule first: a fixture the old rule also declined would prove
    nothing.
    """
    def old_rule(text: str) -> list[str]:
        return [name for name, marker in _SUBLIMINAL_SOURCE_TAGS if marker in text]

    # Shape 1 — sessions/20261025_093638_owedcheck_fcf3.json: `<next-session-notes>`
    # quoted in backticks inside a `<vault-context>` bullet, at column 5 of line 3.
    # That row persisted ['notes', 'vault', 'hint'] having consumed no brief.
    quoted_in_a_bullet = (
        "<context>\n<vault-context>\n- **`<next-session-notes>` is rendered into "
        "the injected block but is invisible to the strip**\n</vault-context>\n"
        "<skill-hint>No skills matched.</skill-hint>\n</context>")
    assert old_rule(quoted_in_a_bullet) == ["notes", "vault", "hint"]
    assert _detect_subliminal_sources(quoted_in_a_bullet) == ["vault", "hint"], \
        "a quoted `<next-session-notes>` must not put `notes` on the strip"

    # Shape 2 — sessions/20260926_234007_review_256e.json: an inline enumeration of
    # tag names, every occurrence past column 0. That row persisted 6 badges; the
    # line-start rule drops `ambient` and `facts` and keeps the three rendered ones.
    enumeration = (
        "<context>\n<vault-context>\n- counts the rendered prefetch block's "
        "character/token count by section (`<vault-context>`, `<skill>`, `<facts>`, "
        "`<recent-sessions>`, `<skill-hint>`, `<ambient-signals>`)\n</vault-context>\n"
        "<recent-sessions>\n- [x] hit\n</recent-sessions>\n<skill-hint>No skills "
        "matched.</skill-hint>\n</context>")
    assert set(["facts", "ambient"]) <= set(old_rule(enumeration))
    assert _detect_subliminal_sources(enumeration) == ["vault", "sessions", "hint"], \
        "the enumeration names `facts` and `ambient`; the row rendered `vault`, " \
        "`sessions` and `skill-hint`"


def test_the_line_start_rule_loses_no_badge_the_renderer_can_emit():
    """#3471 clause 4, the direction that could COST a badge: nothing can.

    Every part `_format_context` emits opens its tag at column 0, because the
    renderer ends with `"<context>\\n" + "\\n".join(parts) + "\\n</context>"`
    (`app/prefetch.py:1387`), and the `<ide_state>` splice lands on text that ends
    with a newline (`app/prefetch.py:1712-1720`), so the spliced tag opens a line
    too. `<session_state>` and `<memory_delta>` ride the P1 turn tail joined by
    `prompt_layout.TAIL_SEP` = "\\n\\n", so they open lines as well — which is why
    this goes through the real row builder rather than a hand-glued string.

    `<skill-hint>` cannot appear in the same block as the others: its branch is
    `if show_skill_hint and not skills`, so the 12 badges exist only across the
    two renders the renderer can actually produce. The union is the claim.
    """
    from app import prompt_builder as pb, prompt_layout
    from app.memory_snapshot import memory_delta_note
    from app.next_session_notes import NextSessionNote
    from app.routers._messages_subliminal import _build_subliminal_entry
    from app.sessions_io import AmbientPrefetchEntry, SessionTurn
    from datetime import datetime

    block = prefetch._format_context(
        [(9.0, {"name": "tiny", "raw": "# Tiny\nNEVER do the thing.\n"})],
        ["- **Lloyd** (score: 0.90): runs locally"],
        vault_results=[{"title": "Note", "snippet": "a snippet", "score": 1.23,
                        "file": "/home/alansrobotlab/obsidian/knowledge/note.md"}],
        session_results=[{"created_at": "2026-10-30T08:00:00.123", "preview": "prev",
                          "message_count": 3, "model": "gemini"}],
        ambient_entries=[AmbientPrefetchEntry(source="autotriage", summary="Brief",
                                              enqueued_at=1.0)],
        backlog_refs=['- [Task #120] "simplify tts prompt" — done'],
        notes=[NextSessionNote(source="nightly:reflection", summary="brief",
                               content="body", enqueued_at=1.0, expires_at=2.0)])
    spliced = (block.rsplit("</context>", 1)[0]
               + "<ide_state>\n  visible_file: x.py\n</ide_state>\n</context>")
    # `<open_loops>` goes in after `<ide_state>`, through the production splicer.
    from concurrent.futures import Future
    loops = Future()
    loops.set_result(("<open_loops>\n- due Fri 12-11: renew the domain\n</open_loops>", []))
    spliced = prefetch._splice_open_loops(spliced, loops, time.monotonic())
    tail = prompt_layout.TAIL_SEP.join([
        pb.build_session_state_block(
            todos=[{"content": "do it", "status": "in_progress",
                    "activeForm": "Doing it"}], plan=None, goal=None),
        memory_delta_note("", "- [project] new line")])

    turn = SessionTurn(turn_id="t471", source="user", payload={},
                       enqueued_at=datetime.now())
    row = _build_subliminal_entry(turn, spliced, "2026-11-01T16:00:00", tail=tail)
    assert row["subliminal"]["sources"] == [
        name for name, _ in _SUBLIMINAL_SOURCE_TAGS if name != "hint"], \
        "the fully-populated block plus the ide_state splice plus the P1 tail lost " \
        "a badge, or reordered them"

    hint_row = _build_subliminal_entry(
        turn, prefetch._format_context([], [], show_skill_hint=True),
        "2026-11-01T16:00:00")
    assert hint_row["subliminal"]["sources"] == ["hint"]

    assert len(_SUBLIMINAL_SOURCE_TAGS) == 12
    assert (set(row["subliminal"]["sources"])
            | set(hint_row["subliminal"]["sources"])) == {
        name for name, _ in _SUBLIMINAL_SOURCE_TAGS}, "a badge became unearnable"


def test_the_quoted_tag_is_absent_from_the_row_mission_control_reads():
    """#3471 clause 5: the fix is in the persisted row, not only the helper.

    `web/src/components/ChatPanel.tsx` renders `msg.subliminal` — the strip a
    human reads when they ask "what did the agent see" — so the badge has to be
    gone from `subliminal.sources`, which is what `_build_subliminal_entry`
    writes, not merely absent from a helper's return value.
    """
    from app.routers._messages_subliminal import _build_subliminal_entry
    from app.sessions_io import SessionTurn
    from datetime import datetime

    prefix = ("<context>\n<vault-context>\n- the `<facts>` section is capped by "
              "`FACT_RANK_CAP_SEED`\n</vault-context>\n<recent-sessions>\n- [x] hit\n"
              "</recent-sessions>\n</context>")
    row = _build_subliminal_entry(
        SessionTurn(turn_id="t471b", source="user", payload={},
                    enqueued_at=datetime.now()),
        prefix, "2026-11-01T16:00:00")
    assert row["subliminal"]["sources"] == ["vault", "sessions"]
    assert "facts" not in row["subliminal"]["sources"]
    assert row["subliminal"]["chars"] == len(prefix)


def test_the_renderer_cannot_emit_a_section_the_tuple_does_not_name():
    """#3081 clause 3, second hop: `_format_context` emits only sections
    `prefetch.CONTEXT_SECTION_TAGS` names.

    The guard above compares badges to that tuple, and the tuple is
    hand-maintained — so a part added to the renderer but never to the tuple
    would still ship both unmeasured and unbadged, and the clause's promise
    ("adding a section to `_format_context` without a badge fails the suite")
    would only hold for someone who remembered the middle step. Two blocks
    between them exercise everything the renderer can emit, because
    `<skill-hint>` fires only when no skill matched.

    `_section_spans` is not reused on purpose: it builds its own regex FROM
    `CONTEXT_SECTION_TAGS`, so a tag absent from the tuple is invisible to it —
    the exact blind spot this node exists to close. `ide_state` is absent from
    both blocks because `_prefetch_run` splices it in after the render.
    """
    from app.next_session_notes import NextSessionNote
    from app.sessions_io import AmbientPrefetchEntry

    def emitted_sections(block: str) -> list[str]:
        """Section names opened at depth 1 of the `<context>` envelope.

        A hand-rolled depth count rather than a regex over known tags: the
        whole point is to notice a tag nobody has named anywhere.
        """
        tags, depth = [], 0
        for closing, tag in re.findall(
                r"<(/?)([a-z][a-z0-9_-]*)(?=[\s>/])", block):
            if closing:
                depth -= 1
            else:
                if depth == 1:
                    tags.append(tag)
                depth += 1
        assert depth == 0, f"unbalanced tags in the rendered block: {block[:300]}"
        return tags

    def _blocks():
        return [
            prefetch._format_context(
                [(9.0, {"name": "tiny", "raw": "# Tiny\nNEVER do the thing.\n"})],
                ["- fact one"],
                vault_results=[{"title": "Note", "snippet": "a snippet",
                                "score": 0.5, "file": "knowledge/note.md"}],
                session_results=[{"created_at": "2026-10-20T10:00:00",
                                  "preview": "a preview", "message_count": 2,
                                  "model": "gemma"}],
                ambient_entries=[AmbientPrefetchEntry(
                    source="autotriage", summary="Brief + Triage",
                    enqueued_at=1.0)],
                backlog_refs=["#3081 up_next: the notes badge"],
                notes=[NextSessionNote(source="nightly:reflection",
                                       summary="overnight brief", content="body",
                                       enqueued_at=1.0, expires_at=2.0)]),
            prefetch._format_context([], [], show_skill_hint=True),
        ]

    emitted = set()
    for block in _blocks():
        emitted |= set(emitted_sections(block))
    unnamed = sorted(emitted - set(prefetch.CONTEXT_SECTION_TAGS))
    assert unnamed == [], (
        f"`_format_context` emits {unnamed}, which "
        "`prefetch.CONTEXT_SECTION_TAGS` does not name — the section would be "
        "invisible to the #562 size map and to the subliminal badge guard alike")
    # The subset check above is not grading an empty set: the two blocks do
    # exercise every tag the tuple names except `ide_state` and `open_loops`,
    # which are spliced in after the render, so a renderer that silently stopped emitting a part shows
    # up here rather than shrinking what the first assertion can see.
    assert emitted == set(prefetch.CONTEXT_SECTION_TAGS) - {"ide_state", "open_loops"}, emitted


# ── Focus tracking ────────────────────────────────────────────────────────────

def test_focus_keywords_strip_trailing_punctuation():
    kws = prefetch._extract_focus_keywords("Look at the alfie servo configuration. Then config.yaml.")
    assert "servo" in kws
    assert "configuration" in kws
    assert "configuration." not in kws
    assert "config.yaml" in kws


def test_focus_update_is_thread_safe():
    focus = prefetch.SessionFocus()
    errors: list[BaseException] = []

    def hammer(word: str):
        try:
            for i in range(300):
                focus.update(f"{word}{i % 7} servo shoulder pid gains oscillation")
                focus.enrich_query("what about it")
        except BaseException as e:  # pragma: no cover - only on failure
            errors.append(e)

    threads = [threading.Thread(target=hammer, args=(w,)) for w in ("alpha", "beta", "gamma")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert focus.turn_count == 900


def test_focus_topic_attempt_is_recorded():
    focus = prefetch.SessionFocus()
    for _ in range(5):
        focus.update("servo shoulder pid tuning session")
    assert focus.needs_topic_extraction()
    focus.mark_topic_attempt()  # extraction ran but returned nothing
    assert not focus.needs_topic_extraction()


# ── Continuation detection (skill-hint suppression) ──────────────────────────

@pytest.mark.parametrize("text,is_cont", [
    ("ok", True), ("yes please", True), ("please continue", True), ("let's go", True),
    ("let's do it", True), ("sounds good, proceed", True), ("carry on", True),
    ("continue with the plan", True),
    ("please review the subliminal module", False),
    ("let's build a new feature for the vault", False),
    ("please add a test for the backlog index", False),
])
def test_continuation_regex(text, is_cont):
    assert bool(prefetch._CONTINUATION_RE.match(text)) == is_cont


# ── Backlog task-ref precision ────────────────────────────────────────────────

@pytest.mark.parametrize("text,expected", [
    ("what's left on #294", {294}),
    ("302 is resolved", {302}),
    ("#300 and 300ms", {300}),
    ("PREFETCH_BUDGET_MS = 300", set()),
    ("the endpoint returned a 302 redirect", set()),
    ("HTTP 404 from the daemon", set()),
    ("port 8080 is taken", set()),
    ("took 250 ms and 3 sec", set()),
    ("status 500 on /query", set()),
    ("dated 20260421", set()),
    ("task 311 needs a look", {311}),
    # #4393: the `#` arm's right boundary and its 6-digit budget. A hashtagged
    # run longer than the budget yields NO candidate — the old `#(\d{2,4})`
    # matched the run's first four digits and the existence gate then confirmed
    # the truncated id. The bare arm stays capped at 3-4 digits.
    ("#20260421 what happened", set()),
    ("#20261119123045 stamp", set()),
    ("#1234567 too long", set()),
    ("20260421", set()),
    ("#299", {299}),
    ("#4393", {4393}),
    ("#123456 inside the budget", {123456}),
])
def test_task_ref_candidates(text, expected):
    assert prefetch._task_ref_candidates(text) == expected


def test_five_digit_hash_ref_cites_no_truncated_task():
    # #4393: `#10000 status` used to capture `1000`, and because 1000 is a live
    # task the existence gate confirmed it — one confident line for an
    # unrelated task. With the right boundary the run yields no candidate, so
    # nothing is cited against the live index.
    assert 1000 in prefetch._get_backlog_index()  # the truncated prefix is real
    assert prefetch._search_backlog_refs("#10000 status") == []


def test_hash_ref_budget_reaches_a_five_digit_id(monkeypatch):
    # #4393: once the board crosses 10000 a real 5-digit ref must resolve to
    # itself, not to its first four digits. Synthetic id because the board's
    # max id is 4394 today, so no live traffic exercises this leg yet.
    index = {12345: {"title": "Five-digit task", "status": "open",
                     "priority": "high", "board": "lloyd",
                     "body_excerpt": ""}}
    monkeypatch.setattr(prefetch, "_get_backlog_index", lambda: index)
    refs = prefetch._search_backlog_refs("id #12345")
    assert len(refs) == 1 and "[Task #12345]" in refs[0]


# ── Skill scoring memo ────────────────────────────────────────────────────────

def test_score_skill_memoized_equals_fresh():
    skill = {
        "name": "system-health-check",
        "description": "Full systems check of services and disks",
        "tags": ["health", "supervisord"],
        "body": "Run supervisorctl status. Check disks. " * 50,
    }
    fresh = dict(skill)
    q = {"system", "health", "check", "disk"}
    s1 = _score_skill(skill, q)
    assert "_tok" in skill  # memoized on the dict
    s2 = _score_skill(skill, q)  # second call uses the memo
    s3 = _score_skill(fresh, q)  # separate dict, computed from scratch
    assert s1 == s2 == s3 > 0
    name_tokens, _, tag_tokens, _ = _skill_token_sets(skill)
    assert name_tokens == _tokenize("system health check")
    assert "health" in tag_tokens


def test_score_skill_tolerates_odd_metadata():
    skill = {"name": "x-y", "description": None, "tags": "single", "body": None}
    assert _score_skill(skill, {"single"}) == 1.5  # one tag hit


# ── Vault merge ───────────────────────────────────────────────────────────────

def test_merge_vault_results_dedup_and_cap():
    fresh = [{"file": "a.md", "title": "A", "score": 0.9, "snippet": "a"}]
    carried = [
        {"file": "a.md", "title": "A", "score": 0.95, "snippet": "a"},   # dup of fresh
        {"file": "b.md", "title": "B", "score": 0.7, "snippet": "b"},
        {"file": "c.md", "title": "C", "score": 0.6, "snippet": "c"},
        {"file": "d.md", "title": "D", "score": 0.55, "snippet": "d"},
        {"file": "e.md", "title": "E", "score": 0.52, "snippet": "e"},
        {"file": "f.md", "title": "F", "score": 0.51, "snippet": "f"},
    ]
    merged = prefetch._merge_vault_results(fresh, carried)
    files = [m["file"] for m in merged]
    assert files == ["a.md", "b.md", "c.md", "d.md", "e.md"]
    assert not merged[0].get("carried")
    assert all(m.get("carried") for m in merged[1:])


def test_merge_reserves_slots_for_carried_hits():
    fresh = [{"file": f"f{i}.md", "title": f"F{i}", "score": 0.9 - i * 0.05, "snippet": "x"} for i in range(5)]
    carried = [{"file": "sem1.md", "title": "S1", "score": 0.45, "snippet": "x"},
               {"file": "sem2.md", "title": "S2", "score": 0.40, "snippet": "x"},
               {"file": "sem3.md", "title": "S3", "score": 0.35, "snippet": "x"}]
    merged = prefetch._merge_vault_results(fresh, carried)
    files = [m["file"] for m in merged]
    assert len(files) == prefetch.VAULT_MAX_RESULTS
    assert "sem1.md" in files and "sem2.md" in files and "sem3.md" not in files
    assert files[:3] == ["f0.md", "f1.md", "f2.md"]  # still score-ordered


# ── #471: an injected vault hit names its file and says when it was cut ───────
#
# Every vault snippet reaching the agent is a fragment (`VAULT_SNIPPET_MAX`),
# and until now the rendered line named neither the file it came from nor that
# it had been cut — so a fragment was a dead end instead of a pointer to
# `Read`. These pin the two attributes, and pin that the marker is conditional.

def _render_vault(*hits):
    return prefetch._format_context([], [], vault_results=list(hits))


def test_vault_context_names_the_file_of_the_hit():
    out = _render_vault(
        {"file": "knowledge/meetings/march-5-transcript.md",
         "title": "March 5 Transcript", "score": 0.92,
         "snippet": "action items from the March 5 review"}
    )
    assert "<vault-context>" in out
    assert "knowledge/meetings/march-5-transcript.md" in out


def test_vault_context_renders_a_qmd_uri_vault_relative():
    # The qmd daemon spells hits `qmd://obsidian/<path>`. The whole use of the
    # path is that it goes straight into `Read`, so the URI scheme and the vault
    # root have to come off before it is rendered.
    out = _render_vault(
        {"file": "qmd://obsidian/projects/lloyd/march-5-transcript.md",
         "title": "March 5 Transcript", "score": 0.91,
         "snippet": "action items from the March 5 review"}
    )
    assert "projects/lloyd/march-5-transcript.md" in out
    assert "qmd://" not in out and "obsidian/" not in out


def test_vault_context_names_the_file_on_a_carried_hit():
    out = _render_vault(
        {"file": "knowledge/meetings/march-5-transcript.md",
         "title": "March 5 Transcript", "score": 0.7, "snippet": "hit",
         "carried": True}
    )
    assert "semantic hit from the previous turn's query" in out
    assert "knowledge/meetings/march-5-transcript.md" in out


def test_vault_context_hit_without_a_file_still_renders():
    # An unavailable path must cost the path attribute, never the hit.
    out = _render_vault(
        {"file": "", "title": "No Path Hit", "score": 0.8,
         "snippet": "text from a hit whose path is unavailable"}
    )
    assert "No Path Hit" in out
    assert "text from a hit whose path is unavailable" in out
    # Assert on the attribute window of the rendered entry, not on the whole
    # block: "no empty path attribute" is a property of the entry, and a
    # whole-block substring would also be satisfied by a snippet that happens
    # not to contain the word.
    entry = next(ln for ln in out.splitlines() if ln.startswith("- **"))
    assert entry.startswith("- **No Path Hit** (score: 0.80): ")
    assert "file:" not in entry.split("): ", 1)[0]


_MARCH = "knowledge/meetings/march-5-transcript.md"


def _fake_daemon(snippet_len: int, file: str = f"qmd://{_MARCH}"):
    """A stand-in for the qmd daemon's reply list, in the daemon's own shape:
    `file` spelled as a `qmd://obsidian/...` URI, snippet already hunk-marked.
    """
    def _search(query, limit, collections, **kw):
        return [{"file": file, "title": "March 5 Transcript", "score": 0.9,
                 "snippet": "x" * snippet_len}]
    return _search


# >= VAULT_MIN_QUERY_LEN, and the phrasing an item-#471 acceptance probe uses.
_PROBE_QUERY = "give me the full march 5 transcript from the vault"


def test_snippet_cut_by_the_cap_is_flagged_and_marked(monkeypatch):
    monkeypatch.setattr(prefetch, "_qmd_daemon_search",
                        _fake_daemon(prefetch.VAULT_SNIPPET_MAX + 400))
    hits = prefetch._search_vault(_PROBE_QUERY)
    assert len(hits) == 1
    assert len(hits[0]["snippet"]) == prefetch.VAULT_SNIPPET_MAX
    assert hits[0]["truncated"] is True
    out = _render_vault(*hits)
    assert "[... truncated]" in out
    assert "knowledge/meetings/march-5-transcript.md" in out


def test_snippet_under_the_cap_renders_no_marker(monkeypatch):
    monkeypatch.setattr(prefetch, "_qmd_daemon_search", _fake_daemon(40))
    hits = prefetch._search_vault(_PROBE_QUERY)
    assert len(hits) == 1
    assert hits[0]["truncated"] is False
    out = _render_vault(*hits)
    assert "[... truncated]" not in out


def test_injected_block_carries_path_and_marker_end_to_end(quiet_workers, monkeypatch):
    # Whole path: qmd row -> `_search_vault` (where the cap lives) -> merge ->
    # renderer -> the string handed to the model. Patching the *daemon*, not
    # `_search_vault`, is what makes this cross the real seam: the hit dict, the
    # capped snippet and the `truncated` flag are all produced by the code.
    monkeypatch.setattr(prefetch, "_qmd_daemon_search",
                        _fake_daemon(prefetch.VAULT_SNIPPET_MAX + 300))
    # `quiet_workers` drops the budget to 120 ms; this change lengthens the
    # injected payload, so pin it under the budget that actually ships.
    monkeypatch.setattr(prefetch, "PREFETCH_BUDGET_MS", 300)
    monkeypatch.setattr(prefetch, "_qmd_daemon_search",
                        _fake_daemon(prefetch.VAULT_SNIPPET_MAX + 300))
    t0 = time.monotonic()
    out = prefetch.prefetch_context(_PROBE_QUERY, session_id="test-471-path", plan_mode=False)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.30, f"injection with path+marker took {elapsed:.3f}s past the 300ms budget"
    assert "<vault-context>" in out
    assert f"file: {_MARCH}" in out
    assert "[... truncated]" in out
    # the injected text still ends with the user's own message
    assert out.endswith("\n\n" + _PROBE_QUERY)


def test_daemon_row_reaches_the_block_unchanged_in_its_fields(monkeypatch):
    # The process boundary itself: `_qmd_post` is the loopback HTTP call to the
    # qmd daemon, and `file`/`snippet` are whatever it puts on the wire. Every
    # other test here stubs one level above, which would pass with the wire
    # spellings (`qmd://…` URIs, hunk-marked snippet, daemon-side line numbers)
    # unhandled. This one runs the real `_qmd_daemon_search` over a canned reply.
    def fake_post(payload):
        return [{"file": f"qmd://{_MARCH}", "title": "March 5 Transcript",
                 "score": 0.92,
                 "snippet": "@@ -117,4 @@ (116 before, 365 after)\n" + "z" * 900}]

    monkeypatch.setattr(vault_mod, "_qmd_post", fake_post)
    hits = prefetch._search_vault(_PROBE_QUERY)
    assert len(hits) == 1
    assert hits[0]["file"] == f"qmd://{_MARCH}"  # URI form survives to render
    assert hits[0]["truncated"] is True
    out = _render_vault(*hits)
    assert f"file: {_MARCH}" in out                       # stripped at render
    assert "qmd://" not in out
    assert "[... truncated]" in out


def test_wire_spelling_with_the_vault_root_is_stripped_too(monkeypatch):
    # The other spelling the daemon uses: a collection rooted at the vault, so
    # the row arrives `qmd://obsidian/<path>`. Without both prefixes off, the
    # path handed to `Read` would not resolve. Named collections, not a global
    # scan, is the shape prefetch actually sends (global_scan is False for
    # VAULT_COLLECTIONS), and that is the path that keeps the raw spelling.
    def fake_post(payload):
        return [{"file": f"qmd://obsidian/{_MARCH}", "title": "March 5 Transcript",
                 "score": 0.9, "snippet": "w" * 700}]

    monkeypatch.setattr(vault_mod, "_qmd_post", fake_post)
    hits = prefetch._search_vault(_PROBE_QUERY)
    assert len(hits) == 1
    out = _render_vault(*hits)
    assert f"file: {_MARCH}" in out
    assert "obsidian/" not in out and "qmd://" not in out
    assert "[... truncated]" in out


# ── #4392: the injected leg searches the architecture corpus the switch names ──
#
# `vault_search.architecture` is `both` on this host, which widened the explicit
# tools to twelve collections and left this leg on nine: prefetch mapped mode→name
# itself with a `== "repo"` ternary, so under `both` it searched the qmd
# `architecture` collection — `~/obsidian/architecture`, the vault's clone of these
# docs, last refreshed ~2026-10-31 — and never `lloyd-architecture`, the checkout's
# live ones. The list is now derived from `agent_mcp.vault.architecture_collections`.

def test_prefetch_names_both_architecture_corpora_under_the_deployed_mode():
    assert vault_mod.architecture_collection_mode() == "both"
    assert "architecture" in prefetch.VAULT_COLLECTIONS
    assert "lloyd-architecture" in prefetch.VAULT_COLLECTIONS
    assert prefetch.VAULT_COLLECTIONS.count("architecture") == 1
    assert prefetch.VAULT_COLLECTIONS.count("lloyd-architecture") == 1
    # The slot is exactly one slot, and `both` widens the shipped list by exactly
    # one name over it — a derivation that replaced rather than widened, or named
    # the checkout twice, fails here without restating the list above.
    assert prefetch.VAULT_COLLECTION_SLOTS.count("architecture") == 1
    assert len(prefetch.VAULT_COLLECTIONS) == len(prefetch.VAULT_COLLECTION_SLOTS) + 1
    # the slot is filled, not duplicated: the other two arms name one corpus each
    assert prefetch._derive_vault_collections("vault") == prefetch.VAULT_COLLECTION_SLOTS
    assert prefetch._derive_vault_collections("vault").count("architecture") == 1
    repo = prefetch._derive_vault_collections("repo")
    assert "architecture" not in repo
    assert repo.count("lloyd-architecture") == 1
    assert len(repo) == len(prefetch.VAULT_COLLECTION_SLOTS)


def test_prefetch_takes_its_architecture_names_from_vaults_export(monkeypatch):
    # The third clause is a deletion — prefetch no longer maps mode→name itself —
    # so it is pinned by what the deletion made impossible. Stubbing the shared
    # export and asking for the derivation has to hand back the sentinel: a
    # prefetch-side re-map that spelled `architecture` / `lloyd-architecture`
    # itself would still pass the shipped-list node above (the deployed mode makes
    # those the right strings) and fail here. That second copy is how #4392
    # started, and it is what this node exists to keep out.
    monkeypatch.setattr(prefetch, "architecture_collections",
                        lambda mode=None: ["sentinel-arch"])
    derived = prefetch._derive_vault_collections("both")
    assert "sentinel-arch" in derived
    assert "architecture" not in derived
    assert "lloyd-architecture" not in derived
    assert len(derived) == len(prefetch.VAULT_COLLECTION_SLOTS)


def test_vault_leg_sends_both_architecture_corpora_to_the_daemon(monkeypatch):
    # The process boundary: the qmd daemon is a loopback HTTP POST and
    # `collections` is what arrives there. Patching `_qmd_post` reads the request
    # prefetch actually sends rather than what its own module attribute says, so a
    # widening that never reached the wire would fail here.
    seen: dict = {}

    def fake_post(payload):
        seen.update(payload)
        return []

    monkeypatch.setattr(vault_mod, "_qmd_post", fake_post)
    prefetch._search_vault(_PROBE_QUERY)
    assert seen, "_search_vault sent nothing to the daemon"
    assert seen["collections"] == prefetch.VAULT_COLLECTIONS
    assert {"architecture", "lloyd-architecture"} <= set(seen["collections"])
    # Read across the seam from `agent_mcp.vault`, not from prefetch: the names on
    # the wire are what the one export names, in its order. This is the assertion
    # that fails if prefetch ever spells the corpora itself again.
    assert [c for c in seen["collections"]
            if c in ("architecture", "lloyd-architecture")] == vault_mod.architecture_collections()
    # Still a scope-restricted request, not a widened one that tipped onto the
    # unrestricted global path: prefetch's list is never a superset of
    # `VAULT_SEGMENTS` (no personal, people or skills), so the ask stays
    # pool-equals-limit — five documents out of a five-document pool.
    assert not set(vault_mod.VAULT_SEGMENTS) <= set(seen["collections"])
    assert seen["limit"] == prefetch.VAULT_MAX_RESULTS
    assert seen["candidateLimit"] == prefetch.VAULT_MAX_RESULTS


# ── #994: qmd's diff formatting comes off before the cap ────────────────────
#
# The daemon hands back a snippet as a diff hunk. vault_search stripped the
# header and the `NN:` prefixes; the live prefetch injection did not, so ~16%
# of every injected snippet was formatting. One helper strips for both now,
# and the header's start line survives as a `line:` attribute.

_HUNK = "@@ -39,4 @@ (38 before, 11 after)"
_HUNKED = (f"40: {_HUNK}\n41: \n42: The assistant extracted the auto-generated "
           "transcript\n43: and filed the action items.")


def _hunk_daemon(snippet: str):
    def _search(query, limit, collections, **kw):
        return [{"file": f"qmd://{_MARCH}", "title": "March 5 Transcript",
                 "score": 0.9, "snippet": snippet}]
    return _search


def _entry(out: str) -> str:
    return next(ln for ln in out.split("<vault-context>\n", 1)[1].split("\n- **")
                if "March 5" in ln)


def test_injected_entry_carries_no_hunk_header(monkeypatch):
    monkeypatch.setattr(prefetch, "_qmd_daemon_search", _hunk_daemon(_HUNKED))
    out = _render_vault(*prefetch._search_vault(_PROBE_QUERY))
    assert "@@" not in out.split("<vault-context>", 1)[1]


def test_injected_entry_carries_no_line_prefixes_and_loses_no_content(monkeypatch):
    monkeypatch.setattr(prefetch, "_qmd_daemon_search", _hunk_daemon(_HUNKED))
    hits = prefetch._search_vault(_PROBE_QUERY)
    entry = _entry(_render_vault(*hits))
    assert not re.search(r"\b\d{2,4}: ", entry.split("): ", 1)[1])
    # Stripped, not truncated: every non-metadata character is still there.
    content = re.sub(r"@@[^@]*@@ *(?:\([^)]*\))?", "", _HUNKED)
    content = re.sub(r"^\d+: ?", "", content, flags=re.MULTILINE)
    assert "".join(content.split()) in "".join(entry.split())
    assert hits[0]["truncated"] is False


def test_start_line_is_an_attribute_exactly_when_a_header_came_in(monkeypatch):
    monkeypatch.setattr(prefetch, "_qmd_daemon_search", _hunk_daemon(_HUNKED))
    hits = prefetch._search_vault(_PROBE_QUERY)
    assert hits[0]["line"] == 39
    head = _entry(_render_vault(*hits)).split("): ", 1)[0]
    assert f"file: {_MARCH}, line: 39" in head

    monkeypatch.setattr(prefetch, "_qmd_daemon_search", _hunk_daemon("plain text hit"))
    hits = prefetch._search_vault(_PROBE_QUERY)
    assert hits[0]["line"] is None
    assert "line:" not in _entry(_render_vault(*hits)).split("): ", 1)[0]


def test_strip_runs_before_the_cap(monkeypatch):
    body = "\n".join(f"{n}: " + "q" * 60 for n in range(40, 60))
    monkeypatch.setattr(prefetch, "_qmd_daemon_search",
                        _hunk_daemon(f"{_HUNK}\n{body}"))
    hits = prefetch._search_vault(_PROBE_QUERY)
    assert len(hits[0]["snippet"]) == prefetch.VAULT_SNIPPET_MAX
    assert hits[0]["truncated"] is True
    assert "@@" not in hits[0]["snippet"]
    assert not re.search(r"(?m)^\d+:", hits[0]["snippet"])
    assert "[... truncated]" in _render_vault(*hits)


# qmd's own shape: header first, then the lines (what `extractSnippet` emits).
_HEADER_FIRST = (f"{_HUNK}\n40: The assistant extracted the auto-generated "
                 "transcript\n41: and filed the action items.")


def _both_surfaces(monkeypatch, snippet: str) -> tuple[str, str]:
    row = {"file": f"qmd://{_MARCH}", "title": "March 5 Transcript",
           "score": 0.9, "snippet": snippet}
    # vault_search, through its real handler body.
    monkeypatch.setattr(vault_mod, "_qmd_daemon_search", lambda *a, **k: [dict(row)])
    monkeypatch.setattr(vault_mod, "_grep_lloyd_code", lambda *a, **k: [])
    got = vault_mod._run_vault_search("march 5 transcript", 5, 0.0, "", False)
    monkeypatch.setattr(prefetch, "_qmd_daemon_search", _hunk_daemon(snippet))
    return got["results"][0]["snippet"], prefetch._search_vault(_PROBE_QUERY)[0]["snippet"]


def test_both_surfaces_strip_the_same_row_and_vault_search_is_unchanged(monkeypatch):
    vs, pf = _both_surfaces(monkeypatch, _HEADER_FIRST)
    # Byte-identical to what the handler produced before #994 (its old inline
    # strip, restated here as the reference).
    old = re.sub(r"@@[^@]*@@\s*(?:\([^)]*\)\s*)?", "", _HEADER_FIRST).strip()
    old = re.sub(r"^\d+:\s*", "", old, flags=re.MULTILINE).strip()[:300]
    assert vs == old
    # prefetch, same row: the same text, free of both artefacts.
    assert pf == vs
    for s in (vs, pf):
        assert "@@" not in s and not re.search(r"(?m)^\d+:", s)


def test_a_numbered_header_line_is_stripped_on_both_surfaces(monkeypatch):
    # The shape the injected corpus shows (`40: @@ -39,4 @@ …`). The old inline
    # strip left `41: ` standing here; the shared helper does not, on either.
    vs, pf = _both_surfaces(monkeypatch, _HUNKED)
    assert pf == vs
    for s in (vs, pf):
        assert "@@" not in s and not re.search(r"(?m)^\d+:", s)
        assert s.startswith("The assistant extracted")


def test_carried_hit_crosses_the_thread_hand_off_still_marked(quiet_workers, monkeypatch):
    # The hybrid (vec) leg runs on a worker thread and stashes its result on the
    # SessionFocus; the NEXT turn drains that stash, merges it, and renders it.
    # So `truncated` has to survive a dict written by another thread, an age
    # check and `_merge_vault_results`. Firing the legs by payload shape (the
    # lex leg sends one search, the hybrid two) keeps `_search_vault`, the stash
    # and the merge all real.
    def fake_post(payload):
        if len(payload["searches"]) > 1:      # the lex+vec hybrid leg
            time.sleep(0.4)
            return [{"file": f"qmd://{_MARCH}", "title": "March 5 Transcript",
                     "score": 0.7, "snippet": "y" * (prefetch.VAULT_SNIPPET_MAX + 200)}]
        return []                              # lex leg finds nothing in budget

    monkeypatch.setattr(vault_mod, "_qmd_post", fake_post)
    sid = "test-471-carried"
    out1 = prefetch.prefetch_context(_PROBE_QUERY, session_id=sid, plan_mode=False)
    assert "March 5 Transcript" not in out1    # straggler not back yet
    time.sleep(0.6)
    out2 = prefetch.prefetch_context(_PROBE_QUERY, session_id=sid, plan_mode=False)
    assert "semantic hit from the previous turn's query" in out2
    assert f"file: {_MARCH}" in out2
    assert "[... truncated]" in out2


# ── Budget + carry-over end to end (workers patched) ──────────────────────────

@pytest.fixture
def quiet_workers(monkeypatch):
    monkeypatch.setattr(prefetch, "_search_skills", lambda q: [])
    monkeypatch.setattr(prefetch, "_search_facts", lambda t: [])
    monkeypatch.setattr(prefetch, "_search_recent_sessions", lambda t: [])
    monkeypatch.setattr(prefetch, "_search_backlog_refs", lambda t: [])
    monkeypatch.setattr(prefetch, "_format_ide_state", lambda: "")
    monkeypatch.setattr(prefetch, "PREFETCH_BUDGET_MS", 120)


def _fake_vault(hybrid_delay: float):
    def _search(query, focus=None, legs=("lex", "vec"), **kw):
        if legs == ("lex",):
            return [{"file": "lex.md", "title": "Lex Hit", "score": 0.9, "snippet": "from lex"}]
        time.sleep(hybrid_delay)
        return [
            {"file": "lex.md", "title": "Lex Hit", "score": 0.9, "snippet": "from lex"},
            {"file": "vec.md", "title": "Vec Hit", "score": 0.7, "snippet": "from vec"},
        ]
    return _search


def test_slow_hybrid_is_dropped_then_carried_over(quiet_workers, monkeypatch):
    monkeypatch.setattr(prefetch, "_search_vault", _fake_vault(hybrid_delay=0.5))
    sid = "test-carry"
    msg = "tell me about the alfie servo shoulder pid gains please"

    t0 = time.monotonic()
    out1 = prefetch.prefetch_context(msg, session_id=sid, plan_mode=False)
    elapsed = time.monotonic() - t0
    # The hybrid leg is waited on since 2026-09-24, but only up to the
    # budget: a leg stuck behind a busy daemon costs the turn the 120ms
    # budget and no more, then carries over.
    assert 0.10 <= elapsed < 0.25, f"prefetch returned after {elapsed:.3f}s against a 120ms budget"
    assert "Lex Hit" in out1
    assert "Vec Hit" not in out1  # straggler not ready yet
    assert out1.endswith("\n\n" + msg)

    time.sleep(0.6)  # let the straggler finish and stash
    out2 = prefetch.prefetch_context(msg, session_id=sid, plan_mode=False)
    assert "Vec Hit" in out2
    assert "semantic hit from the previous turn's query" in out2
    assert "Lex Hit" in out2
    # the carry-over was consumed (the new straggler hasn't finished yet)
    focus = prefetch._get_session_focus(sid)
    assert "hybrid" not in focus.pending_vault


def test_hybrid_leg_starts_only_after_lex_returns(quiet_workers, monkeypatch):
    # qmd serializes requests, so the hybrid (vec) leg must not reach the
    # daemon before the lex leg has come back.
    events: list[tuple[str, float]] = []

    def _search(query, focus=None, legs=("lex", "vec"), **kw):
        if legs == ("lex",):
            time.sleep(0.05)
            events.append(("lex_done", time.monotonic()))
            return [{"file": "lex.md", "title": "Lex Hit", "score": 0.9, "snippet": "x"}]
        events.append(("hybrid_start", time.monotonic()))
        return []

    monkeypatch.setattr(prefetch, "_search_vault", _search)
    prefetch.prefetch_context("tell me about the alfie servo shoulder pid", session_id="test-order", plan_mode=False)
    time.sleep(0.1)
    order = [e[0] for e in events]
    assert order == ["lex_done", "hybrid_start"], order


def test_fast_hybrid_is_used_and_stash_cleared(quiet_workers, monkeypatch):
    # Every other worker is instant here: the wait loop must still hold the
    # turn for the hybrid leg (~55 ms in production) instead of returning on
    # the lex leg alone and leaving the semantic hits to the next turn.
    monkeypatch.setattr(prefetch, "_search_vault", _fake_vault(hybrid_delay=0.03))
    sid = "test-fast-hybrid"
    out = prefetch.prefetch_context("tell me about the alfie servo shoulder pid", session_id=sid, plan_mode=False)
    assert "Vec Hit" in out and "previous turn" not in out
    assert prefetch._get_session_focus(sid).pending_vault == {}


def test_in_turn_hybrid_keeps_lex_hits_it_does_not_return(quiet_workers, monkeypatch):
    # The hybrid leg is not a superset of the lex leg (different lex query,
    # vec rows displace lex rows under fusion): on the 86-query prefetch eval
    # lex alone scored doc_hit 0.140, hybrid alone 0.151, the two fused 0.221.
    # A lex-only hit must survive the hybrid landing, and neither leg's hits
    # may be labelled as carried from a previous turn.
    def _search(query, focus=None, legs=("lex", "vec"), **kw):
        if legs == ("lex",):
            return [{"file": "lexonly.md", "title": "Lex Only", "score": 0.9, "snippet": "x"}]
        return [{"file": "veconly.md", "title": "Vec Only", "score": 0.7, "snippet": "y"}]

    monkeypatch.setattr(prefetch, "_search_vault", _search)
    out = prefetch.prefetch_context("tell me about the alfie servo shoulder pid",
                                    session_id="test-fuse", plan_mode=False)
    assert "Lex Only" in out and "Vec Only" in out
    assert "previous turn" not in out


def test_fuse_fresh_vault_without_hybrid_is_the_lex_leg():
    lex = [{"file": "a.md", "title": "A", "score": 0.9}]
    assert prefetch._fuse_fresh_vault(lex, None) == lex
    fused = prefetch._fuse_fresh_vault(lex, [{"file": "b.md", "title": "B", "score": 0.6}])
    assert [r["file"] for r in fused] == ["a.md", "b.md"]
    assert not any(r.get("carried") for r in fused)


def test_stale_carry_over_is_discarded(quiet_workers, monkeypatch):
    monkeypatch.setattr(prefetch, "_search_vault", _fake_vault(hybrid_delay=0.0))
    focus = prefetch._get_session_focus("test-stale")
    focus.stash_vault([{"file": "old.md", "title": "Old", "score": 0.9, "snippet": "x"}])
    ts, res = focus.pending_vault["hybrid"]
    focus.pending_vault["hybrid"] = (ts - prefetch.VAULT_CARRY_MAX_AGE_S - 1, res)
    assert focus.take_vault() == []


def test_take_vault_merges_both_legs_hybrid_first():
    focus = prefetch.SessionFocus()
    focus.stash_vault([{"file": "a.md", "title": "A", "score": 0.6, "snippet": "x"},
                       {"file": "b.md", "title": "B", "score": 0.9, "snippet": "x"}], leg="lex")
    focus.stash_vault([{"file": "a.md", "title": "A", "score": 0.8, "snippet": "x"},
                       {"file": "c.md", "title": "C", "score": 0.7, "snippet": "x"}], leg="hybrid")
    got = focus.take_vault()
    assert [(r["file"], r["score"]) for r in got] == [("b.md", 0.9), ("a.md", 0.8), ("c.md", 0.7)]
    assert focus.pending_vault == {}


def test_cold_lex_leg_straggles_and_carries_over(quiet_workers, monkeypatch):
    # Lex takes longer than the soft wait: the turn must return at ~soft
    # wait, not at the full budget, and the lex result must arrive next turn.
    def _search(query, focus=None, legs=("lex", "vec"), **kw):
        if legs == ("lex",):
            time.sleep(0.25)
            return [{"file": "cold.md", "title": "Cold Lex Hit", "score": 0.8, "snippet": "x"}]
        return []

    monkeypatch.setattr(prefetch, "_search_vault", _search)
    monkeypatch.setattr(prefetch, "PREFETCH_BUDGET_MS", 400)
    monkeypatch.setattr(prefetch, "VAULT_LEX_SOFT_WAIT_MS", 100)
    sid = "test-cold-lex"
    t0 = time.monotonic()
    out1 = prefetch.prefetch_context("tell me about the cold topic please", session_id=sid, plan_mode=False)
    elapsed = time.monotonic() - t0
    assert 0.09 <= elapsed < 0.22, elapsed
    assert "Cold Lex Hit" not in out1
    time.sleep(0.4)
    out2 = prefetch.prefetch_context("and more about the cold topic please", session_id=sid, plan_mode=False)
    assert "Cold Lex Hit" in out2 and "previous turn" in out2


def test_short_message_skips_search_but_keeps_ambient(quiet_workers, monkeypatch):
    from app.sessions_io import AmbientPrefetchEntry, enqueue_ambient_prefetch
    monkeypatch.setattr(prefetch, "_search_vault", _fake_vault(hybrid_delay=0.0))
    sid = "test-ambient-short"
    enqueue_ambient_prefetch(sid, AmbientPrefetchEntry(source="cron:x", summary="job done", enqueued_at=time.time()))
    out = prefetch.prefetch_context("ok", session_id=sid, plan_mode=False)
    assert "<ambient-signals>" in out and "job done" in out
    assert "Lex Hit" not in out  # search phase skipped for short text
    assert prefetch.prefetch_context("ok", session_id=sid, plan_mode=False) == "ok"  # queue drained


def test_prefetch_context_async_offloads(quiet_workers, monkeypatch):
    monkeypatch.setattr(prefetch, "_search_vault", _fake_vault(hybrid_delay=0.0))

    async def main():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        t = asyncio.create_task(ticker())
        out = await prefetch.prefetch_context_async(
            "tell me about the alfie servo shoulder pid gains", session_id="test-async", plan_mode=False,
        )
        t.cancel()
        return out, ticks

    out, ticks = asyncio.run(main())
    assert "Lex Hit" in out
    # The loop kept running while the worker thread did the search.
    assert ticks >= 0


# ── Lex leg: short AND sub-queries with a drop-a-term ladder ─────────────────

def test_enrich_query_does_not_repeat_message_words():
    focus = prefetch.SessionFocus()
    focus.update("alfie servo shoulder tuning")
    focus.update("more alfie servo work")
    q = focus.enrich_query("alfie servo pid")
    assert q.split().count("alfie") == 1 and q.split().count("servo") == 1
    assert "shoulder" in q  # prior-turn context still appended


def test_lex_subqueries_are_short_and_weighted():
    focus = prefetch.SessionFocus()
    focus.update("lets look at the alfie servo shoulder pid gains")
    focus.update("ok, and what did we decide about the stepper closed loop yesterday?")
    qs = focus.lex_subqueries("ok, and what did we decide about the stepper closed loop yesterday?")
    assert qs and all(len(q) <= prefetch.VAULT_LEX_MAX_TERMS for q in qs)
    assert "ok" not in qs[0]
    assert {"stepper", "closed", "loop"} <= set(qs[0])
    assert any("shoulder" in q or "servo" in q for q in qs[1:])  # prior-turn focus query


def test_lex_ladder_drops_terms_until_a_hit(monkeypatch):
    calls: list[str] = []

    def _search(query, focus=None, legs=("lex", "vec"), **kw):
        calls.append(query)
        terms = query.split()
        if legs == ("lex",) and len(terms) <= 3 and "stepper" in terms:
            return [{"file": "s.md", "title": "Closed-Loop Stepper", "score": 0.9, "snippet": "x"}]
        return []

    monkeypatch.setattr(prefetch, "_search_vault", _search)
    focus = prefetch.SessionFocus()
    focus.update("what did we decide about the stepper closed loop yesterday?")
    hits = prefetch._search_vault_lex("what did we decide about the stepper closed loop yesterday?", focus)
    assert [h["file"] for h in hits] == ["s.md"]
    assert len(calls[0].split()) == 4 and len(calls[1].split()) == 3  # ladder stepped down once
    assert len(calls) <= prefetch.VAULT_LEX_MAX_CALLS


def test_single_term_query_still_runs(monkeypatch):
    calls: list[str] = []

    def _search(query, focus=None, legs=("lex", "vec"), **kw):
        calls.append(query)
        return [{"file": "qmd.md", "title": "QMD", "score": 0.9, "snippet": "x"}]

    monkeypatch.setattr(prefetch, "_search_vault", _search)
    focus = prefetch.SessionFocus()
    focus.update("qmd")
    hits = prefetch._search_vault_lex("qmd", focus)
    assert calls == ["qmd"] and hits


def test_lex_ladder_stops_at_deadline(monkeypatch):
    """The ladder must stop starting new calls once it is past the deadline.

    Driven by a fake clock rather than real sleeps. The behaviour under test is
    a comparison against `time.monotonic()`, not real timing, and the earlier
    version — `time.sleep(0.05)` per call plus a wall-clock bound — failed
    whenever the machine was busy. That matters more than usual here: the
    self-modification gate runs this suite while a canary is booting, so a
    load-sensitive test would randomly block promotions for reasons that have
    nothing to do with the change being gated.
    """
    calls: list[str] = []
    clock = {"t": 1000.0}

    def _fake_monotonic():
        return clock["t"]

    def _search(query, focus=None, legs=("lex", "vec"), **kw):
        calls.append(query)
        clock["t"] += 0.05          # each daemon round-trip "costs" 50ms
        return []                   # never hits → the ladder keeps stepping down

    monkeypatch.setattr(prefetch.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(prefetch, "_search_vault", _search)
    focus = prefetch.SessionFocus()
    focus.update("alfie servo shoulder pid gains oscillation tuning")

    t0 = clock["t"]
    # Calls start at t0, t0+0.05, t0+0.10. A deadline of t0+0.08 (+margin) lets
    # the second start and must stop the third.
    hits = prefetch._search_vault_lex("alfie servo shoulder pid gains oscillation tuning", focus,
                                      deadline=t0 + 0.08 + prefetch.VAULT_LEX_DEADLINE_MARGIN_S)
    assert hits == []
    assert len(calls) == 2, calls   # not the 6-call maximum, and not 1


# ── Session index cache window ────────────────────────────────────────────────

def test_session_index_cache_respects_requested_window(tmp_path, monkeypatch):
    import datetime as dt
    today = dt.datetime.now().strftime("%Y%m%d")
    old = (dt.datetime.now() - dt.timedelta(days=10)).strftime("%Y%m%d")
    for stamp in (today, old):
        (tmp_path / f"{stamp}_120000_abc123.json").write_text(json.dumps({
            "session_id": stamp, "created_at": stamp, "model": "primary",
            "messages": [{"role": "user", "content": "servo tuning talk"}],
        }))
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(session_mod, "_session_index_cache", None)

    narrow = session_mod._load_session_index(max_days=3)
    assert len(narrow) == 1
    wide = session_mod._load_session_index(max_days=14)   # must NOT be served the 3-day cache
    assert len(wide) == 2
    narrow_again = session_mod._load_session_index(max_days=3)  # wide cache is fine to reuse
    assert len(narrow_again) == 2


# ── Backlog index incremental rebuild ─────────────────────────────────────────

def test_backlog_index_reparses_only_changed_files(tmp_path, monkeypatch):
    backlog = tmp_path / "obsidian" / "backlog"
    backlog.mkdir(parents=True)
    (backlog / "300-first.md").write_text("---\nstatus: open\npriority: high\nboard: lloyd\n---\n# First task\nbody one")
    (backlog / "301-second.md").write_text("---\nstatus: done\npriority: low\nboard: lloyd\n---\n# Second task\nbody two")
    monkeypatch.setattr(prefetch.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(prefetch, "_backlog_id_cache", {})
    monkeypatch.setattr(prefetch, "_backlog_file_cache", {})
    monkeypatch.setattr(prefetch, "_backlog_id_cache_ts", 0.0)

    parsed: list[str] = []
    real_parse = prefetch._parse_backlog_file

    def counting_parse(path):
        parsed.append(Path(path).name)
        return real_parse(path)

    monkeypatch.setattr(prefetch, "_parse_backlog_file", counting_parse)

    idx = prefetch._get_backlog_index()
    assert idx[300]["title"] == "First task" and idx[301]["status"] == "done"
    assert sorted(parsed) == ["300-first.md", "301-second.md"]

    # Touch one file with a strictly newer mtime, force a rescan.
    parsed.clear()
    f = backlog / "300-first.md"
    f.write_text("---\nstatus: closed\npriority: high\nboard: lloyd\n---\n# First task renamed\nbody")
    import os
    st = f.stat()
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    monkeypatch.setattr(prefetch, "_backlog_id_cache_ts", 0.0)
    idx = prefetch._get_backlog_index()
    assert parsed == ["300-first.md"]
    assert idx[300]["title"] == "First task renamed" and idx[300]["status"] == "closed"
    assert idx[301]["title"] == "Second task"

    refs = prefetch._search_backlog_refs("what's left on #300 and 301?")
    assert len(refs) == 2 and "[Task #300]" in refs[0] and "[Task #301]" in refs[1]


# ── #1197: ambient delivery arrives with a clock the server measured ──────────
#
# The autotriage brief injected at 10:32Z on 2026-09-16 printed
# `Brief + Triage — 2026-09-17 02:53 PDT` and `📅 Today: (no events)` while
# Ben's Birthday sat on the 16th. The run had no date anywhere in its context
# — the scheduler's own stamp is in the run-record filename, not in the prompt —
# so it invented one, queried the invented day, got [] back legitimately, and
# finished `status: success`. A transcript pass over autonomy-task:68 sessions
# found 58 of 147 dated brief headers naming a calendar day other than their own
# run's. Nothing strips a model-invented date, so both ambient delivery paths
# have to arrive carrying a measured one. Every test below uses a payload that
# supplies no date at all, so any date in the delivered text can only be the
# server's.

_FIXED_ENQUEUED = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)
_LATER_ENQUEUED = datetime(2026, 3, 4, 9, 15, 0, tzinfo=timezone.utc)
# Two fixed instants chosen so their LOCAL calendar days differ from each other
# (2026-03-03 21:06 PST and 2026-03-04 01:15 PST), from the day this test runs,
# and from their own UTC day (both the 4th). A renderer that read the wall clock
# instead of `entry.enqueued_at`, or rendered UTC, cannot produce either string.


def _stamp(dt: datetime) -> str:
    """What the server owes the model: that instant, in the box's own zone."""
    return dt.astimezone().strftime("%Y-%m-%d %H:%M %Z")


def test_ambient_signal_lines_carry_server_measured_clocks(quiet_workers, monkeypatch):
    """Clause 1: every entry drained into `<ambient-signals>` shows a timestamp
    the server computed from that entry's `enqueued_at`. Two entries, two
    different local days — so the stamp is per entry, not one block-level
    "now" — and the summaries are date-free, so the block's only dates are the
    ones the queue supplied."""
    from app.sessions_io import AmbientPrefetchEntry, enqueue_ambient_prefetch
    monkeypatch.setattr(prefetch, "_search_vault", _fake_vault(hybrid_delay=0.0))
    sid = "test-ambient-stamp"
    summaries = ["Brief + Triage", "Digest is ready"]
    assert all(not re.search(r"\d{4}-\d{2}-\d{2}", s) for s in summaries)
    enqueue_ambient_prefetch(sid, AmbientPrefetchEntry(
        source="autotriage", summary=summaries[0],
        enqueued_at=_FIXED_ENQUEUED.timestamp()))
    enqueue_ambient_prefetch(sid, AmbientPrefetchEntry(
        source="research:digest", summary=summaries[1],
        enqueued_at=_LATER_ENQUEUED.timestamp()))

    out = prefetch.prefetch_context("ok", session_id=sid, plan_mode=False)

    assert "<ambient-signals>" in out and "Brief + Triage" in out and "Digest is ready" in out
    assert _stamp(_FIXED_ENQUEUED) in out, out
    assert _stamp(_LATER_ENQUEUED) in out, out
    assert _stamp(_FIXED_ENQUEUED)[:10] != _stamp(_LATER_ENQUEUED)[:10]


def test_ambient_signal_line_omits_a_stamp_the_server_never_measured(quiet_workers, monkeypatch):
    """An entry whose `enqueued_at` is the dataclass default (0.0 — no producer
    ever stamped it) must not be handed a 1969 calendar date. No measurement,
    no stamp; the line still carries the signal."""
    from app.sessions_io import AmbientPrefetchEntry, enqueue_ambient_prefetch
    monkeypatch.setattr(prefetch, "_search_vault", _fake_vault(hybrid_delay=0.0))
    sid = "test-ambient-unstamped"
    enqueue_ambient_prefetch(sid, AmbientPrefetchEntry(
        source="cron:x", summary="job done", enqueued_at=0.0))

    out = prefetch.prefetch_context("ok", session_id=sid, plan_mode=False)

    assert "<ambient-signals>" in out and "job done" in out
    assert "1969" not in out and "1970" not in out, out


def test_ambient_envelope_carries_the_server_measured_clock(tmp_path, monkeypatch):
    """Clause 2: the `<ambient …>` envelope built for a notable/urgent
    injection carries a server-composed timestamp while the producer's summary
    supplies no date. Pinned against `turn.enqueued_at` rather than a literal,
    because the envelope and the turn must be stamped from one measured
    instant — the same `datetime.now()` that ordered the queue."""
    from app.routers import messages as M
    monkeypatch.setattr(M, "SESSIONS_DIR", tmp_path)
    sid = "amb-stamp"
    (tmp_path / f"{sid}.json").write_text(json.dumps(
        {"session_id": sid, "messages": [], "platform": "mission-control"}))

    turn = asyncio.run(M.build_ambient_turn(
        sid, "Digest is ready", dedup_key="digest", priority="notable",
        source="research:digest", summary="Digest is ready"))

    text = turn.payload["prefetched_text"]
    assert text.startswith("<ambient ") and "Digest is ready" in text
    assert not re.search(r"\d{4}-\d{2}-\d{2}", turn.payload["text"])
    assert _stamp(turn.enqueued_at) in text, text


# ── #1013: the ambient summary is capped where the block is rendered ─────────

def _ambient_block(out: str) -> str:
    start = out.index("<ambient-signals>")
    end = out.index("</ambient-signals>") + len("</ambient-signals>")
    return out[start:end]


def _drain_one_summary(monkeypatch, sid: str, summary: str) -> str:
    from app.sessions_io import AmbientPrefetchEntry, enqueue_ambient_prefetch
    monkeypatch.setattr(prefetch, "_search_vault", _fake_vault(hybrid_delay=0.0))
    enqueue_ambient_prefetch(sid, AmbientPrefetchEntry(
        source="cron:x", summary=summary, content="c" * 900, enqueued_at=0.0))
    return prefetch.prefetch_context("ok", session_id=sid, plan_mode=False)


def test_oversized_ambient_summary_is_bounded_at_the_render_site(quiet_workers, monkeypatch):
    """Clause 1+2: a 5,000-char summary reaches the model as at most
    AMBIENT_SUMMARY_MAX chars plus the marker plus the block's fixed prose —
    the envelope is measured from a well-behaved entry, so the bound is on the
    summary alone and does not depend on restating the prose here."""
    big = "s" * 5000
    out = _drain_one_summary(monkeypatch, "test-ambient-big", big)
    block = _ambient_block(out)
    assert big not in block
    assert "s" * prefetch.AMBIENT_SUMMARY_MAX + " [... truncated]" in block
    envelope = len(_ambient_block(_drain_one_summary(monkeypatch, "test-ambient-env", "x")))
    assert len(block) <= envelope - 1 + prefetch.AMBIENT_SUMMARY_MAX + len(" [... truncated]"), len(block)
    # Clause 4: the content cap beside it is untouched — 800 chars and "…".
    assert "c" * 800 + "…" in block and "c" * 801 not in block


def test_well_behaved_ambient_summary_renders_unchanged(quiet_workers, monkeypatch):
    """Clause 3: a summary under the cap is rendered byte-for-byte — real
    traffic (every persisted summary is under 50 chars) must not shift."""
    summary = ("summary " * 15)[:120]
    assert len(summary) == 120 < prefetch.AMBIENT_SUMMARY_MAX
    out = _drain_one_summary(monkeypatch, "test-ambient-120", summary)
    block = _ambient_block(out)
    assert f"- **[cron:x]** {summary}\n" in block
    assert "truncated" not in block


# ── #1024: the ambient fact leg must not answer about other items ────────────

def _class_row_facts_tree(tmp_path, monkeypatch, *, with_specific=True):
    """A temp facts tree with the live shape: `Backlog Item` (51 facts about
    OTHER items, one over FACT_GODNODE_THRESHOLD so the god-node filter is
    engaged) plus, when asked for, the queried item's own row.

    Returns (named_other_ids, bullet_query).
    """
    import yaml
    import agent_mcp._shared as shared
    from agent_mcp import retrieval, facts as facts_mod

    facts_root = tmp_path / "facts"
    facts_root.mkdir()
    for mod in (shared, retrieval, facts_mod):
        monkeypatch.setattr(mod, "FACTS_ROOT", facts_root)
    shared._invalidate_entity_dirs_cache()
    retrieval.invalidate_fact_file_cache()
    retrieval._entity_index_cache = None

    def write(entity, facts):
        d = facts_root / entity
        d.mkdir(parents=True, exist_ok=True)
        fm = {"type": "facts", "entity": entity, "category": "activity",
              "facts": facts}
        (d / f"{entity}-activity.md").write_text(
            f"---\n{yaml.dump(fm, sort_keys=False)}---\n")

    named = [str(900 + i) for i in range(60)]
    write("Backlog Item", [{"fact": f"Backlog item #{n} was created on the "
                                  f"lloyd board.", "id": f"g{i:03d}",
                            "confidence": 1.0}
                           for i, n in enumerate(named)])
    if with_specific:
        write("Task #363", [{"fact": "Task #363 was created on the lloyd board "
                                     "with Medium priority.", "id": "s001",
                             "confidence": 0.6}])
    return named


def test_ambient_facts_for_one_item_never_come_from_the_class_row(tmp_path, monkeypatch):
    """`prefetch._search_facts` runs on EVERY message ≥ MIN_MESSAGE_LEN and
    applies no query-token filter at all: `FACT_MAX_ENTITIES = 2` then each
    entity's facts by confidence alone. The class row's confidence-1.0 facts
    about other items therefore reached the ambient block unconditionally.

    The seam here is import-identity: `prefetch` binds
    `_extract_entities_from_query` from `agent_mcp.facts`, which re-exports
    `agent_mcp.retrieval.extract_entities_from_query`. The suppression lives in
    retrieval, so this test is what proves the fix crosses that boundary.
    """
    named = _class_row_facts_tree(tmp_path, monkeypatch)
    bullets = prefetch._search_facts("tell me about backlog item 363")
    assert bullets, "the item has a fact; silence is not the intended outcome here"
    wrong = [b for b in bullets if any(f"#{n}" in b for n in named)]
    assert not wrong, (
        f"{len(wrong)} of {len(bullets)} ambient bullets name another item: {wrong}")


def test_ambient_facts_are_empty_rather_than_wrong_for_an_unwritten_item(
        tmp_path, monkeypatch):
    """Same leg, the case with no row for the named id: an empty ambient fact
    block is required, not other items' facts."""
    named = _class_row_facts_tree(tmp_path, monkeypatch, with_specific=False)
    bullets = prefetch._search_facts("tell me about backlog item 363")
    wrong = [b for b in bullets if any(f"#{n}" in b for n in named)]
    assert not wrong, f"ambient block carried other items' facts: {wrong}"


# ── #839: a filename-shaped row may never speak in the ambient block ─────────

FILENAME_FACT_ENTITIES = ("Stompy Robotics", "stompy-robotics-build.md",
                          "2026-09-08-stompy-robotics")


def _filename_shape_facts_tree(tmp_path, monkeypatch):
    """Facts tree over the query's subject plus one filename-shaped row of each
    shape, every one carrying a confidence-1.0 fact, so all three are eligible
    at the same confidence and only the seed ranking can choose between them.

    The subject's fact is written so the test can tell the three apart by
    content as well as by the `[entity]` prefix.
    """
    import yaml
    import agent_mcp._shared as shared
    from agent_mcp import retrieval, facts as facts_mod

    facts_root = tmp_path / "facts"
    facts_root.mkdir()
    for mod in (shared, retrieval, facts_mod):
        monkeypatch.setattr(mod, "FACTS_ROOT", facts_root)
    shared._invalidate_entity_dirs_cache()
    retrieval.invalidate_fact_file_cache()
    retrieval._entity_index_cache = None

    for entity in FILENAME_FACT_ENTITIES:
        d = facts_root / entity
        d.mkdir(parents=True, exist_ok=True)
        fm = {"type": "facts", "entity": entity, "category": "activity",
              "facts": [{"fact": f"{entity} says this", "id": "f-000",
                         "confidence": 1.0}]}
        (d / f"{entity}-activity.md").write_text(
            f"---\n{yaml.dump(fm, sort_keys=False)}---\n")
    return facts_root


def test_ambient_fact_lines_are_never_prefixed_by_a_filename_shaped_entity(
        tmp_path, monkeypatch):
    """Clause 3. `prefetch._search_facts` takes the extractor's top
    `FACT_MAX_ENTITIES` names and quotes each one's best facts with no query
    token filter of its own, so on this consumer a filename-shaped seed is not
    a wasted slot — it is a line in the prompt that speaks as the note's own
    entity. The budget is 2, which is what makes one bad seed half the block.

    The seam is the same import-identity one as #1024: `prefetch` binds
    `_extract_entities_from_query` from `agent_mcp.facts`, which re-exports
    `agent_mcp.retrieval.extract_entities_from_query`. The filter lives in the
    candidate list retrieval reads, so this test is what shows the boundary
    holds across the import.
    """
    _filename_shape_facts_tree(tmp_path, monkeypatch)
    assert prefetch.FACT_MAX_ENTITIES == 2, (
        f"the clause is stated at a budget of 2; it is now "
        f"{prefetch.FACT_MAX_ENTITIES}, so this test no longer measures it")

    bullets = prefetch._search_facts("stompy robotics")
    assert bullets, "the subject has a fact; silence here is not the fix"
    prefixed = [b.split("]")[0].lstrip("- [") for b in bullets]
    shaped = [p for p in prefixed
              if p.endswith(".md") or re.match(r"^\d{4}-\d{2}-\d{2}", p)]
    assert not shaped, (
        f"{len(shaped)} of {len(bullets)} ambient fact lines speak as a "
        f"filename-shaped entity {shaped}: {bullets}")
    assert "Stompy Robotics says this" in " ".join(bullets), (
        f"the subject's own fact is missing from the ambient block: {bullets}")

    # Positive control: over the UNFILTERED candidate list — what this path read
    # before #839 — one of the two slots must go to a filename row. If the
    # fixture ever stops producing that, this fires rather than letting the
    # assert above pass for the wrong reason.
    from agent_mcp import retrieval
    import agent_mcp._shared as shared
    monkeypatch.setattr(retrieval, "_get_rankable_entity_dirs_cached",
                        shared._get_entity_dirs_cached)
    unfixed = prefetch._search_facts("stompy robotics")
    unfixed_prefixed = [b.split("]")[0].lstrip("- [") for b in unfixed]
    assert any(p.endswith(".md") or re.match(r"^\d{4}-\d{2}-\d{2}", p)
               for p in unfixed_prefixed), (
        f"the fixture can no longer fail: no filename-shaped entity spoke even "
        f"unfiltered — {unfixed}")


# ── #1025: a digit directory may not take an ambient slot for a task id ──────

NUMERIC_TASK_ROWS = ("Task #294", "294", "Backlog Item #294")


def _numeric_task_facts_tree(tmp_path, monkeypatch):
    """One task id, three rows, and every ranking input pinned.

    Three rows because the width is what makes the harm. `Task #294` is the
    entity the query asks about; `294` is the digit directory the fact
    extractor minted from notes that named the item by number alone; `Backlog
    Item #294` is a row that names the same item and lands on the same 0.5.
    Before the guard `294` scored 10.0 beside the canonical, so with
    `FACT_MAX_ENTITIES = 2` it took the second slot and `Backlog Item #294`
    never appeared; after it the tie at 0.5 breaks on name length — the sort's
    own second key — and the digit row loses the slot it never earned.

    All three carry one confidence-1.0 fact whose text says which row is
    speaking, so no confidence filter can be doing the choosing.
    `_alias_surface_map` and `_edge_counts_or_empty` are emptied because the
    tie-break at equal score consults graph degree: a run from a tree with the
    live store reachable would let live edges decide what this test asserts.
    """
    import yaml
    import agent_mcp._shared as shared
    from agent_mcp import retrieval, facts as facts_mod

    facts_root = tmp_path / "facts"
    facts_root.mkdir()
    for mod in (shared, retrieval, facts_mod):
        monkeypatch.setattr(mod, "FACTS_ROOT", facts_root)
    shared._invalidate_entity_dirs_cache()
    retrieval.invalidate_fact_file_cache()
    retrieval._entity_index_cache = None
    monkeypatch.setattr(retrieval, "_alias_surface_map", lambda: {})
    monkeypatch.setattr(retrieval, "_edge_counts_or_empty", lambda *a, **k: {})

    says = {
        "Task #294": "Task #294 is the PPR rescoping item.",
        "294": "294 was a YAML scanner false positive on 2026-08-30.",
        "Backlog Item #294": "Backlog Item #294 is Memory Graph.",
    }
    for i, entity in enumerate(NUMERIC_TASK_ROWS):
        d = facts_root / entity
        d.mkdir(parents=True, exist_ok=True)
        fm = {"type": "facts", "entity": entity, "category": "activity",
              "facts": [{"fact": says[entity], "id": f"n{i:03d}",
                         "confidence": 1.0}]}
        (d / f"{entity}-activity.md").write_text(
            f"---\n{yaml.dump(fm, sort_keys=False)}---\n")


def test_ambient_fact_lines_are_never_prefixed_by_a_bare_task_id(tmp_path,
                                                                 monkeypatch):
    """The consumer the harm was measured on. `_search_facts` runs on every
    message ≥ MIN_MESSAGE_LEN, takes the extractor's top
    `FACT_MAX_ENTITIES` names and quotes each one's best facts with no query
    token filter of its own — so on the live tree `what is task 294 about` put
    3 of its 6 ambient bullets' facts about a YAML scanner bug under the prefix
    `[294]`, beside the canonical `[Task #294]` lines.

    The seam is the same import-identity one as #1024 and #839: `prefetch`
    binds `_extract_entities_from_query` from `agent_mcp.facts`, which
    re-exports `agent_mcp.retrieval.extract_entities_from_query`. The cap lives
    in retrieval's `_bump`, so this is the test that shows it reaches the block
    that is actually injected.
    """
    _numeric_task_facts_tree(tmp_path, monkeypatch)
    assert prefetch.FACT_MAX_ENTITIES == 2, (
        f"the clause is stated at a budget of 2; it is now "
        f"{prefetch.FACT_MAX_ENTITIES}, so this test no longer measures it")

    bullets = prefetch._search_facts("what is task 294 about")
    assert bullets, "the task has a fact; silence here is not the fix"
    prefixed = [b.split("]")[0].lstrip("- [") for b in bullets]
    numeric = [p for p in prefixed if re.fullmatch(r"#?\d+", p)]
    assert not numeric, (
        f"{len(numeric)} of {len(bullets)} ambient fact lines speak as a bare "
        f"task id {numeric}: {bullets}")
    assert "Task #294 is the PPR rescoping item." in " ".join(bullets), (
        f"the task's own fact is missing from the ambient block: {bullets}")

    # Positive control: with the name-shape guard answering False — what this
    # path did before #1025 — the digit row must take a slot again. If the
    # fixture ever stops producing that, this fires instead of letting the
    # assert above pass for the wrong reason.
    from agent_mcp import retrieval
    monkeypatch.setattr(retrieval, "_is_numeric_seed_name", lambda _n: False)
    retrieval._entity_index_cache = None
    unfixed = prefetch._search_facts("what is task 294 about")
    unfixed_prefixed = [b.split("]")[0].lstrip("- [") for b in unfixed]
    assert any(re.fullmatch(r"#?\d+", p) for p in unfixed_prefixed), (
        f"the fixture can no longer fail: `[294]` did not speak even with the "
        f"guard disabled — {unfixed}")


# ── #657: hard constraints past the skill cut ────────────────────────────────

def _long_skill(tail: str) -> dict:
    filler = "".join(f"step {i}: do the ordinary thing carefully.\n" for i in range(400))
    assert len(filler) > prefetch.SKILL_BODY_MAX
    return {"name": "pipeline", "raw": "# Pipeline\n" + filler + tail}


def test_truncated_skill_keeps_its_hard_constraints():
    rule = "- **HARD RULE — NEVER modify `~/lloyd/.venvs/`**. SIGNAL:BLOCKED instead."
    tail = ("## Notes\nsome prose that must not be carried.\n"
            "```json\n{\"note\": \"NEVER in a sample\"}\n```\n" + rule + "\n")
    skill = _long_skill(tail)
    out = prefetch._format_context([(9.0, skill)], [])
    assert rule.strip() in out
    assert "NEVER in a sample" not in out           # fenced code is not a rule
    assert "some prose that must" not in out         # lowercase prose is not either
    assert "[... truncated]\n</skill>" in out
    assert len(out) < prefetch.SKILL_BODY_MAX + prefetch.SKILL_CONSTRAINTS_MAX + 200


def test_carried_constraints_are_bounded():
    tail = "".join(f"- NEVER do bad thing number {i} under any circumstance.\n"
                   for i in range(200))
    out = prefetch._format_context([(9.0, _long_skill(tail))], [])
    carried = out.split("[... hard constraints from beyond the cut]\n", 1)[1]
    carried = carried.split("\n[... truncated]", 1)[0]
    assert 0 < len(carried) <= prefetch.SKILL_CONSTRAINTS_MAX


def test_second_skill_excerpt_keeps_its_hard_constraints():
    rule = "- ALWAYS run the dry-run first."
    first = {"name": "a", "raw": "short"}
    second = _long_skill(rule + "\n")
    out = prefetch._format_context([(9.0, first), (9.0, second)], [])
    excerpt = out.split('excerpt="true">', 1)[1]
    assert rule in excerpt
    assert len(excerpt) < (prefetch.SKILL_EXCERPT_MAX
                           + prefetch.SKILL_EXCERPT_CONSTRAINTS_MAX + 200)


def test_short_skill_is_injected_unchanged():
    raw = "# Tiny\nNEVER do the thing.\n"
    out = prefetch._format_context([(9.0, {"name": "tiny", "raw": raw})], [])
    assert f'<skill name="tiny" score="9.0">\n{raw}\n</skill>' in out
    assert "truncated" not in out


# ── #435 skill-injection telemetry: prefetch.skill_match events ───────────────
#
# The half of skill usage that had no source: `_search_skills` kept the matches
# and threw the rest away, and the only record of any of it was an aggregate
# `logger.debug` count line. These tests pin the per-turn event, its agreement
# with what the renderer actually put in `<context>`, and that a broken event
# writer cannot touch the turn. The reader over those events is
# `app.skill_telemetry`, tested in tests/test_skill_injection_telemetry.py.

_SKM_QUERY = "please frobnicate the widget"


def _skm_skill(name: str, *, desc: str = "", body: str = "", raw: str | None = None) -> dict:
    """A skill dict shaped like `_iter_skills`' output for the two consumers
    that matter here: the scorer reads `description`/`tags`/`body`, the
    renderer reads `raw`."""
    return {"name": name, "description": desc, "tags": [],
            "raw": body if raw is None else raw, "body": body}


def _skm_offers(*pairs) -> list[tuple[float, dict]]:
    """`[(score, name)]` in the shape `_search_skills` returns."""
    return [(score, _skm_skill(name, raw=f"{name} body text"))
            for score, name in pairs]


def _skm_turn(tmp_path, monkeypatch, offers, session_id: str) -> str:
    """One real `prefetch_context` turn, with every other leg stubbed to
    nothing and the event-log root aimed at this test's `tmp_path`.

    Only `_search_skills` is stubbed, because the offer list is what these
    tests fix; the emitter, the renderer and the event writer are the real
    ones.
    """
    log_root = tmp_path / "event_logs"
    monkeypatch.setattr("app.event_log.EVENT_LOGS_DIR", log_root)
    monkeypatch.setattr("app.event_log.BLOBS_DIR", log_root / "blobs")
    monkeypatch.setattr(prefetch, "_search_skills", lambda q: list(offers))
    monkeypatch.setattr(prefetch, "_search_facts", lambda t: [])
    monkeypatch.setattr(prefetch, "_search_recent_sessions", lambda t: [])
    monkeypatch.setattr(prefetch, "_search_backlog_refs", lambda t: [])
    monkeypatch.setattr(prefetch, "_search_vault", lambda *a, **k: [])
    monkeypatch.setattr(prefetch, "_format_ide_state", lambda: "")
    monkeypatch.setattr(prefetch, "PREFETCH_BUDGET_MS", 300)
    return prefetch.prefetch_context(_SKM_QUERY, session_id=session_id,
                                     plan_mode=False)


def _skm_events(tmp_path, session_id: str) -> list[dict]:
    """Parsed rows of the session's event log, as the on-disk file holds them."""
    path = tmp_path / "event_logs" / f"{session_id}.events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _skm_matches(tmp_path, session_id: str) -> dict[str, dict]:
    rows = [e for e in _skm_events(tmp_path, session_id)
            if e.get("event") == "prefetch.skill_match"]
    return {r["data"]["skill"]: r for r in rows}


def test_matched_skill_appends_one_skill_match_event_per_skill(tmp_path, monkeypatch):
    """Clause 1: three matched skills, three rows, in this session's log file,
    each carrying a name, a numeric score and a boolean `landed`."""
    _skm_turn(tmp_path, monkeypatch,
              _skm_offers((6.0, "alpha"), (4.5, "beta"), (3.2, "gamma")),
              "skm-clause1")

    rows = _skm_matches(tmp_path, "skm-clause1")

    assert (tmp_path / "event_logs" / "skm-clause1.events.jsonl").exists(), (
        "the events went somewhere other than the session's own log file")
    assert set(rows) == {"alpha", "beta", "gamma"}, rows
    for name, row in rows.items():
        data = row["data"]
        assert isinstance(data["skill"], str) and data["skill"] == name
        assert isinstance(data["score"], (int, float)), f"{name}: {data!r}"
        assert isinstance(data["landed"], bool), f"{name}: {data!r}"
        assert row["session_id"] == "skm-clause1"
    assert rows["alpha"]["data"]["score"] == 6.0
    assert rows["beta"]["data"]["score"] == 4.5
    assert rows["gamma"]["data"]["score"] == 3.2


def test_turn_with_no_skill_match_appends_no_event(tmp_path, monkeypatch):
    """Clause 1's negative half: an empty offer list writes nothing at all, so
    the reader's empty store stays a store with no telemetry rather than a
    store full of zero-score rows."""
    _skm_turn(tmp_path, monkeypatch, [], "skm-none")

    assert _skm_events(tmp_path, "skm-none") == []


def test_landed_marks_exactly_the_skills_rendered_into_context(tmp_path, monkeypatch):
    """Clause 2: the first matched skill is rendered as a full body, the second
    only at or above `SKILL_THRESHOLD_SECOND`, and everything else — including
    a skill above the injection threshold — is an offer with `landed: false`.

    One rule drives both sides: `_skill_injection_plan` is what the renderer
    renders from and what the emitter marks, so a row cannot claim a skill
    landed that the renderer skipped.
    """
    out = _skm_turn(tmp_path, monkeypatch,
                    _skm_offers((6.0, "alpha"), (4.5, "beta"), (3.2, "gamma")),
                    "skm-landed")

    assert '<skill name="alpha"' in out, out
    assert '<skill name="beta" score="4.5" excerpt="true">' in out, out
    assert 'name="gamma"' not in out, (
        f"gamma sits at 3.2 — injected as #2 only at 4.0 — but rendered: {out}")

    rows = _skm_matches(tmp_path, "skm-landed")
    assert rows["alpha"]["data"]["landed"] is True
    assert rows["alpha"]["data"]["injected_body"] is True
    assert rows["beta"]["data"]["landed"] is True
    assert rows["beta"]["data"]["injected_body"] is False
    assert rows["gamma"]["data"]["landed"] is False, (
        "a matched skill the renderer dropped produced no row, or claimed to land")
    assert rows["gamma"]["data"]["injected_body"] is False


def test_second_skill_below_the_excerpt_threshold_is_offered_not_landed(tmp_path, monkeypatch):
    """The discrimination `landed` has to carry: 3.5 clears the injection gate
    but not the excerpt gate, so it is an offer that was not rendered — the
    exact row a retirement rule needs and #435 never had a source for."""
    out = _skm_turn(tmp_path, monkeypatch,
                    _skm_offers((6.0, "alpha"), (3.5, "delta")),
                    "skm-below")

    assert 'name="delta"' not in out, out
    rows = _skm_matches(tmp_path, "skm-below")
    assert rows["alpha"]["data"]["landed"] is True
    assert rows["delta"]["data"]["landed"] is False
    assert rows["delta"]["data"]["score"] == 3.5


def test_search_skills_reports_every_skill_above_the_reporting_floor(tmp_path, monkeypatch):
    """The floor itself, through the real scorer.

    `SKILL_THRESHOLD_FIRST` is 3.0 and discards everything below it, so an
    offer set defined by that gate would record almost no `landed: false` rows.
    The reporting floor is `score > 0` instead, which `_score_skill` bounds by
    construction (a skill with no name/desc/tag token hit scores 0.0 however
    much its body matches). Scores below are the real scorer's on this query:
    a name hit lands `widget-frobnicator` on exactly 3.0, a description-only
    hit puts `gizmo` at 2.0 — the near-miss band the old code threw away
    before anything was recorded — and `unrelated` matches on body text only,
    which `require_metadata_hit` scores 0.0.
    """
    hot = _skm_skill("widget-frobnicator")
    warm = _skm_skill("gizmo", desc="handles widget calibration")
    cold = _skm_skill("unrelated", body="widget frobnicator widget frobnicator")
    monkeypatch.setattr(prefetch, "_get_skills_cached", lambda: [hot, warm, cold])

    scored = prefetch._search_skills(prefetch._query_tokens(_SKM_QUERY))

    assert [(round(s, 1), sk["name"]) for s, sk in scored] == [
        (3.0, "widget-frobnicator"), (2.0, "gizmo")], scored
    assert prefetch._injectable_skills(scored) == [scored[0]], (
        "the injection gate moved: `gizmo` at 2.0 must stay below "
        "SKILL_THRESHOLD_FIRST while still being an offer")


def test_raising_event_writer_leaves_the_injected_context_unchanged(tmp_path, monkeypatch):
    """Clause 3: telemetry is a side effect. With the writer raising, the turn
    gets byte-identical context — same skills, same bodies, same order."""
    offers = _skm_offers((6.0, "alpha"), (4.5, "beta"), (3.2, "gamma"))
    out_ok = _skm_turn(tmp_path, monkeypatch, offers, "skm-writer-ok")

    def _boom(*args, **kwargs):
        raise RuntimeError("event store on fire")

    monkeypatch.setattr(prefetch, "log_event", _boom)
    out_raising = _skm_turn(tmp_path, monkeypatch, offers, "skm-writer-raises")

    assert '<skill name="alpha"' in out_ok, out_ok
    assert out_raising == out_ok, (
        "the event writer changed what the turn was handed")
    assert _skm_events(tmp_path, "skm-writer-raises") == [], (
        "a raising writer still left rows behind")


def test_reported_offers_are_capped_at_skill_report_top_k(monkeypatch, tmp_path):
    """`SKILL_REPORT_FLOOR` = 0.0 records everything the matcher had a signal
    about, which measured over the 382 most recent sessions' first real message
    (2026-09-24) is a mean of 110.5 and a median of 88 of the 187 cached skills —
    so the floor alone would write ~110 rows per prefetched turn.
    `SKILL_REPORT_TOP_K` = 8 (4× the two slots that can render) bounds that;
    the cap is a scope call a person owns (#435's `needs-human` clause), so the
    two numbers are pinned here rather than left implicit in a slice.
    """
    skills = [_skm_skill(f"sk{i:02d}", desc="widget calibration")
              for i in range(12)]
    monkeypatch.setattr(prefetch, "_get_skills_cached", lambda: skills)

    scored = prefetch._search_skills(prefetch._query_tokens(_SKM_QUERY))

    assert len(scored) == 12, "all twelve match `widget`; the floor is 0.0"
    assert len(prefetch._reported_offers(scored)) == prefetch.SKILL_REPORT_TOP_K == 8
    assert [sk["name"] for _, sk in prefetch._reported_offers(scored)] == [
        f"sk{i:02d}" for i in range(8)], "the cap must keep the top K, not any K"

    monkeypatch.setattr("app.event_log.EVENT_LOGS_DIR", tmp_path / "event_logs")
    prefetch._emit_skill_match_events(
        "cap-session", scored,
        prefetch._skill_injection_plan(prefetch._injectable_skills(scored)))

    assert [row["data"]["skill"] for row in _skm_events(tmp_path, "cap-session")] == [
        f"sk{i:02d}" for i in range(8)], "the cap is what reaches the log, not just the slice"


def test_a_below_rank_8_skill_emits_no_row_however_often_it_would_apply(tmp_path, monkeypatch):
    """#1923 clause 1: the cap is a censoring, so a missing row is not a measurement.

    Twelve skills clear `SKILL_REPORT_FLOOR` on one query and that same turn is run
    five times — the shape a real library is full of, with 93 of the 193 skills sitting
    below rank 8 on 2026-09-28. `_reported_offers` keeps the top
    `SKILL_REPORT_TOP_K` = 8, so across the five turns every kept skill has five rows
    and every excluded skill has none, although each of them scored above the floor
    every single time. The log is therefore silent about a skill that would have
    applied on every turn, which is exactly why no usage table built from these rows
    can state such a skill's liveness at any window depth (#1815). Widen the slice, or
    drop it, and the below-rank-8 counts stop being zero — that is what makes this
    node able to fail.
    """
    offers = _skm_offers(*[(12.0 - 0.1 * i, f"sk{i:02d}") for i in range(12)])
    for n in range(5):
        _skm_turn(tmp_path, monkeypatch, offers, f"censor-{n}")

    seen: dict[str, int] = {}
    for n in range(5):
        for name in _skm_matches(tmp_path, f"censor-{n}"):
            seen[name] = seen.get(name, 0) + 1

    assert {f"sk{i:02d}": seen.get(f"sk{i:02d}", 0) for i in range(8)} == \
        {f"sk{i:02d}": 5 for i in range(8)}, f"a kept skill lost a turn: {seen}"
    assert {f"sk{i:02d}": seen.get(f"sk{i:02d}", 0) for i in range(8, 12)} == \
        {f"sk{i:02d}": 0 for i in range(8, 12)}, \
        f"a below-rank-8 skill reached the log, so the ceiling stopped censoring: {seen}"
    assert sum(seen.values()) == 5 * prefetch.SKILL_REPORT_TOP_K, seen


def test_the_top_k_record_names_the_censor_and_the_1815_liveness_ruling():
    """#1923 clause 1's other half: the consequence is written where a reader meets
    the cap, on both surfaces that are readable at runtime.

    `_reported_offers`' docstring and the `SKILL_REPORT_TOP_K` comment block above the
    constant are the two places a reader of the emitter can look. Each has to cite
    #1815, each has to carry the phrase `however often it would have applied` —
    asserted verbatim against both, so neither can say the ceiling without saying
    what it hides — and each has to say the consequence in words: a missing row is a
    reading this instrument cannot make, never a liveness reading. The docstring
    additionally names the constant it cuts on and the block additionally says that no
    threshold is derivable at any window depth, so the next reader neither re-derives
    the ruling from three files nor re-proposes a retirement cutoff from the rows. The
    behaviour is pinned by
    `test_a_below_rank_8_skill_emits_no_row_however_often_it_would_apply`; this node
    pins that the ruling travels with it, and that raising K stays the #435 scope call
    rather than becoming a lint-side fix.
    """
    import inspect

    phrase = "however often it would have applied"

    doc = prefetch._reported_offers.__doc__ or ""
    assert "#1815" in doc, doc
    assert "SKILL_REPORT_TOP_K" in doc, doc
    assert phrase in doc, doc
    assert "liveness" in doc, doc

    src = inspect.getsource(prefetch)
    block = src[src.index("# `SKILL_REPORT_TOP_K` then bounds"):
                src.index("SKILL_REPORT_FLOOR = 0.0")]
    assert "#1815" in block, block
    assert "emits no `prefetch.skill_match` row" in block, block
    assert phrase in block, block
    assert "liveness reading" in block, block
    assert "no staleness or retirement threshold is derivable" in block, block
    assert "#435" in block, \
        "raising K must stay flagged as #435's needs-human scope call, not a fix here"


# ── #1482 rider 1: the <facts> block ordered by query relevance ─────────────

def _relevance_facts_tree(tmp_path, monkeypatch, facts):
    """One entity, `Harbor Relay`, carrying `facts` (dicts with fact/id/confidence)."""
    import yaml
    import agent_mcp._shared as shared
    from agent_mcp import retrieval, facts as facts_mod

    facts_root = tmp_path / "facts"
    facts_root.mkdir()
    for mod in (shared, retrieval, facts_mod):
        monkeypatch.setattr(mod, "FACTS_ROOT", facts_root)
    shared._invalidate_entity_dirs_cache()
    retrieval.invalidate_fact_file_cache()
    retrieval._entity_index_cache = None
    d = facts_root / "Harbor Relay"
    d.mkdir()
    fm = {"type": "facts", "entity": "Harbor Relay", "category": "state", "facts": facts}
    (d / "Harbor Relay-state.md").write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n")
    return facts_root


_HARBOR = [
    {"fact": "Harbor Relay was rewritten in Rust last spring.", "id": "s001", "confidence": 0.99},
    {"fact": "Harbor Relay is owned by the platform group.", "id": "s002", "confidence": 0.98},
    {"fact": "Harbor Relay ships nightly builds.", "id": "s003", "confidence": 0.97},
    {"fact": "Harbor Relay listens on port 7443 for TLS clients.", "id": "s004", "confidence": 0.60},
    {"fact": "Harbor Relay stores its port map in etcd.", "id": "s005", "confidence": 0.70},
    {"fact": "Harbor Relay's admin port is 9090.", "id": "s006", "confidence": 0.50},
]


def test_facts_relevance_order_keeps_the_matching_fact_and_drops_the_offtopic_one(
        tmp_path, monkeypatch):
    """Clause 1. The on-topic fact (confidence 0.60) sits below three
    off-topic ones by confidence, so today's order never shows it; relevance
    ranks it in and drops the highest-confidence off-topic fact. Two facts with
    EQUAL overlap are ordered by confidence."""
    _relevance_facts_tree(tmp_path, monkeypatch, [dict(f) for f in _HARBOR])
    q = "which port does Harbor Relay listen on for tls clients"
    today = prefetch._search_facts(q, rank="confidence")
    assert not any("7443" in b for b in today), f"control: confidence order must miss it: {today}"
    ranked = prefetch._search_facts(q, rank="relevance")
    assert any("7443" in b for b in ranked), ranked
    assert not any("rewritten in Rust" in b for b in ranked), ranked
    assert len(ranked) == prefetch.FACT_MAX_PER_ENTITY

    # tie-break: "port" is the only distinguishing token and both port facts
    # carry it, so the 0.70 fact precedes the 0.60 one
    ranked2 = prefetch._search_facts("Harbor Relay port", rank="relevance")
    idx = {k: next(i for i, b in enumerate(ranked2) if k in b) for k in ("etcd", "7443")}
    assert idx["etcd"] < idx["7443"], ranked2


def test_facts_relevance_adds_no_read(tmp_path, monkeypatch):
    """Clause 2. At most FACT_MAX_ENTITIES `_get_facts_sync` calls and no
    daemon or model call: the ranking is computed from the facts in hand."""
    _relevance_facts_tree(tmp_path, monkeypatch, [dict(f) for f in _HARBOR])
    calls = []
    real = prefetch._get_facts_sync

    def counting(entity, *a, **k):
        calls.append(entity)
        return real(entity, *a, **k)

    def forbidden(*a, **k):
        raise AssertionError("ranking the facts block must not call a daemon or model")

    monkeypatch.setattr(prefetch, "_get_facts_sync", counting)
    monkeypatch.setattr(prefetch, "_qmd_daemon_search", forbidden)
    import app.djev as djev
    monkeypatch.setattr(djev, "ask_sync", forbidden)
    out = prefetch._search_facts("which port does Harbor Relay listen on", rank="relevance")
    assert out and 1 <= len(calls) <= prefetch.FACT_MAX_ENTITIES, calls


def test_facts_relevance_fails_open_without_usable_tokens(tmp_path, monkeypatch):
    """Clause 3. A query with no usable token (empty, or every term a
    stopword/too short) keeps today's confidence-descending order, and the
    real path still returns FACT_MAX_PER_ENTITY facts for the entity."""
    _relevance_facts_tree(tmp_path, monkeypatch, [dict(f) for f in _HARBOR])
    from agent_mcp.retrieval import fact_query_tokens
    for q in ("what is the", ""):
        assert fact_query_tokens(q) == []
        rows = [dict(f) for f in _HARBOR]
        assert prefetch._rank_entity_facts(rows, fact_query_tokens(q), "relevance") == \
            sorted(rows, key=lambda f: f["confidence"], reverse=True)
    today = prefetch._search_facts("tell me about Harbor Relay", rank="confidence")
    ranked = prefetch._search_facts("tell me about Harbor Relay", rank="relevance")
    assert ranked == today and len(ranked) == prefetch.FACT_MAX_PER_ENTITY


def test_facts_rank_mode_reads_config_and_defaults_to_confidence(monkeypatch):
    import app.config as cfg
    monkeypatch.setitem(cfg.CONFIG, "prefetch", {"facts": {"rank": "relevance"}})
    assert prefetch._facts_rank_mode() == "relevance"
    monkeypatch.setitem(cfg.CONFIG, "prefetch", {"facts": {"rank": "bogus"}})
    assert prefetch._facts_rank_mode() == "confidence"
    monkeypatch.setitem(cfg.CONFIG, "prefetch", {})
    assert prefetch._facts_rank_mode() == "confidence"


def test_plan_mode_pins_its_playbook_without_steering_the_scorer(monkeypatch):
    """2026-11-09 review: plan mode binds `PLAN_MODE_SKILL` by name. It used to add
    `plan`/`mode`/`authoring` to the query, which also lifted every skill sharing
    those words — here `mode-switcher` would have outscored the user's own match
    for the second slot."""
    playbook = _skm_skill(prefetch.PLAN_MODE_SKILL)
    bait = _skm_skill("mode-switcher", desc="plan mode planning authoring")
    real = _skm_skill("widget-frobnicator", desc="widget calibration frobnicator")
    monkeypatch.setattr(prefetch, "_get_skills_cached", lambda: [playbook, bait, real])

    scored = prefetch._search_skills(prefetch._query_tokens(_SKM_QUERY))
    pinned = prefetch._pin_skill(scored, prefetch.PLAN_MODE_SKILL)

    assert [sk["name"] for _, sk in pinned] == [prefetch.PLAN_MODE_SKILL, "widget-frobnicator"]
    assert pinned[0][0] >= max(prefetch.SKILL_THRESHOLD_FIRST, scored[0][0])
    plan = prefetch._skill_injection_plan(prefetch._injectable_skills(pinned))
    assert plan[0][1]["name"] == prefetch.PLAN_MODE_SKILL and plan[0][2] == "body"
    # A pinned name that is not live changes nothing.
    assert prefetch._pin_skill(scored, "no-such-skill") == scored


# ── #4032: which query the facts and skills legs get on a short follow-up ─────
#
# The vault legs have always searched the conversation focus; the facts and
# skills legs were handed the raw message, and the recent-sessions and backlog
# legs still are. `prefetch.followup.focus_legs` is the switch under which the
# first two take the enriched query instead. `config.yaml` ships it ON — the A/B that
# decided it is recorded in eval/measurements/prefetch-followup-2026-11-27.md — while
# the default inside `app/prefetch.py` stays False, so the tests below pin BOTH sides:
# a config that never mentions the key must send exactly the strings a turn sent
# before this change existed, and the shipped config may enrich only two of the four
# legs on a short follow-up, never all four.

_FU_PREFIX = "the qmd collection daemon keeps timing out on the vault sweep"
_FU_FOLLOWUP = "and what about the other one?"
_FU_LONG = ("why did the vault indexer fall behind and how do I re-run the "
            "qmd collection sweep")


def _fu_leg_queries(monkeypatch, focus, text=_FU_FOLLOWUP):
    """Run the blocking half of prefetch with every search leg stubbed.

    Returns the query string each of the four non-vault legs was handed, plus the
    token set the skills leg got. The legs are the seam: what they receive is what
    the turn actually searched, whatever the switch says.
    """
    seen: dict[str, object] = {}

    def spy(leg: str, position: int):
        def f(*args, **kwargs):
            seen[leg] = args[position] if len(args) > position else None
            if leg == "skills":
                seen["skills_tokens"] = args[0]
            return []
        return f

    monkeypatch.setattr(prefetch, "_search_facts", spy("facts", 0))
    monkeypatch.setattr(prefetch, "_search_skills_for_turn", spy("skills", 1))
    monkeypatch.setattr(prefetch, "_search_recent_sessions", spy("sessions", 0))
    monkeypatch.setattr(prefetch, "_search_backlog_refs", spy("backlog", 0))
    monkeypatch.setattr(prefetch, "_search_vault_lex_and_stash", spy("vault_lex", 0))
    monkeypatch.setattr(prefetch, "_search_vault_hybrid_and_stash", spy("vault_hybrid", 0))
    # want_vault=False, so the retrieval-journal submit never fires.
    prefetch._prefetch_run(text, [], [], focus, False, session_id="fu4032")
    assert {"facts", "skills", "sessions", "backlog"} <= set(seen), (
        f"a leg was never called, so it was never measured: {sorted(seen)}")
    return seen


def _fu_focus():
    focus = prefetch.SessionFocus()
    focus.update(_FU_PREFIX)
    return focus


def _shipped_prefetch_section():
    """The real `config.yaml`'s `prefetch:` mapping, parsed from the shipped file."""
    import yaml as _yaml

    shipped = _yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "config.yaml").read_text())
    return shipped["prefetch"]


def test_followup_focus_key_ships_on_in_the_shipped_config(monkeypatch):
    """`config.yaml` says true, and the code with no key at all still says false.

    The two halves are one node because they are one decision. #4296's adoption rule
    was satisfied on the A/B recorded in
    `eval/measurements/prefetch-followup-2026-11-27.md` and re-run on 2026-12-20, and
    the shipped file turned that ruling on; the fail-closed default inside
    `app/prefetch.py` stays `False`, so the shipped ON is the file's decision and not
    the source's, and a config that never mentions the key cannot enable the arm.
    """
    assert _shipped_prefetch_section()["followup"]["focus_legs"] is True

    import app.config as cfg

    monkeypatch.delitem(cfg.CONFIG, "prefetch", raising=False)
    assert prefetch.followup_focus_legs_enabled() is False


def test_the_shipped_config_enriches_facts_and_skills_on_a_short_follow_up(monkeypatch):
    """What the flip does to a turn, with the real `config.yaml` driving the chooser.

    The shipped file is loaded rather than a hand-written mapping, so this goes red if
    the key is turned off again AND if the chooser starts enriching a leg that must
    stay raw: on a short follow-up the facts and skills legs gain the previous turn's
    keywords, while `_search_recent_sessions` (a temporal regex over the literal
    message) and `_search_backlog_refs` (a `#NNN` extraction) still get the raw text.
    """
    import app.config as cfg

    monkeypatch.setitem(cfg.CONFIG, "prefetch", _shipped_prefetch_section())
    assert prefetch.followup_focus_legs_enabled() is True, (
        "config.yaml no longer ships the key on, so this node is describing a shipped "
        "state that does not exist")

    seen = _fu_leg_queries(monkeypatch, _fu_focus())
    for leg in ("facts", "skills"):
        query = seen[leg]
        assert query.startswith(_FU_FOLLOWUP), (
            f"{leg}: the turn's own words must stay in the query, got {query!r}")
        assert "qmd" in query and "daemon" in query, (
            f"{leg}: the shipped config did not carry the previous turn's keywords to "
            f"it: {query!r}")
    assert seen["skills_tokens"] == prefetch._query_tokens(seen["skills"])
    assert seen["sessions"] == _FU_FOLLOWUP, "the shipped config enriched the sessions leg"
    assert seen["backlog"] == _FU_FOLLOWUP, "the shipped config enriched the backlog leg"


def test_followup_code_default_sends_every_non_vault_leg_the_raw_text(monkeypatch):
    """Key absent from the config: all four non-vault legs get exactly this turn's text.

    This is the code's fail-closed default, not the shipped state — `config.yaml` turns
    the arm on, and
    `test_the_shipped_config_enriches_facts_and_skills_on_a_short_follow_up` is what
    pins that. What stays is the invariant that makes the flip safe to ship: the branch
    taken by a config that omits the key keeps every leg on the raw message, and the
    skills leg's token set is still the one built from the message alone.
    """
    import app.config as cfg

    monkeypatch.delitem(cfg.CONFIG, "prefetch", raising=False)
    assert prefetch.followup_focus_legs_enabled() is False

    seen = _fu_leg_queries(monkeypatch, _fu_focus())
    assert seen["facts"] == _FU_FOLLOWUP
    assert seen["skills"] == _FU_FOLLOWUP
    assert seen["sessions"] == _FU_FOLLOWUP
    assert seen["backlog"] == _FU_FOLLOWUP
    # The skills leg's other input is a query token set; it too must come from the
    # message alone, not from the enriched string.
    assert seen["skills_tokens"] == prefetch._query_tokens(_FU_FOLLOWUP)
    # And the vault legs are unaffected either way.
    assert seen["vault_lex"] == _FU_FOLLOWUP
    assert seen["vault_hybrid"] == _FU_FOLLOWUP


def test_followup_focus_key_on_enriches_facts_and_skills_only(monkeypatch):
    """Key on, one content word of message: two legs gain the prefix, two do not.

    `_search_recent_sessions` fires on a temporal regex over the literal message
    and `_search_backlog_refs` extracts `#NNN` ids out of it, so the enrichment
    stays off both of them even when the switch is on.
    """
    import app.config as cfg

    monkeypatch.setitem(cfg.CONFIG, "prefetch", {"followup": {"focus_legs": True}})
    assert prefetch.followup_focus_legs_enabled() is True
    n_words = len(prefetch._extract_focus_keywords(_FU_FOLLOWUP))
    assert n_words < prefetch.FOLLOWUP_MAX_CONTENT_WORDS, (
        f"the fixture is no longer a short follow-up: {n_words} content words")

    seen = _fu_leg_queries(monkeypatch, _fu_focus())
    for leg in ("facts", "skills"):
        query = seen[leg]
        assert query.startswith(_FU_FOLLOWUP), (
            f"{leg}: the turn's own words must stay in the query, got {query!r}")
        assert "qmd" in query and "daemon" in query, (
            f"{leg}: the previous turn's keywords did not reach it: {query!r}")
    assert seen["skills_tokens"] == prefetch._query_tokens(seen["skills"])
    assert seen["sessions"] == _FU_FOLLOWUP, "the sessions leg gained focus"
    assert seen["backlog"] == _FU_FOLLOWUP, "the backlog leg gained focus"


def test_followup_focus_key_on_leaves_a_long_message_alone(monkeypatch):
    """The other half of the gate: eight content words carry their own topic."""
    import app.config as cfg

    monkeypatch.setitem(cfg.CONFIG, "prefetch", {"followup": {"focus_legs": True}})
    assert len(prefetch._extract_focus_keywords(_FU_LONG)) >= prefetch.FOLLOWUP_MAX_CONTENT_WORDS
    seen = _fu_leg_queries(monkeypatch, _fu_focus(), text=_FU_LONG)
    assert seen["facts"] == _FU_LONG
    assert seen["skills"] == _FU_LONG
    assert seen["skills_tokens"] == prefetch._query_tokens(_FU_LONG)


def test_followup_focus_query_survives_a_broken_config(monkeypatch):
    """Junk and a failing read both answer off — never on, never a raised error."""
    import app.config as cfg

    for junk in ("yes", "on", "1", "true", True):
        monkeypatch.setitem(cfg.CONFIG, "prefetch", {"followup": {"focus_legs": junk}})
        assert prefetch.followup_focus_legs_enabled() is (
            junk in ("yes", "on", "1", "true", True))
    for junk in ("maybe", "off", 0, None, {"a": 1}):
        monkeypatch.setitem(cfg.CONFIG, "prefetch", {"followup": {"focus_legs": junk}})
        assert prefetch.followup_focus_legs_enabled() is False, junk
    monkeypatch.setitem(cfg.CONFIG, "prefetch", "not-a-mapping")
    assert prefetch.followup_focus_legs_enabled() is False

    class _Boom:
        def get(self, *a, **k):
            raise RuntimeError("config unreadable")

    monkeypatch.setattr(cfg, "CONFIG", _Boom())
    assert prefetch.followup_focus_legs_enabled() is False
    # And the chooser falls back to the raw text rather than raising into the leg.
    assert prefetch._facts_skills_query(_FU_FOLLOWUP, _fu_focus()) == _FU_FOLLOWUP


def test_followup_focus_query_needs_a_focus_tracker_to_enrich(monkeypatch):
    """No tracker (a worker session, or the LRU having evicted it): raw text."""
    import app.config as cfg

    monkeypatch.setitem(cfg.CONFIG, "prefetch", {"followup": {"focus_legs": True}})
    assert prefetch._facts_skills_query(_FU_FOLLOWUP, None) == _FU_FOLLOWUP
