"""One definition of "is a human reading this session" — and two answers.

Six readers hand-rolled `data.get("platform") == "autonomy"` and not one of
them had learned about `worker`. Worker turns arrive through the chat path, so
until 2026-09-10 the sessions the machine ran for itself were:

  * listed in the user's chat history (`/api/sessions`),
  * counted as recent chats on Mission Control's landing tab,
  * titled by the LLM titler on the single-tenant secondary,
  * exported into the daily note as the user's day,
  * fact-extracted into the knowledge graph as things the user said,
  * and recalled back to the model by `session_recall` as the user's own
    conversations.

`sessions_io.is_user_session` fixed that, and #1064 found the second question it
had been quietly answering as well. `is_user_session` is a DENY-list, because a
client it has never heard of must keep receiving its ambient briefs rather than
silently losing them. But the same bool also decided whether a session is
*listed as a conversation* and *exported into the corpus qmd embeds* — and for
that question the generous default is the bug. The three `e2e-harness` automod
smokes and the gate's `canary` turn are not brief-delivery problems (nobody ever
meant to brief them) and they are not conversations; a deny-list could only ever
call them conversations, because their platform is simply absent from it.

So there are now two predicates, and this file pins that they stay apart:

  * `is_user_session(data)` / `NON_USER_PLATFORMS` — may this session receive a
    brief, and may it be "the user's session". Deny-list. Unchanged.
  * `is_conversation_session(name, data)` / `INTERACTIVE_PLATFORMS` — is this a
    conversation a human will read, and therefore listed and embedded.
    Allow-list, and it refuses a four-part id whatever its platform says.

The literal is what this file greps for, because a seventh reader written next
month is exactly how the old shape comes back — and it comes back silently,
since a background session that leaks into the history looks like a session.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

#: Where the definition lives, and the two places allowed to restate it.
_DEFINITION = ROOT / "app" / "sessions_io.py"
#: The retention sweep is stdlib-only and runs from cron with no venv, so it
#: cannot import the definition. It restates the tuple and this file pins that
#: the two agree, which is the whole point of allowing the exception.
_RESTATES = {ROOT / "scripts" / "groundskeeper" / "retention-sweep.py"}

_LITERAL = re.compile(r'platform["\']?\s*\)?\s*==\s*["\']autonomy["\']')

#: Every package the rule reaches. `scripts/` joined with #1064: the corpus
#: backfill was reader number seven all along — it had its own
#: `platform == "autonomy"`, wrote every `worker` transcript it saw into the
#: collection qmd EMBEDS (469 of them on 2026-09-17), and sat outside the swept
#: roots, so the guard that exists for exactly this class could not see it.
#: Roots swept for a hand-rolled platform check. `scripts/` is here because of
#: the offender that made this item true —
#: `scripts/memory/backfill-session-markdown.py`, which sat outside the old
#: three roots and so sat outside the one guard written for its own class.
_SWEEP_ROOTS = ("app", "agent_mcp", "workers", "scripts")

#: Roots swept for id MINTS. Deliberately narrower: `scripts/` also holds
#: legitimate *machine* minters (`automod/review.py` writes a four-part review
#: transcript stamped `worker`), and a regex over a string literal cannot see the
#: platform a file stamps four lines later. Those are pinned by name in
#: `test_a_scripts_minter_of_a_background_shape_names_a_machine_platform`.
_MINT_ROOTS = ("app", "agent_mcp", "workers")


def _sources(roots=_SWEEP_ROOTS, base=ROOT):
    """Every `.py` under `roots`, walked from `base`.

    `base` is a parameter so the positive-control test can run THIS walker —
    roots, skip rules and all — against a planted tree instead of writing the plant
    into the checkout, which pytest under 8 xdist workers makes visible to every
    sibling test that sweeps `scripts/`. A control that swept a tree hand-built in
    the test would prove nothing about the one that guards the real code, so this
    is the same generator, not a copy of its logic.
    """
    for pkg in roots:
        for path in (base / pkg).rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            yield path



def test_nobody_hand_rolls_the_autonomy_platform_check():
    offenders = []
    for path in _sources():
        if path == _DEFINITION or path in _RESTATES:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for i, line in enumerate(text.splitlines(), 1):
            if _LITERAL.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{i}")
    assert not offenders, (
        "hand-rolled platform checks — use `sessions_io.is_user_session` so a "
        "new non-user platform is excluded everywhere at once: "
        + ", ".join(offenders)
    )


def test_a_late_browser_session_is_still_distilled(tmp_path, monkeypatch):
    """#1271 reads `platform` past the 8 KB head now. That must exclude a late
    `worker` and keep a late `browser` — the Chrome side panel is a human."""
    import os
    import time
    from workers.sources import session_distill as SD

    monkeypatch.setattr(SD, "SESSIONS_DIR", tmp_path)
    p = tmp_path / "20260916_140210_iv9f8e.json"
    p.write_text(json.dumps({"id": p.stem, "messages": [
        {"role": "user", "content": "q" * 20000}], "platform": "browser"}),
        encoding="utf-8")
    old = time.time() - 7200
    os.utime(p, (old, old))
    assert SD._session_platform(p) == "browser"
    assert SD._eligible(p, p.stat().st_mtime, time.time()) == (True, "")


def test_the_definition_covers_both_background_platforms():
    from app.sessions_io import NON_USER_PLATFORMS, is_user_session

    assert NON_USER_PLATFORMS == frozenset({"autonomy", "worker"})
    assert not is_user_session({"platform": "autonomy"})
    assert not is_user_session({"platform": "worker"})
    # A missing platform is the web UI. Every session that predates the field
    # reads that way, and so does a chat session mid-creation.
    assert is_user_session({})
    assert is_user_session({"platform": "mission-control"})
    # A platform this list has never heard of is a USER session, deliberately:
    # a deny-list, so a new client keeps receiving its briefs rather than
    # silently losing them.
    assert is_user_session({"platform": "some-future-client"})


def test_the_retention_sweep_agrees_with_the_definition():
    """It cannot import — stdlib-only, no venv under cron — so it restates.
    A restatement that drifts would archive real conversations on the
    background schedule, or keep background runs for three months."""
    from app.sessions_io import NON_USER_PLATFORMS

    text = (ROOT / "scripts" / "groundskeeper" / "retention-sweep.py").read_text()
    m = re.search(r"NON_USER_PLATFORMS\s*=\s*\((.*?)\)", text, re.DOTALL)
    assert m, "retention-sweep.py no longer restates NON_USER_PLATFORMS"
    assert set(re.findall(r'"([a-z_-]+)"', m.group(1))) == set(NON_USER_PLATFORMS)


def test_every_reader_that_used_to_hand_roll_it_now_calls_a_helper():
    """Named individually, because a file that dropped the check altogether also
    passes a clean grep. Since #1064 the six readers split across two
    predicates, so the requirement is "calls one of them", not "calls the old
    one" — which one each file must call is pinned per-file below.
    """
    for rel in ("app/routers/sessions.py", "app/routers/dashboard.py",
                "app/session_titles.py", "agent_mcp/session.py",
                "app/post_capture.py", "app/routers/mc_ui.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert ("is_user_session" in text
                or "is_conversation_session" in text), f"{rel} no longer filters at all"


def test_the_chat_readers_name_the_allow_list_predicate_and_the_others_do_not():
    """Which predicate each reader calls, per file.

    "Some helper is called" would still be true with every reader back on the
    delivery deny-list — the state that leaked 3 `e2e-harness` automod smokes
    (93, 203 and 134 messages) into the chat history AND into the corpus qmd
    embeds. Four readers decide what a human sees or which corpus a transcript
    lands in; those must name `is_conversation_session`. `session_recall`
    (agent_mcp/session.py) is one of them since 2026-11-10: which past chats it
    searches is a chat-membership question, and the deny-list let an
    unclassified machine platform (`canary`, `e2e-harness`) be recalled as the
    user's own words. The titler answers the delivery question and must NOT have
    been moved, because a background run still gets titled.
    """
    for rel in ("app/routers/sessions.py", "app/routers/dashboard.py",
                "app/routers/mc_ui.py", "app/post_capture.py",
                "agent_mcp/session.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "is_conversation_session(" in text, (
            f"{rel} decides chat membership or corpus placement with the "
            f"delivery deny-list again — the leak #1064 is about")
    for rel in ("app/session_titles.py",):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "is_user_session(" in text, (
            f"{rel} answers the delivery question with the listing predicate: a "
            f"background run keeps its title, and is still never 'the user's session'")


# ── The filename fast path ─────────────────────────────────────────────

def test_a_background_id_is_recognisable_without_opening_the_file():
    from app.sessions_io import is_background_session_name

    assert is_background_session_name("20260910_120001_autocode_9f2a.json")
    assert is_background_session_name("20260910_120001_autonomy_9f2a")
    # A chat id has three parts.
    assert not is_background_session_name("20260910_120001_9f2a1c.json")
    # And anything this rule does not recognise is read as a chat and then
    # classified by its `platform` — one wasted read. The opposite error would
    # hide a real conversation from the history list.
    assert not is_background_session_name("notes")
    assert not is_background_session_name("bench_baseline_1788_x_y")


def test_no_user_session_creator_mints_a_background_shaped_id():
    """The chat listing and the recent-chats panel skip a four-part id WITHOUT
    opening it, so for that shape the name is the whole decision, not a hint.
    That is safe only while nothing that creates a user session mints one, so
    the creators are pinned here rather than trusted. A future producer that
    named a user session in four parts would vanish from the history, and
    nothing would say so.
    """
    import uuid
    from datetime import datetime
    from app.sessions_io import (is_background_session_name,
                                 new_background_session_id)

    # Every `session_id = f"..."` mint in the packages this file sweeps. Two
    # today: one in the chat router (the sync `POST /api/message` was the
    # second, deleted by P13.6), one in POST /api/sessions/create. A third is a
    # new creator, and it has to be looked at before it is allowed.
    mints = []
    for path in _sources(_MINT_ROOTS):
        text = path.read_text(encoding="utf-8", errors="replace")
        for i, line in enumerate(text.splitlines(), 1):
            if re.search(r'session_id\s*=\s*f["\']', line):
                mints.append(f"{path.relative_to(ROOT)}:{i}")
    assert len(mints) == 2, mints

    # The chat path: `<ts>_<6 hex>`, three parts.
    router = (ROOT / "app" / "routers" / "messages.py").read_text()
    chat_mint = ('session_id = f"{datetime.now():%Y%m%d_%H%M%S}_'
                 '{uuid.uuid4().hex[:6]}"')
    assert router.count(chat_mint) == 1
    assert not is_background_session_name(
        f"{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}")

    # POST /api/sessions/create — the Inner Voice "+ new chat" button and the
    # right-hand chat sidebar: `<ts>_iv<4 hex>`, three parts. Pinned against the
    # running endpoint by
    # `test_the_create_endpoint_still_mints_a_three_part_id` below, and its
    # written file by tests/test_api_contracts.py.
    create = (ROOT / "app" / "routers" / "sessions.py").read_text()
    assert 'suffix = "iv" + secrets.token_hex(2)' in create
    assert 'session_id = f"{ts}_{suffix}"' in create

    # And the one mint that is supposed to be four parts, is.
    assert is_background_session_name(new_background_session_id("autocode"))
    assert is_background_session_name(new_background_session_id("autonomy"))


def test_no_session_id_mint_formats_its_prefix_in_utc():
    """#1154: one minter wrote the `YYYYMMDD_HHMMSS` prefix in UTC and three in
    local time, so the prefix could not be read as a date by anybody. Local is
    the convention `ef294bf` chose; a UTC `strftime` of that shape anywhere a
    session id is minted is the holdout coming back."""
    utc_prefix = re.compile(
        r'(utcnow\(\)|now\((tz=)?(_dt\.)?timezone\.utc\)|gmtime\(\))'
        r'[^\n]*%Y%m%d_%H%M%S')
    # The files that mint a session id: every `session_id = f"..."` site the
    # scan above counts, plus `new_background_session_id`'s module. A run id
    # (`workers/queue.py::new_run_id`) is not a session id and keeps its clock.
    offenders = []
    for path in _sources(_MINT_ROOTS):
        text = path.read_text(encoding="utf-8", errors="replace")
        if not (re.search(r'session_id\s*=\s*f["\']', text)
                or "def new_background_session_id" in text):
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if utc_prefix.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{i}: {line.strip()}")
    assert offenders == []
    create = (ROOT / "app" / "routers" / "sessions.py").read_text()
    assert 'ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")' in create


def test_the_id_prefix_convention_is_stated_where_ids_are_minted():
    from app.sessions_io import new_background_session_id
    doc = (new_background_session_id.__doc__ or "").lower()
    assert "local" in doc
    assert "label" in doc and "not a timestamp" in doc


async def test_the_create_endpoint_still_mints_a_three_part_id(tmp_path,
                                                              monkeypatch):
    """The shape rule, checked against the endpoint rather than its source text.

    The scan above pins the literal; this one crosses the HTTP boundary, because
    a mint that only looks right in the file is the failure that matters —
    `is_background_session_name` is decided from the *filename* before the JSON
    is opened, so a four-part id minted here would hide a live user conversation
    from `/api/sessions` entirely. Written file, response body, the name rule and
    the listing all have to agree on the same id.
    """
    import json

    import httpx

    import server
    from app.routers import sessions as sessions_router
    from app.sessions_io import is_background_session_name

    monkeypatch.setattr(sessions_router, "SESSIONS_DIR", tmp_path)
    # A host zone far from UTC, so a UTC-minted prefix cannot pass as local
    # (#1154). Set by hand rather than monkeypatch, because the zone has to be
    # restored and re-`tzset` here, not at teardown.
    import os as _os
    import time as _time
    from datetime import datetime, timedelta
    saved_tz = _os.environ.get("TZ")
    _os.environ["TZ"] = "America/Los_Angeles"
    _time.tzset()
    try:
        before = datetime.now() - timedelta(seconds=2)
        transport = httpx.ASGITransport(app=server.app, client=("127.0.0.1", 9999))
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://lloyd-test") as client:
            created = await client.post("/api/sessions/create",
                                        json={"inner_voice": True})
            assert created.status_code == 200, created.text
            body = created.json()
            listed = {s["id"] for s in
                      (await client.get("/api/sessions")).json()["sessions"]}
        after = datetime.now() + timedelta(seconds=2)
    finally:
        if saved_tz is None:
            _os.environ.pop("TZ", None)
        else:
            _os.environ["TZ"] = saved_tz
        _time.tzset()

    session_id = body["session_key"]
    minted = datetime.strptime(session_id[:15], "%Y%m%d_%H%M%S")
    assert before <= minted <= after, (
        f"prefix {session_id[:15]} is not local time ({before:%H:%M:%S}-{after:%H:%M:%S})")
    assert session_id == body["session_id"]
    assert re.fullmatch(r"\d{8}_\d{6}_iv[0-9a-f]{4}", session_id), session_id
    assert not is_background_session_name(session_id + ".json")
    assert session_id in listed, "a chat created here vanished from the history"
    written = json.loads((tmp_path / f"{session_id}.json").read_text())
    assert written["session_id"] == written["id"] == session_id
    assert written["platform"] == "mission-control", (
        "a stub that is not a user session would be listed by name and then "
        "classified away by its platform")


# ── One writer, one write path ───────────────────────────────────────────

#: The router that serves `/api/sessions*`, and the two things a second writer
#: needs in order to exist: a write of its own, and no call to the helper.
_SESSIONS_ROUTER = ROOT / "app" / "routers" / "sessions.py"

#: Every way this module could put bytes on disk. `write_text`/`write_bytes`
#: truncate in place, `atomic_write_text` is the one allowed form and lives in
#: `sessions_io`, and an `open(..., "w")` is the same truncate with more steps.
_WRITE_CALL = re.compile(
    r"\.(?:write_text|write_bytes|atomic_write_text)\s*\("
    r"|\bopen\([^)]*[\"'][wax]")


def test_the_sessions_router_writes_no_session_file_itself():
    """#1275 clause 1: `POST /api/sessions/create` creates through `sessions_io`.

    Until 2026-09-20 that endpoint built its own dict and wrote it with a bare
    `write_text`, so the sessions it minted — ~150 of them on 2026-09-19 —
    carried no `id` and no `source`, while `sessions_io.create_session`, the
    helper whose own docstring opens "one writer for every session", guaranteed
    both. A second writer leaves no other trace: the file simply looks slightly
    different, and each reader that trusts a guaranteed key misjudges those
    sessions quietly. Hence a source scan — it fails at the shape, not one poll
    after a torn write.

    The scan is whole-module on purpose. `app/routers/sessions.py` answers
    questions about sessions and delegates every write; a write appearing here
    at all is the thing to notice, and there were none before the endpoint was
    added. Creation must still be reachable: the module has to name the helper.
    """
    source = _SESSIONS_ROUTER.read_text(encoding="utf-8")
    offenders = [f"{_SESSIONS_ROUTER.relative_to(ROOT)}:{i}"
                 for i, line in enumerate(source.splitlines(), 1)
                 if _WRITE_CALL.search(line)]
    assert not offenders, (
        "the sessions router writes a file itself; create through "
        "sessions_io.create_session so one field set and one atomic write "
        "decide what a session JSON holds: " + ", ".join(offenders))
    assert "sessions_io.create_session(" in source, (
        "nothing in this module creates a session through the shared helper")


# ── The one prose copy of the rule ─────────────────────────────────────

#: The endpoint that answers "which session is the user looking at?" for every
#: ambient producer (`agent_mcp/ambient.py` resolves through it).
_ACTIVE_ROUTE = "app/routers/sessions.py"


def _active_endpoint_doc():
    from app.routers.sessions import get_active_session_endpoint

    return get_active_session_endpoint.__doc__ or ""


def _flat(text: str) -> str:
    """Collapse runs of whitespace, so the prose is pinned but its wrapping is
    not — re-indenting a docstring is not a finding."""
    return " ".join(text.split())


def test_the_active_session_doc_states_the_deny_list_not_an_allow_list():
    """`/api/sessions/active` is the text an operator reads when a producer
    reports "no active user session", and the text an editor edits against.

    Its docstring described the pre-2026-09-07 rule — resolve to the most
    recent `platform: mission-control` session, exclude only `platform:
    autonomy` — while `app.sessions_io` had been a deny-list since `1a7d50e`
    excluded `worker` as well. The contradiction outlived the change because
    the commit that introduced the deny-list added a 409 guard to the inject
    endpoint and never touched this prose, and it had already been extracted
    verbatim into the knowledge graph. Editing to the doc would re-narrow the
    rule to one client, and the behaviour tests would only catch it if they
    were edited too. So what the docstring may NOT contain is pinned, in the
    file that already owns "one definition of who is reading this session".
    """
    doc = _active_endpoint_doc()
    source = (ROOT / _ACTIVE_ROUTE).read_text(encoding="utf-8")

    # Clause 1: no allow-list is reconstructable — from the docstring, and
    # from anywhere else in the module.
    assert "platform: mission-control" not in source
    assert "Explicitly excludes" not in source
    assert "mission-control" not in doc, (
        "the endpoint docstring names a platform again; it defers to "
        "`is_user_session` / `NON_USER_PLATFORMS` instead"
    )


def test_the_active_session_doc_defers_to_the_one_definition():
    """Clause 2: the prose says where the decision lives and that BOTH rules
    run it — the in-memory hint and the mtime scan — so neither reads as an
    unconditional shortcut to the last session that touched."""
    doc = _flat(_active_endpoint_doc())
    # Identifiers are matched as written; prose is matched case-insensitively,
    # because "Both rules apply" and "both rules apply" are the same sentence.
    low = doc.lower()

    assert "is_user_session" in doc
    assert "NON_USER_PLATFORMS" in doc
    assert "both rules" in low
    assert "in-memory" in low and "mtime" in low
    # Both excluded platforms are named, so a reader who only skims the
    # endpoint learns that `worker` is not the user either — that is the half
    # the old prose got wrong and the half the 2026-09-07 brief missed.
    assert "worker" in low and "autonomy" in low
    # And the direction of the list, because "excluded platforms" alone reads
    # the same as an allow-list to anyone typing the next edit.
    assert "deny-list" in low
    assert "eligible" in low


def test_the_active_session_doc_keeps_the_operational_facts():
    """Clause 3: what a producer actually needs from this text — how stale is
    too stale, and what a null answer means. Rewriting prose about platforms
    must not drop them with the platform names."""
    doc = _flat(_active_endpoint_doc())
    low = doc.lower()

    assert "24h" in low, "the recency window on rule 2 went missing"
    assert '{"session_id": null}' in low
    assert "skip injection" in low


# ── Two questions, two predicates (#1064) ───────────────────────────────────
#
# `is_user_session` answers "may this session receive a brief", and its generous
# default is deliberate. The readers below answer "is this a conversation a human
# will read" — for which that same default IS the defect, because a listed
# session is also exported into the corpus qmd embeds and later recalled as
# something the user discussed. A deny-list cannot answer the second question at
# all: an unclassifiable platform is exactly what a new client invents, and a
# deny-list files it under "human". So `is_conversation_session` is an
# allow-list, and it also refuses a four-part id whatever its platform says.

def test_there_are_two_lists_and_the_new_one_is_an_allow_list():
    from app import sessions_io

    assert sessions_io.INTERACTIVE_PLATFORMS == frozenset(
        {"mission-control", "browser"}
    ), ("the platforms that name a surface a person reads their own conversation "
        "on: the web UI, and the Chrome side panel whose transcripts carry "
        "browser_metadata and 2-375 messages each")
    # Not complements, and the gap between them is the whole point. `e2e-harness`
    # (3 automod smokes, 93/203/134 messages) and `canary` (the gate's one
    # synthetic turn) sit in NEITHER list on disk today.
    assert not (sessions_io.INTERACTIVE_PLATFORMS & sessions_io.NON_USER_PLATFORMS)
    for unclassified in ("e2e-harness", "canary", "a-client-nobody-has-named"):
        assert sessions_io.is_user_session({"platform": unclassified}) is True, (
            f"{unclassified} must stay eligible for briefs — replacing the "
            f"deny-list with the allow-list would cut a new client off silently")
        assert sessions_io.is_conversation_session(
            "20260921_101112_abc123", {"platform": unclassified}) is False, (
            f"{unclassified} must not be filed as a human conversation by "
            f"default; widening INTERACTIVE_PLATFORMS is the way to say it is")


def test_a_four_part_id_is_never_a_conversation_whatever_its_platform():
    from app.sessions_io import is_conversation_session, is_user_session

    orphan = {"platform": "mission-control"}
    assert is_user_session(orphan) is True
    # The two predicates MUST disagree on this shape. 12 sessions on disk are
    # exactly it; the chat listings skip a four-part name unread, so a parsed
    # path that called them conversations would leave them in no listing at all.
    assert is_conversation_session("20260917_105134_autocode_029c", orphan) is False
    assert is_conversation_session("20260917_105134_029c", orphan) is True
    # A chat-shaped name with no platform is the pre-field web UI and stays a
    # conversation, or history that predates the field vanishes from the tab.
    assert is_conversation_session("20260916_135908_abc123", {}) is True
    # ...while a background-shaped name with no platform is a machine run.
    assert is_conversation_session("20260916_135908_autotriage_3674", {}) is False


@pytest.mark.anyio
async def test_the_two_listings_partition_the_directory(tmp_path, monkeypatch):
    """Every session lands in exactly one listing: never both, never neither.

    Through the HTTP boundary, because the two halves are written separately
    there — the chat listing skips a four-part name UNREAD, the background
    listing then dropped anything user-labelled — and a four-part id stamped
    `mission-control` fell into the seam. 12 of them were on disk when triage
    counted, newest `20260917_105134_autocode_029c`, and no single-endpoint unit
    test could see the gap.
    """
    import httpx

    import server
    from app.routers import sessions as sessions_router

    monkeypatch.setattr(sessions_router, "SESSIONS_DIR", tmp_path)

    def _write(sid: str, platform: str) -> str:
        body = {"session_id": sid, "title": sid, "messages": []}
        if platform:
            body["platform"] = platform
        (tmp_path / f"{sid}.json").write_text(json.dumps(body), encoding="utf-8")
        return sid

    humans = [
        _write("20260916_135908_abc123", "mission-control"),
        _write("20260916_140210_iv9f8e", "browser"),
        _write("20260916_140311_77aa55", ""),        # predates the platform field
    ]
    machines = [
        _write("20260916_140412_def456", "worker"),
        _write("e2e_selfmod_1788756141", "e2e-harness"),
        _write("canary_1757526350_a1b2c3", "canary"),
        _write("20260916_150000_autonomy_ab12", "autonomy"),
        _write("20260917_105134_autocode_029c", "mission-control"),   # the orphan
        _write("20260917_104051_autocode_f9fe", ""),                  # orphan, no platform
    ]

    app = server.app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        chats = {s["id"] for s in (await client.get("/api/sessions")).json()["sessions"]}
        bg = {s["id"] for s in
              (await client.get("/api/background/sessions")).json()["sessions"]}

    assert chats == set(humans), (
        f"chat listing leaked {sorted(chats - set(humans))} and lost "
        f"{sorted(set(humans) - chats)}: the e2e-harness and canary runs must "
        f"leave it, while the 144 mission-control and 54 browser rows on disk "
        f"today (2026-09-21) must all stay")
    assert set(machines) <= bg, f"machine runs in no listing: {sorted(set(machines) - bg)}"
    assert not (chats & bg), (
        f"in both listings: {sorted(chats & bg)} — a session in both is the same "
        f"defect as one in neither, seen from the other side")


def test_the_landing_panel_and_both_tab_summaries_apply_the_same_predicate(tmp_path, monkeypatch):
    """Three more readers of the same directory, each with its own old opinion.

    Called directly rather than over HTTP (the dashboard panel needs a dozen
    unrelated sections to serialise), which still catches the defect — the defect
    was always which predicate each file chose. `mc_ui._summarize_background` is
    the one that mattered most: it skipped every four-part name unread AND then
    dropped anything user-labelled, so the orphan sessions were invisible to the
    model's own picture of the Background tab as well as to the tab itself.
    """
    from app.routers import dashboard as dash
    from app.routers import mc_ui

    monkeypatch.setattr("app.paths.SESSIONS_DIR", tmp_path)   # dash imports it per call
    monkeypatch.setattr(mc_ui, "SESSIONS_DIR", tmp_path)

    def _write(sid: str, platform: str):
        body = {"session_id": sid, "title": sid, "messages": []}
        if platform:
            body["platform"] = platform
        (tmp_path / f"{sid}.json").write_text(json.dumps(body), encoding="utf-8")

    _write("20260916_135908_abc123", "mission-control")
    _write("20260916_140210_iv9f8e", "browser")
    _write("e2e_selfmod_1788756141", "e2e-harness")
    _write("20260917_105134_autocode_029c", "mission-control")   # the orphan
    human_ids = {"20260916_135908_abc123", "20260916_140210_iv9f8e"}

    recent = {r["session_id"] for r in dash._scan_recent_sessions()}
    assert recent == human_ids, f"the landing tab's recent chats said {sorted(recent)}"

    chats = {s["id"] for s in mc_ui._summarize_chat()["recent_sessions"]}
    bgs = {s["id"] for s in mc_ui._summarize_background()["recent"]}
    assert chats == human_ids, f"the model was told the Chat tab holds {sorted(chats)}"
    assert bgs == {"e2e_selfmod_1788756141", "20260917_105134_autocode_029c"}, (
        f"the model was told the Background tab holds {sorted(bgs)}; the orphan "
        f"belongs there and was previously counted as neither chat nor background")


def test_the_markdown_export_chooses_the_corpus_the_platform_earns(tmp_path, monkeypatch):
    """Which corpus qmd embeds is decided by the allow-list, not the deny-list.

    `agent-services/scripts/qmd-watcher.sh` watches `_pipeline/vault-derived/
    sessions` and feeds it to `qmd update`/`embed`, so anything written there is
    later recalled as something the user discussed. Before #1064 the export
    asked the delivery question, which put the 3 `e2e-harness` automod smokes —
    ~430 messages of round transcripts — and every four-part `mission-control`
    orphan into the embedded corpus.
    """
    from app import post_capture

    chat_corpus = tmp_path / "sessions"
    bg_corpus = tmp_path / "sessions-background"
    monkeypatch.setattr(post_capture, "VAULT_SESSIONS_DIR", chat_corpus)
    monkeypatch.setattr(post_capture, "VAULT_BACKGROUND_SESSIONS_DIR", bg_corpus)

    def _data(sid, platform):
        return {
            "session_id": sid, "platform": platform,
            "created_at": "2026-09-21T00:00:00",
            "messages": [
                {"role": "user", "content": "what did the review rung say about it?"},
                {"role": "assistant", "content": "it refused the commit and named the clause."},
            ],
        }

    human = post_capture._export_session_markdown(
        "20260921_101112_abc123", _data("20260921_101112_abc123", "mission-control"))
    smoke = post_capture._export_session_markdown(
        "e2e_selfmod_1788756141", _data("e2e_selfmod_1788756141", "e2e-harness"))
    orphan = post_capture._export_session_markdown(
        "20260917_105134_autocode_029c", _data("20260917_105134_autocode_029c", "mission-control"))

    assert human is not None and str(human).startswith(str(chat_corpus)), (
        f"a mission-control chat must stay in the embedded corpus, got {human}")
    for path, what in ((smoke, "an e2e-harness smoke"), (orphan, "a four-part orphan")):
        assert path is not None and str(path).startswith(str(bg_corpus)), (
            f"{what} was written into the corpus qmd embeds at {path}")


@pytest.mark.anyio
async def test_a_background_shaped_turn_on_the_chat_path_is_not_stamped_a_chat(tmp_path, monkeypatch):
    """The lazy create is the minter, and the old guard could not see it.

    `tests/test_uptake.py` pins that `_save_session_meta` defaults to
    `mission-control` for a chat-shaped id — correct, and the reason: the web UI
    posts a message before `POST /api/sessions` has run. Reached with a
    four-part id the same line minted an invisible session instead; three of the
    12 orphans were minted that way on 2026-09-17 alone, so the leak was live the
    day triage measured it. The endpoint's `platform` now threads down here, and
    the four-part shape overrides even an interactive-looking value.
    """
    from app import sessions_io

    monkeypatch.setattr(sessions_io, "SESSIONS_DIR", tmp_path)

    await sessions_io._save_session_meta(
        "20260921_101112_autocode_abcd", "primary", "hi", platform="mission-control")
    await sessions_io._save_session_meta(
        "20260921_101113_ef5678", "primary", "hi", platform="mission-control")
    await sessions_io._save_session_meta(
        "20260921_101114_autotriage_99aa", "primary", "hi")

    stamped = {p.stem: json.loads(p.read_text(encoding="utf-8")).get("platform")
               for p in tmp_path.glob("*.json")}

    assert stamped["20260921_101113_ef5678"] == "mission-control", (
        "a three-part lazy create must stay a chat — test_uptake.py pins that default")
    for four_part in ("20260921_101112_autocode_abcd", "20260921_101114_autotriage_99aa"):
        assert stamped[four_part] != "mission-control", (
            f"{four_part} was stamped mission-control by the lazy create, which is "
            f"how a live run becomes invisible to both listings")
        assert sessions_io.is_user_session({"platform": stamped[four_part]}) is False


#: What the worker's loopback POST must carry, and what the backend must file it
#: as. Kept a tuple so the two assertions below cannot drift apart from each other.
WORKER_SEAM_PLATFORM = "worker"


@pytest.mark.anyio
async def test_the_worker_s_loopback_post_arrives_with_its_platform(tmp_path, monkeypatch):
    """The worker → backend hop is a process boundary, and this pins the wire.

    `workers/sources/_common.py:729` builds a JSON body, POSTs it to
    `127.0.0.1:8080/api/message/stream`, and `app/routers/messages.py` reads
    `data.get("platform")` out of that body and hands it to
    `sessions_io._save_session_meta`. The earlier commit at this item added the
    field and a test that `_save_session_meta` honours it, and the review rung
    refused both: a test that calls the sink with a value is not a test that the
    source sends one, so the field could be dropped from the payload, renamed on
    either side, or stripped by a future body-builder and every test here would
    stay green while the orphan class came back.

    So both real sides run, across a real serialization. `run_prompt_in_session`
    executes unpatched — its payload build, `new_worker_session`, the httpx stream
    and the SSE parser — and only its transport is swapped, onto the ASGI app, so
    the body is encoded to bytes, decoded by FastAPI, and validated by the endpoint
    exactly as over loopback. The backend then does its real lazy create. What is
    patched is the agent turn and the machine-level writes it would perform; see
    the notes at each patch.

    And the fault is reproduced, not assumed: `create_session` is wrapped so the
    file it writes disappears before the POST, which is the exact state the payload
    exists for — a worker whose session file is gone by the time the turn arrives.
    Without that, the endpoint finds a file, copies its platform forward, and never
    exercises either branch.

    Two legs, because the field is only half-visible on either side alone. For a
    four-part id the endpoint classifies by SHAPE — the create branch stamps
    `worker` whatever the body says — so the file alone cannot show the body
    arriving; leg 1 reads the serialised bytes and catches the field going missing
    at the source. For a chat-shaped id there is no shape to fall back on and the
    body is the only evidence, so leg 2 replays the same bytes under a chat-shaped
    id and catches the endpoint stop forwarding it. Together they cover both ends of
    the hop; either alone leaves one side free to regress.
    """
    import httpx

    import app.config
    import server
    import workers.sources._common as common
    from app import sessions_io
    from app.routers import automod as automod
    from app.routers import messages as messages

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(sessions_io, "SESSIONS_DIR", sessions)

    # Reproduce the fault: the id is minted, its file is not there when the POST
    # lands. A collaborator's side effect is removed; no code under test is patched.
    real_create = sessions_io.create_session

    def _mint_without_leaving_a_file(*a, **k):
        sid = real_create(*a, **k)
        (sessions / f"{sid}.json").unlink(missing_ok=True)
        return sid

    monkeypatch.setattr(sessions_io, "create_session", _mint_without_leaving_a_file)

    sent: list[dict] = []

    class _Recording(httpx.AsyncBaseTransport):
        """Delegates to the ASGI app and keeps the bytes that crossed it.

        The recorded value is `json.loads(request.content)`: the payload after the
        worker serialised it, which is the only thing the backend can read. Reading
        `payload` off a patched-in-memory object instead would let a field be
        dropped by the serialiser, renamed by a future `json=`, or stripped by a
        body-builder, and this test would stay green while the orphan class came
        back — which is exactly the gap the review rung named.
        """

        def __init__(self, inner):
            self._inner = inner

        async def handle_async_request(self, request):
            if request.url.path.endswith("/message/stream"):
                sent.append(json.loads(request.content))
            return await self._inner.handle_async_request(request)

    class _AsgiOnlyClient(httpx.AsyncClient):
        """Every client in this test talks to the ASGI app, never to a port.

        Patched globally rather than on the caller because the backend opens its
        own clients while the request is being served — including the model engine
        call the aborted turn attempts — and an engine call must fail loudly
        instead of reaching a GPU. That is also what keeps this test honest as a
        process-boundary test: nothing on either side can shortcut the wire.
        """

        def __init__(self, *a, **k):
            k["transport"] = _Recording(httpx.ASGITransport(app=server.app))
            k["base_url"] = "http://asgi"
            super().__init__(*a, **k)

    import httpx as _httpx_module
    monkeypatch.setattr(_httpx_module, "AsyncClient", _AsgiOnlyClient)
    monkeypatch.setattr(app.config, "service_url",
                        lambda *a, **k: "http://asgi")

    # The agent turn the endpoint would otherwise run on this machine. `enqueue_turn`
    # is the handoff to the session queue; the stub plays the consumer's part — it
    # closes the turn the way a finished turn is closed (`done`, then the sentinel)
    # — so the SSE the worker reads is well-formed and nothing reaches a model.
    # Everything up to and including `_save_session_meta`, the write whose value is
    # in question, runs unpatched and in the real order.
    async def _turn_finished_elsewhere(_sid, turn, *a, **k):
        await turn.events.put({"event": "done", "data": {
            "response": "stubbed: no model was called", "stop_reason": "end_turn",
            "num_turns": 1, "session_id": _sid}})
        await turn.events.put(None)
        return turn

    monkeypatch.setattr(messages, "enqueue_turn", _turn_finished_elsewhere)
    # Transcript persistence, which is the same write `post_capture`'s own test
    # stubs out: here it would file markdown under the real vault corpora.
    async def _no_persist(*a, **k):
        return None

    monkeypatch.setattr(messages, "_post_session_capture", _no_persist)
    monkeypatch.setattr(automod, "drain_active", lambda: False)

    out = await common.run_prompt_in_session(
        "classify the turn you are about to run", title="seam probe",
        source="autotriage", timeout_seconds=25.0)

    sid = out["session_id"]
    assert sessions_io.is_background_session_name(sid), (
        f"{sid} is not four-part, so this no longer crosses the seam that matters")
    path = sessions / f"{sid}.json"
    assert path.exists(), (
        "the backend never filed the session the worker POSTed for, so the "
        "platform assertion below could not have anything to read")
    filed = json.loads(path.read_text(encoding="utf-8"))
    assert sessions_io.is_user_session(filed) is False, (
        "the filed session reads as a human conversation, which is the whole "
        "defect this item is about")

    # Leg 1 — the SOURCE. What the worker actually put on the wire, after its own
    # serialisation. This is the half a test of `_save_session_meta` cannot see, and
    # it is the half that can silently regress: the shape rule below means the
    # four-part file says `worker` whether or not the body carries the field, so
    # nothing else in this file, or anywhere, notices the field going missing.
    assert sent, "the worker never reached /api/message/stream, so nothing crossed"
    body = sent[0]
    assert body.get("platform") == WORKER_SEAM_PLATFORM, (
        f"the POST body carries platform={body.get('platform')!r}, not "
        f"{WORKER_SEAM_PLATFORM!r}. The file above still reads "
        f"{filed.get('platform')!r} because a four-part id is stamped by shape, so "
        f"this is invisible everywhere else: the body is how a session that ALREADY "
        f"exists keeps its identity, and how a chat-shaped turn is classified at "
        f"all (leg 2, next) — `app/routers/messages.py` reads only this field")
    assert body.get("session_id") == sid, (
        "the body's session_id is not the id the worker minted, so the seam moved")

    # Leg 2 — the SINK, given those same bytes. A chat-shaped id has no shape to
    # fall back on: `worker` reaching the file is proof the endpoint read the body
    # and forwarded it. Drop `platform=data.get("platform")` from the endpoint and
    # this lands `mission-control`, which is a machine turn filed into the corpus
    # qmd embeds.
    chat_shaped = "20260921_000000_seam01"
    async with httpx.AsyncClient() as client:
        again = await client.post("/api/message/stream",
                                 json={**body, "session_id": chat_shaped})
    assert again.status_code == 200, f"the replayed body was refused: {again.status_code}"
    chat_filed = json.loads(
        (sessions / f"{chat_shaped}.json").read_text(encoding="utf-8"))
    assert chat_filed.get("platform") == WORKER_SEAM_PLATFORM, (
        f"a machine turn that named itself {WORKER_SEAM_PLATFORM!r} in its body was "
        f"filed as {chat_filed.get('platform')!r}: the endpoint stopped forwarding "
        f"the field, and a chat-shaped id defaults to a human conversation")


@pytest.mark.anyio
async def test_the_create_endpoint_refuses_a_platform_it_cannot_classify(tmp_path, monkeypatch):
    """`platform` is a choice from a list, not free text.

    It was `isinstance(platform, str)` and then stored verbatim, which is how
    `browser` and `e2e-harness` got minted at all. Rejecting an unknown word is
    the honest answer precisely because `is_user_session`'s default is generous:
    the endpoint must not be the place that quietly decides a new client is
    human. Existing senders keep working — the Chrome side panel posts `browser`
    (`chrome-extension/src/background/lloyd-client.ts`, `createBrowserSession`),
    the workers post `worker`, autonomy posts `autonomy`, and the four-part mint
    in the endpoint
    is unchanged (`<ts>_iv<4hex>`).
    """
    import httpx

    import server
    from app.routers import sessions as sessions_router
    from app.sessions_io import is_background_session_name

    monkeypatch.setattr(sessions_router, "SESSIONS_DIR", tmp_path)
    app = server.app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post("/api/sessions/create",
                              json={"platform": "e2e-harness", "source": "e2e"})
        assert r.status_code == 400, f"unknown platform accepted: {r.status_code} {r.text}"
        assert "e2e-harness" in r.json()["detail"]
        assert "mission-control" in r.json()["detail"], (
            "the refusal must name the real choices, or the caller just guesses again")
        assert not list(tmp_path.glob("*.json")), "a refused create must write nothing"

        for good in ("browser", "worker", "autonomy", "mission-control"):
            r = await client.post("/api/sessions/create", json={"platform": good})
            assert r.status_code == 200, f"{good} rejected: {r.text}"

        r = await client.post("/api/sessions/create", json={"platform": 7})
        assert r.status_code == 400 and "string" in r.json()["detail"]

        r = await client.post("/api/sessions/create", json={})
        sid = r.json()["session_id"]
        assert not is_background_session_name(sid), f"shape drifted: {sid!r}"
        assert json.loads((tmp_path / f"{sid}.json").read_text())["platform"] == "mission-control"


#: The two client trees that mint a session over HTTP, and therefore the two that
#: can send the create endpoint a word it will refuse. `dist/` is build output —
#: it holds a minified copy of the same call, and sweeping it would pin a bundle
#: nobody edits.
_CLIENT_TREES = ("web/src", "chrome-extension/src")
_CLIENT_PLATFORM_LITERAL = re.compile(
    r"""platform['"]?\s*:\s*['"]([A-Za-z0-9_-]+)['"]""")


def test_every_client_that_names_a_platform_to_the_endpoint_names_a_known_one():
    """The 400 is only safe because every real sender was re-read, not assumed.

    `POST /api/sessions/create` used to accept any string, so a client could send
    anything. It now refuses a word outside `known_platforms()` — which turns a
    silently-mis-classified session into a hard failure at the caller, across a
    process boundary the code graph does not cross and a language this file cannot
    import. That is the right trade, but only if no live sender is newly refused:
    the Chrome side panel posts `browser`
    (`chrome-extension/src/background/lloyd-client.ts`, `createBrowserSession`)
    and Mission Control posts `mission-control` twice, at
    `web/src/components/RightChatSidebar.tsx:199` (`api.createSession`) and
    `web/src/components/pages/InnerVoicePage.tsx:145`. This sweep is the check
    that they still do, so a rename on either side fails HERE, in Python, rather
    than as a side panel that can no longer start a conversation.

    Both directions are asserted: an unknown word the endpoint would refuse is a
    broken client, and a sweep that found nothing is a broken sweep — the empty
    census is the failure mode this item keeps hitting.
    """
    from app.sessions_io import known_platforms

    known = set(known_platforms())
    found: dict[str, set[str]] = {}
    for tree in _CLIENT_TREES:
        root = ROOT / tree
        assert root.is_dir(), f"{tree} is gone, so this sweep cannot see that client"
        for path in root.rglob("*.ts*"):
            words = set(_CLIENT_PLATFORM_LITERAL.findall(
                path.read_text(encoding="utf-8", errors="replace")))
            if words:
                found[str(path.relative_to(ROOT))] = words

    assert found, (
        f"no client sends a `platform` literal any more, so the create endpoint's "
        f"allow-list is unverified against every caller — re-read "
        f"{_CLIENT_TREES} before trusting this pass")
    seen = {w for words in found.values() for w in words}
    assert {"browser", "mission-control"} <= seen, (
        f"clients name only {sorted(seen)}; the two senders this endpoint must "
        f"never refuse are `browser` (the side panel) and `mission-control` "
        f"(the web UI), and one of them has stopped naming itself")
    refused = sorted(seen - known)
    assert not refused, (
        f"{_format_sites(found, refused)} send a platform the create endpoint "
        f"refuses with a 400, so that client cannot mint a session at all. Either "
        f"classify the word in `sessions_io` (interactive, or a machine platform) "
        f"or fix the caller")


def _format_sites(found: dict, wanted) -> str:
    """`web/src/x.tsx:196`-style sites for an assertion message."""
    return ", ".join(f"{rel} ({sorted(words & set(wanted))})"
                     for rel, words in sorted(found.items())
                     if words & set(wanted))


def test_the_backfill_script_classifies_through_the_one_definition(tmp_path, monkeypatch):
    """The corpus backfill is a second writer and must ask the same question.

    Loaded by path the way the retention-sweep test does: `scripts/` is not an
    importable package, which is why this file greps it instead of importing it
    and why this one test does the import by hand. Before #1064 it skipped only
    `platform == "autonomy"` and wrote everything else into the chat corpus — 469
    `worker` exports sat under `_pipeline/vault-derived/sessions/` on 2026-09-17,
    under corpus dates 09-08 through 09-12, i.e. minted after `worker` joined the
    deny-list on 09-07 and never heard about it.

    `export_session` returns `(filename, ok, reason)`, so "which corpus" is read
    off the filesystem: `ok` is True for a machine run (it is exported, to the
    corpus that is not embedded) and the discriminator is the directory.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "backfill_session_markdown",
        ROOT / "scripts" / "memory" / "backfill-session-markdown.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    chat_corpus = tmp_path / "sessions"
    bg_corpus = tmp_path / "sessions-background"
    monkeypatch.setattr(mod, "VAULT_SESSIONS_DIR", chat_corpus)
    monkeypatch.setattr(mod, "VAULT_BACKGROUND_SESSIONS_DIR", bg_corpus)

    def _one(sid: str, platform: str) -> Path:
        src = tmp_path / f"{sid}.json"
        src.write_text(json.dumps({
            "session_id": sid, "platform": platform,
            "created_at": "2026-09-12T13:43:12",
            "messages": [{"role": "user", "content": "please review this diff carefully"},
                         {"role": "assistant", "content": "the gate refused it twice."}],
        }), encoding="utf-8")
        return src

    def _dest(sid: str, platform: str) -> tuple[bool, bool]:
        # `export_session` returns the SOURCE filename as its first element, so
        # which corpus it chose is read off the filesystem, not off the return.
        _name, ok, reason = mod.export_session(_one(sid, platform))
        assert ok, f"{sid} ({platform}) was not exported at all: {reason}"
        in_chat = any(chat_corpus.rglob(f"{sid}.md"))
        in_bg = any(bg_corpus.rglob(f"{sid}.md"))
        return in_chat, in_bg

    # Machine transcripts leave the embedded corpus and join the other one.
    for sid, platform in (("20260912_134312_review_9285", "worker"),
                          ("e2e_selfmod363_1788758995", "e2e-harness"),
                          ("20260917_105134_autocode_029c", "mission-control")):
        in_chat, in_bg = _dest(sid, platform)
        assert in_bg and not in_chat, (
            f"{sid} ({platform}) landed in the corpus qmd embeds; a four-part id "
            f"is refused whatever its platform says")

    # Human transcripts stay where the retrieval corpus is built.
    for sid, platform in (("20260912_140000_abc123", "mission-control"),
                          ("20260912_140100_iv1234", "browser"),
                          ("20260912_140200_9f2a1c", "")):
        in_chat, in_bg = _dest(sid, platform)
        assert in_chat and not in_bg, f"{sid} ({platform or 'no platform'}) left the chat corpus"


def test_the_guard_can_see_the_tree_the_backfill_lives_in():
    """`scripts/` is a swept root now, or this class re-files itself.

    The offender that made this item true sat at
    `scripts/memory/backfill-session-markdown.py:31`, inside a guard whose scan
    roots were `("app", "agent_mcp", "workers")`. A guard whose roots exclude the
    directory the bug lives in reports the entire class as clean.
    """
    assert "scripts" in _SWEEP_ROOTS
    swept = {p.relative_to(ROOT).parts[0] for p in _sources(_SWEEP_ROOTS)}
    assert swept == set(_SWEEP_ROOTS), (
        f"no .py found under {sorted(set(_SWEEP_ROOTS) - swept)} — a swept root "
        f"that holds nothing is a root that stopped existing")


_BACKFILL = "scripts/memory/backfill-session-markdown.py"


def _run_backfill_cli(args):
    """Run the backfill the way its own docstring tells an operator to run it.

    A subprocess, cwd the repo root, the script named by RELATIVE path, and
    `PYTHONPATH` removed — the combination the module docstring promises works. Run
    by path, Python puts `scripts/memory/` on `sys.path` and not the repo root, so
    this is the only shape that exercises the `_import_root_on_path()` insertion
    the script exists to need; the in-process test imports the module with the
    checkout already on the path and so cannot see the import break.
    """
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run([sys.executable, _BACKFILL, *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=300)


def test_the_backfill_command_line_itself_runs_and_classifies(tmp_path):
    """The classification is only one half of the claim; the entry point is the other.

    `test_the_backfill_script_classifies_through_the_one_definition` loads the file
    with `importlib` inside pytest, which asserts the FUNCTION is right and says
    nothing about whether the documented command line still starts: the `sys.path`
    insertion, the module-level `from app.paths`/`from app.sessions_io` imports,
    and `main()`'s own wiring are all outside what an in-process import can see.
    The review rung named exactly that gap on 2026-09-21, and the failure this file
    exists to prevent is a corpus writer that silently stopped running.
    """
    src = tmp_path / "sessions"
    chat_corpus = tmp_path / "chat"
    bg_corpus = tmp_path / "bg"
    src.mkdir()
    for sid, platform in (("20260912_134312_review_9285", "worker"),
                          ("20260917_105134_autocode_029c", "mission-control"),
                          ("20260912_140000_abc123", "mission-control"),
                          ("20260912_140100_iv1234", "browser")):
        (src / f"{sid}.json").write_text(json.dumps({
            "session_id": sid, "platform": platform,
            "created_at": "2026-09-12T13:43:12",
            "messages": [{"role": "user", "content": "Did the command line run?"},
                         {"role": "assistant",
                          "content": "It did, and it classified the transcript the "
                                     "way the two listings classify it."}],
        }), encoding="utf-8")

    r = _run_backfill_cli(["--sessions-dir", str(src),
                           "--chat-dir", str(chat_corpus),
                           "--background-dir", str(bg_corpus)])
    assert r.returncode == 0, (
        f"`python3 {_BACKFILL}` exits {r.returncode} on the documented route.\n"
        f"stdout:\n{r.stdout[-1500:]}\nstderr:\n{r.stderr[-2500:]}")
    # Exit code is the real signal; stderr is scanned for the ONE failure this
    # route is fragile about — `import app` not resolving, which is what the
    # `sys.path` insertion exists for. Other stderr is environmental noise the
    # script correctly passes through: inside a round worktree `app.paths` warns,
    # loudly and on purpose, that every state path it derives is the worktree's.
    for shape in ("Traceback", "ImportError", "ModuleNotFoundError"):
        assert shape not in r.stderr, (
            f"`python3 {_BACKFILL}` reports {shape} on its documented route:\n"
            f"{r.stderr[-2000:]}")
    assert "4 exported" in r.stdout, r.stdout[-800:]

    chat = sorted(p.stem for p in chat_corpus.rglob("*.md"))
    bg = sorted(p.stem for p in bg_corpus.rglob("*.md"))
    assert chat == ["20260912_140000_abc123", "20260912_140100_iv1234"], (
        f"the corpus qmd embeds holds {chat}; a machine run is in it again, or a "
        f"conversation has been pushed out of it")
    assert bg == ["20260912_134312_review_9285", "20260917_105134_autocode_029c"], (
        f"the non-embedded corpus holds {bg}")


def test_the_guard_fires_on_a_hand_rolled_check_added_under_scripts(tmp_path):
    """Positive control: the widened root is load-bearing, not decorative.

    A grep empty against the corpus reads identically whether the rule is
    satisfied or the pattern cannot reach the file — the failure mode this whole
    item is built on. So plant the exact old shape in the tree the backfill lives
    in and require the guard to report it.

    Planted in a tmp tree, not the checkout. The first pass wrote
    `scripts/_platform_guard_canary.py` into the shared source tree for the length
    of the test, and the gate runs pytest under 8 xdist workers — every other test
    that sweeps `scripts/` was reading a tree that one worker had a hand-rolled
    platform check in, and `finally: victim.unlink()` is not a lock: a second
    worker's sweep between the write and the unlink sees the plant and fails on an
    offender it did not plant. A sweep that can be poisoned by a sibling is a
    sweep whose green means nothing either way.

    So the sweep runs over both trees at once and the two verdicts are asserted
    separately: the planted file must be reported, and the live tree must report
    nothing. The first half is the control; the second is the claim.
    """
    planted_root = tmp_path / "tree"
    (planted_root / "scripts").mkdir(parents=True)
    planted = planted_root / "scripts" / "_platform_guard_canary.py"
    planted.write_text('x = d.get("platform") == "autonomy"\n', encoding="utf-8")

    def _sweep(roots, base):
        found = []
        for path in _sources(roots, base=base):
            if path == _DEFINITION or path in _RESTATES:
                continue
            if _LITERAL.search(path.read_text(encoding="utf-8")):
                found.append(str(path.relative_to(base)))
        return found

    assert _sweep(_SWEEP_ROOTS, base=planted_root) == ["scripts/_platform_guard_canary.py"], (
        "a hand-rolled platform check inside scripts/ went unseen")
    assert _sweep(_SWEEP_ROOTS, base=ROOT) == [], (
        "the live tree itself now carries a hand-rolled platform check")


def test_brief_delivery_keeps_the_deny_list_and_the_split_stays_honest():
    """Delivery readers still call `is_user_session`; listing readers no longer do.

    The dangerous later merge is the one that makes these two "consistent" by
    routing delivery through the allow-list: an ambient brief would then silently
    stop reaching any client whose platform string is new, which is the exact
    failure the deny-list was written for.
    """
    for rel in ("app/sessions_io.py",     # get_active_session_id
                "app/session_titles.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "is_user_session(" in text, (
            f"{rel} stopped answering the delivery question with the deny-list")
    for rel in ("app/routers/sessions.py", "app/routers/dashboard.py",
                "app/routers/mc_ui.py", "app/post_capture.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "is_conversation_session(" in text, (
            f"{rel} decides listing membership or corpus placement with the "
            f"delivery deny-list again — the leak #1064 is about")
        corpus_line = [ln for ln in text.splitlines()
                       if ln.strip().startswith("root = (")]
        if corpus_line:   # only post_capture picks a corpus
            assert "is_conversation_session(" in corpus_line[0], (
                f"{rel} chose the embedded corpus with the delivery deny-list: "
                f"{corpus_line[0].strip()}")


#: Every `scripts/` function that mints a session id AND stamps a `platform`,
#: found by the AST census below, with the reason each one is safe. The table IS
#: the guard: a new unattended minter has to be added here with its classification
#: or the test fails. Same shape as `_RESTATES`, which is how the one definition a
#: stdlib-only script may copy is kept honest.
_SCRIPT_MINTERS = {
    ("scripts/automod/review.py", "write_session"):
        "four-part `<ts>_review_<4hex>`, stamped `worker`; proven behaviourally",
    ("scripts/automod/canary_smoke.py", "mint_canary_session"):
        "chat-shaped `canary_<epoch>_<6hex>`, stamped `canary`, off the allow-list",
}


#: Calls that build a session record. A function containing one of these with a
#: literal `platform=` is a minter whether or not it types the dict itself.
_BUILDER_CALLS = ("session_record", "create_session")


def _scripts_session_minters():
    """`(rel_path, function, mint_literal_chunks, platform_words)` for `scripts/`.

    An AST walk, not a regex over the literal. The first pass at this census
    grep'd `session_id = f"..."` and the review rung refused it on 2026-09-21:
    that pattern stops at the FIRST inner quote, so `review.py`'s mint —
    `f"{time.strftime('%Y%m%d_%H%M%S')}_review_{secrets.token_hex(2)}"` — was
    captured as the fourteen characters `{time.strftime(`, and substituting
    `{`→`2026` to probe its shape invented a token no writer ever emits
    (`2026time.strftime(`). Re-measured over this checkout, the old census yielded
    ZERO background-shaped suspects in every tree: its loop body never ran and the
    test stayed green while the one file it exists to watch went unseen. A census
    whose loop is vacuous reports its class as clean, which is the failure mode
    this whole item is built on.

    A parser sees the whole `JoinedStr` however many quotes sit inside it. The
    literal chunks are returned rather than a rendered id, because an f-string
    cannot be rendered without executing the mint's own calls — and where a shape
    decision actually carries weight, the test below *runs* the minter instead of
    guessing what it produces.
    """
    import ast

    found = []
    for path in _sources(("scripts",)):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for fn in (n for n in ast.walk(tree)
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            mint = None
            stamps: set[str] = set()
            for node in ast.walk(fn):
                if isinstance(node, ast.Assign):
                    if (mint is None
                            and any(isinstance(t, ast.Name) and t.id == "session_id"
                                    for t in node.targets)
                            and isinstance(node.value, (ast.JoinedStr, ast.Constant))):
                        mint = ([v.value for v in node.value.values
                                 if isinstance(v, ast.Constant)]
                                if isinstance(node.value, ast.JoinedStr)
                                else [node.value.value])
                elif isinstance(node, ast.Dict):
                    for key, val in zip(node.keys, node.values):
                        if (isinstance(key, ast.Constant) and key.value == "platform"
                                and isinstance(val, ast.Constant)
                                and isinstance(val.value, str)):
                            stamps.add(val.value)
                elif isinstance(node, ast.Call) and (
                        getattr(node.func, "id", None)
                        or getattr(node.func, "attr", None)) in _BUILDER_CALLS:
                    # #5162: the record may be built by the shared builder
                    # instead of typed as a dict here. Before this arm the census
                    # went blind the moment both scripts/ mints moved to
                    # `session_record(platform=...)` — it found zero minters and
                    # the table assert below reported them as GONE, which is the
                    # vacuous-census failure this census was written against.
                    for kw in node.keywords:
                        if (kw.arg == "platform"
                                and isinstance(kw.value, ast.Constant)
                                and isinstance(kw.value.value, str)):
                            stamps.add(kw.value.value)
            if mint is not None and stamps:
                found.append((str(path.relative_to(ROOT)), fn.name,
                              [c for c in mint if isinstance(c, str)], stamps))
    return found


def test_a_scripts_minter_of_a_background_shape_names_a_machine_platform(tmp_path):
    """No `scripts/` minter may hand a machine run an interactive platform.

    `scripts/` mints ids too, and the mint census above covers only
    `app`/`agent_mcp`/`workers`, so it cannot see them. Two files write a session
    JSON directly: `scripts/automod/review.py` mints `<ts>_review_<4hex>`,
    which IS background-shaped, and stamps it `worker` in the same function;
    `scripts/automod/canary_smoke.py` mints `canary_<epoch>_<6hex>` — three
    parts, a chat shape — and stamps `canary`, a word on neither list. So the rule
    is not "three parts means a conversation". The rule `is_conversation_session`
    relies on is that a transcript written by a script is never a conversation,
    because there is no human on the script's side of it: a script that stamped
    `mission-control` or `browser` would file a machine run into the corpus qmd
    embeds, and no listing code would be at fault — which is #1064 with the router
    removed.

    Pinned per file, and the minter table asserted as a set, so a third minter
    cannot join the tree unnoticed. An allow-list nobody re-counts is exactly how
    the swept roots came to exclude the corpus backfill in the first place.
    """
    from app.sessions_io import (INTERACTIVE_PLATFORMS, NON_USER_PLATFORMS,
                                 is_background_session_name,
                                 is_conversation_session)

    minters = _scripts_session_minters()
    keys = {(rel, fn) for rel, fn, _chunks, _stamps in minters}
    assert keys == set(_SCRIPT_MINTERS), (
        "the scripts/ minter census disagrees with the table. New census hit: "
        f"{sorted(keys - set(_SCRIPT_MINTERS))} — classify it (what platform, and "
        f"why is it not a conversation) and add it to _SCRIPT_MINTERS. Stale "
        f"entry: {sorted(set(_SCRIPT_MINTERS) - keys)} — that minter is gone. "
        f"Census found: {sorted(keys)}")

    for rel, fn, chunks, stamps in minters:
        assert stamps, f"{rel}:{fn} minted an id but stamped no platform"
        assert not (stamps & set(INTERACTIVE_PLATFORMS)), (
            f"{rel}:{fn} mints {chunks!r} and stamps {sorted(stamps)}: an "
            f"allow-listed platform from an unattended script puts a machine "
            f"transcript in the corpus qmd embeds and in the user's chat history")

    # Behavioural leg — the reason this is a test and not only a census. Of the two
    # minters, review.py's is the background-shaped one, and the only honest way to
    # know that is to run it. `write_session` is stdlib-only and writes wherever it
    # is pointed, so it runs for real here; it is what produces the gate's own
    # grader transcript.
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "automod_review_minter", ROOT / "scripts" / "automod" / "review.py")
    review = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(review)
    sid = review.write_session(tmp_path, item_id=1064,
                               round_id="SM_PROBE", model="primary")
    data = json.loads((tmp_path / f"{sid}.json").read_text(encoding="utf-8"))
    assert is_background_session_name(sid), (
        f"review.write_session minted {sid!r}, not the four-part shape its table "
        f"entry claims — so the platform it stamps stopped mattering and "
        f"_SCRIPT_MINTERS is describing a minter that no longer exists")
    assert data["platform"] in set(NON_USER_PLATFORMS), (
        f"a four-part review transcript is stamped {data['platform']!r}, which is "
        f"not a platform the brief-delivery deny-list refuses")
    assert is_conversation_session(f"{sid}.json", data) is False, (
        "the review transcript would be listed as a conversation and embedded")

    # The canary mint's id shape is the other half of the pairing. It is a real
    # function now (`mint_canary_session`, extracted by #5162 so a test could run
    # it — see `test_the_canary_record_carries_the_offset_it_earned`), but what
    # this node needs from it is the literal: a `canary_` prefix, hence a
    # chat-shaped id, whose platform is off the allow-list. That pairing is
    # deliberate, not an accident: the turn is a synthetic tool-dispatch probe, so
    # it belongs neither in the human history nor in the embedded corpus.
    canary = [m for m in minters if m[0].endswith("canary_smoke.py")][0]
    prefix, canary_platform = canary[2][0], next(iter(canary[3]))
    assert prefix.startswith("canary"), (
        f"canary_smoke's mint now starts {prefix!r}, so its id shape changed and "
        f"the pairing below has to be re-read rather than inherited")
    assert is_conversation_session(f"{prefix}1712345678_abcdef",
                                   {"platform": canary_platform}) is False, (
        f"the gate's synthetic turn ({prefix!r}…, platform {canary_platform!r}) "
        f"reads as a human conversation, so a tool-dispatch probe would be listed "
        f"in the chat history and embedded")




def test_an_unclassified_platform_still_receives_its_brief(tmp_path, monkeypatch):
    """The delivery deny-list, proven behaviourally rather than by grep.

    `get_active_session_id` is where the generous default earns its keep: a
    producer asks "which session may I inject into", and a client this codebase
    has never heard of must answer *yes* there while answering *no* to the chat
    listing. Both halves have to hold at once, which is precisely why one bool
    cannot serve both questions — and why routing delivery through the allow-list
    later would silently stop briefs reaching any new client.
    """
    from app import sessions_io

    monkeypatch.setattr(sessions_io, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(sessions_io, "_last_user_session_id", None)

    def _fresh(sid: str, platform: str, age_s: int):
        body = {"session_id": sid, "platform": platform, "messages": []}
        path = tmp_path / f"{sid}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        os.utime(path, (time.time() - age_s, time.time() - age_s))

    _fresh("20260921_101112_abc123", "brand-new-client", 60)
    assert sessions_io.get_active_session_id() == "20260921_101112_abc123", (
        "a platform the deny-list has never heard of must keep receiving briefs")

    (tmp_path / "20260921_101112_abc123.json").unlink()
    _fresh("20260921_101500_worker_zz99", "worker", 60)
    assert sessions_io.get_active_session_id() is None, (
        "a deny-listed platform must never receive an injection")


#: The row counts the Background tab actually asks for: 150 from
#: `web/src/components/pages/BackgroundPage.tsx:101`, and the endpoint's own
#: default of 100 for every other caller.
BACKGROUND_TAB_LIMITS = (100, 150)


@pytest.mark.anyio
@pytest.mark.parametrize("limit", BACKGROUND_TAB_LIMITS)
async def test_the_orphans_reach_the_listing_past_both_budgets(
        tmp_path, monkeypatch, limit: int):
    """A rule either budget cannot reach is not a rule — and there are TWO budgets.

    The listing bounds how many files it opens, which is right for a directory of
    whole transcripts and wrong for membership. It also bounds how many ROWS it
    returns, which is right for a browser tab and, on the first pass at this fix,
    just as wrong for membership: candidates were sliced to `limit * 2` before any
    row was built, so a four-part run sitting past that index in mtime order was
    invisible whatever its platform said — the same defect one stage later, at a
    bigger number. This directory is sized to reproduce that and nothing else:
    318 ordinary four-part runs and one orphan older than all of them, so the
    orphan is at mtime index 319 of 320 while the tab asks for 150 rows. The
    review rung's measurement against live data put the 12 real orphans at
    candidate index 1222-3578 of 3,853 for the same reason.

    Both dimensions are pinned at once on purpose. The read ceiling is dropped to
    1 — what 600 is against 4,045 files on this box — so the four-part half must be
    settled by `is_background_session_name` plus a head-window platform read, and
    the row budget is the tab's own number, so the exemption for a mis-labelled
    run has to survive a directory two orders of magnitude bigger than it. The
    newest human chat and the newest ordinary run must still be returned: the
    exemption may not turn the listing into an orphan-only view.
    """
    import httpx

    import server
    from app import sessions_io
    from app.routers import sessions as sessions_router

    monkeypatch.setattr(sessions_router, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(sessions_router, "_BACKGROUND_PLATFORM_SCAN_CEILING", 1)

    def _write(sid: str, platform: str, minutes_ago: int) -> str:
        path = tmp_path / f"{sid}.json"
        path.write_text(
            json.dumps({"session_id": sid, "title": sid, "platform": platform,
                        "messages": []}), encoding="utf-8")
        stamp = time.time() - minutes_ago * 60
        os.utime(path, (stamp, stamp))
        return sid

    newest_chat = _write("20260921_100000_chat0000", "mission-control", 1)
    # 318 four-part `worker` runs, each older than the last, so the mtime order the
    # endpoint walks puts them all ahead of the orphan behind them.
    pool = [_write(f"2026091{i % 9}_1{i % 10:01d}000{i % 10}_worker_{i:04d}", "worker",
                   2 + i)
            for i in range(318)]
    newest_run = pool[0]
    # `20260909_153801_autonomy_2cf3` is a real orphan: four-part, `platform:
    # mission-control`, and older than every run on this box.
    orphan = _write("20260909_153801_autonomy_2cf3", "mission-control", 10_000)
    # A second mis-labelled run, at the OTHER end of mtime order, so a listing
    # that special-cased "the oldest file" would still fail here.
    newest_orphan = _write("20260921_100030_autocode_a911", "mission-control", 0)

    app = server.app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test") as client:
        payload = (await client.get(f"/api/background/sessions?limit={limit}")).json()
        chats = {s["id"] for s in (await client.get("/api/sessions")).json()["sessions"]}

    # Premise check, so a future edit that shrinks this directory cannot quietly
    # turn the test into one that passes for the wrong reason: the buried orphan
    # has to sit past the row budget the first pass sliced at, which is the whole
    # reason it was invisible. (`limit * 2` is that first pass's slice, not a
    # budget this endpoint still has.)
    ranked = sorted(tmp_path.glob("*.json"),
                    key=lambda p: p.stat().st_mtime, reverse=True)
    rank = [i for i, p in enumerate(ranked) if p.stem == orphan][0]
    assert rank > limit * 2, (
        f"the buried orphan is mtime rank {rank} of {len(ranked)}, inside the "
        f"sliced-away window at limit={limit}: this fixture no longer reproduces "
        f"the reach defect and proves nothing about it")

    bg = {s["id"] for s in payload["sessions"]}
    for sid in (orphan, newest_orphan):
        assert sid in bg, (
            f"{sid} is four-part, `platform: mission-control`, and reached no "
            f"listing at limit={limit} — the row budget is dropping a candidate "
            f"the name rule settled for free")
        assert sid not in chats, f"{sid} is listed as a human conversation"
    assert newest_run in bg, (
        f"exempting the mis-labelled class at limit={limit} aged the newest "
        f"ordinary run out of the listing instead — the exemption is for the "
        f"class, not a re-purposed orphan-only view")
    assert newest_chat not in bg and newest_chat in chats, (
        "the human chat at the head of mtime order moved listings")
    assert payload["count"] == limit, (
        f"limit={limit} returned {payload['count']} rows; the exemption is for "
        f"the mis-labelled class, not an extra page of everything else")
    assert len(bg) == limit
    # `total` reports what the pass settled — every four-part run, whose shape
    # decides without a read, plus any chat-shaped file the one permitted read
    # found to be a machine run. Here the only chat-shaped file in the directory
    # IS a human chat, so the settled count is "everything except that one":
    # derived from the fixture rather than a literal, because a literal pinned to
    # 320 forces an unrelated edit to THIS assertion every time the fixture grows,
    # and an assertion that has to be edited in step with its own fixture is one a
    # future edit will simply update to whatever the code now returns.
    chat_shaped = [p for p in tmp_path.glob("*.json")
                   if not sessions_io.is_background_session_name(p.stem)]
    assert [p.stem for p in chat_shaped] == [newest_chat], (
        "the fixture grew a second chat-shaped file, so `total` is no longer "
        "derivable from the shape alone — re-read what the endpoint counts")
    assert payload["total"] == len(list(tmp_path.glob("*.json"))) - len(chat_shaped), (
        f"`total` reported {payload['total']}; the directory holds "
        f"{len(list(tmp_path.glob('*.json')))} files of which {len(chat_shaped)} "
        f"is a conversation, and a run cannot be both settled and missing")
    assert payload["scanned"] == 1, (
        "the read ceiling was not the one this test set, so the reach being "
        "proved here is not the reach that was missing")


# ── #2650: the background listing must hand the event loop back while it reads ─

#: One deliberately-slowed session-file read, and how often the peer coroutine
#: wakes to show whether the loop it is running on is free.
PROBE_READ_SECONDS = 0.15
PROBE_TICK_SECONDS = 0.02

#: The reads this test's fixture drives: four four-part heads, the one
#: chat-shaped file the read ceiling permits, and one whole-file row read for
#: each of the four runs.
PROBE_READS = 4 + 1 + 4


@pytest.mark.anyio
async def test_the_background_listing_gives_the_loop_back_while_it_reads(
        tmp_path, monkeypatch):
    """One request must not be able to stop every other request on this box.

    `server.py` boots `uvicorn.run(app, ...)` with no `workers=`, so a single
    event loop serves `/health`, the agent's own loopback HTTP and every chat
    turn in flight. `list_background_sessions` used that loop to walk ~10,500
    session files and then read the ~195 whole transcripts its row window asks
    for — inline. Measured on this box on 2026-10-13: one call held the loop for
    0.457 s and 0.720 s, and `/health`, which opens no file at all, answered in
    0.705 s during a walk against a 0.0007-0.001 s idle baseline. That is a
    stall, not a slow endpoint, and it is invisible in the endpoint's own
    latency number.

    The differential makes it visible, and both legs are load-bearing. Each leg
    runs the same body over the same directory through the same slowed read
    seams; the only difference is whether the body is called *on* the loop (the
    pre-#2650 shape, reproduced here on purpose) or awaited through the
    endpoint. A peer coroutine that wakes every 20 ms cannot advance at all
    while the loop is held, so the inline leg asserts it does NOT tick — had it
    ticked, the sleeps would not be holding the loop and the endpoint leg could
    pass for the wrong reason — and the endpoint leg asserts it DOES.

    Both read seams are slowed because triage put the expensive half of the hold
    in the ROW reads (`_read_session_json` over the whole window, forced by
    `message_count`), not the head walk: a fixture that slowed only the head
    read would pass on a change that offloaded phase 1 and left most of the
    0.7 s hold on the loop. The threshold below is therefore proportional to the
    reads the leg actually paid for — a body that offloaded only the heads gets
    4 of 9 slowed reads off the loop, ~30 ticks, and still fails it.
    """
    import asyncio
    import functools

    import httpx

    import server
    from app.routers import sessions as sessions_router

    monkeypatch.setattr(sessions_router, "SESSIONS_DIR", tmp_path)

    def _write(sid: str, platform: str, minutes_ago: int) -> str:
        from datetime import datetime, timezone
        path = tmp_path / f"{sid}.json"
        stamp = time.time() - minutes_ago * 60
        path.write_text(json.dumps({
            "session_id": sid, "title": sid, "platform": platform,
            "source": "autonomy-task:1",
            "messages": [{"role": "user", "content": "one turn"}],
            "last_active": datetime.fromtimestamp(
                stamp, timezone.utc).isoformat().replace("+00:00", "Z"),
        }), encoding="utf-8")
        os.utime(path, (stamp, stamp))
        return sid

    # Four machine runs, so the row window is longer than `limit` and the newest
    # three are what a limit=3 page must hold; and one human chat, newest of all,
    # which the ceiling permits to be read and the predicate then refuses.
    runs = [_write(f"20261013_07{i:02d}00_worker_a{i:03d}", "worker", i)
            for i in range(1, 5)]
    chat = _write("20261013_073000_ef5678", "mission-control", 0)

    reads = {"n": 0}

    def _slow(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            reads["n"] += 1
            time.sleep(PROBE_READ_SECONDS)
            return fn(*args, **kwargs)
        return wrapped

    # Slowing the two seams the body reads through is the whole instrumentation:
    # it changes which thread the sleep lands on, never what the body computes.
    monkeypatch.setattr(sessions_router, "_read_head",
                        _slow(sessions_router._read_head))
    monkeypatch.setattr(sessions_router, "_read_session_json",
                        _slow(sessions_router._read_session_json))

    ticks = {"n": 0}

    async def _peer():
        while True:
            await asyncio.sleep(PROBE_TICK_SECONDS)
            ticks["n"] += 1

    peer = asyncio.create_task(_peer())
    try:
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app),
                base_url="http://test") as client:
            await asyncio.sleep(PROBE_TICK_SECONDS * 3)

            # ── leg 1: the body inline on the loop, which is the defect.
            before_t, before_r = ticks["n"], reads["n"]
            assert before_t >= 1, (
                "the peer coroutine never ticked while the loop was idle, so "
                "this test cannot tell a held loop from a free one")
            sessions_router._collect_background_sessions(tmp_path, 3)
            leg1_reads = reads["n"] - before_r
            assert leg1_reads == PROBE_READS, (
                f"the body paid for {leg1_reads} session reads, not "
                f"{PROBE_READS}: the fixture no longer drives both the head walk "
                "and the row reads, so neither leg measures the whole hold")
            assert ticks["n"] == before_t, (
                f"the inline body let a peer coroutine tick "
                f"{ticks['n'] - before_t} times over {leg1_reads} slowed reads, "
                "so those reads are not holding the loop and the endpoint leg "
                "below would prove nothing")

            # ── leg 2: the same body, awaited through the endpoint.
            before_t, before_r = ticks["n"], reads["n"]
            payload = (await client.get(
                "/api/background/sessions?limit=3")).json()
            leg2_reads = reads["n"] - before_r
            ticks_during = ticks["n"] - before_t
    finally:
        peer.cancel()

    assert leg2_reads == leg1_reads, (
        f"the endpoint paid for {leg2_reads} session reads where the inline body "
        f"paid for {leg1_reads}: the two legs are no longer the same body, so "
        "the comparison above compares nothing")
    assert ticks_during >= int(leg2_reads * PROBE_READ_SECONDS
                               / PROBE_TICK_SECONDS * 0.5), (
        f"a coroutine on the same loop advanced only {ticks_during} times while "
        f"{leg2_reads} slowed reads ran — the walk is still on the event loop, "
        "which is the stall #2650 is about")
    got = [s["id"] for s in payload["sessions"]]
    assert got == runs[:3], (
        f"a limit=3 page offloaded off the loop returned {got}; the three "
        f"newest machine runs must be the page, with {runs[3]} behind them and "
        f"the human chat {chat} in no listing at all")
    assert payload["count"] == 3, (
        "`count` no longer counts the rows returned, on the offloaded path")
    assert payload["scanned"] == 1, (
        "`scanned` no longer counts only the chat-shaped reads the ceiling "
        "bounds, on the offloaded path")


@pytest.mark.anyio
async def test_the_chat_listing_gives_the_loop_back_while_it_reads(tmp_path, monkeypatch):
    """/api/sessions must not hold the one event loop every route shares.

    Differential of
    `test_the_background_listing_gives_the_loop_back_while_it_reads`, for the
    OTHER half of the bifurcation — the user's own chat history, whose exact-route
    polls were counted at 3,426 in the live access log's covered window on
    2026-10-16 (a figure carried from triage; the log is 10 MB and its extract is
    owed on #2836, so nothing here asks a reader to re-count it). Against the live
    directory `await list_sessions()` measured 73-90 ms that day, of which
    `SESSIONS_DIR.glob("*.json")` alone was 21-35 ms through a ~10,170-entry
    directory: `server.py` boots uvicorn with
    no `workers=`, so while that
    body ran inline every other in-flight request waited on it, `/health` and the
    agent's own loopback HTTP calls included. It is a stall, not a slow endpoint.

    The chat listing has exactly ONE blocking read seam — a four-part id is
    skipped by name and never opened — so slowing `_read_session_json` by
    PROBE_READ_SECONDS slows the whole body, the walk included, because the walk
    is in the collector that was handed to `asyncio.to_thread`.
      inline leg: the peer coroutine must NOT tick. That assertion has no peer
        with nothing to compare — it is what the handler did before the move, and
        it fails the moment the body stops being reachable inline.
      endpoint leg: it must tick ~reads*PROBE_READ_SECONDS/PROBE_TICK_SECONDS.
    """
    import asyncio
    from datetime import datetime, timedelta

    import httpx

    import server
    from app.routers import sessions as sessions_router

    monkeypatch.setattr(sessions_router, "SESSIONS_DIR", tmp_path)

    def _write(sid, platform, mins_ago):
        stamp = (datetime.now().astimezone() - timedelta(minutes=mins_ago)).isoformat()
        (tmp_path / f"{sid}.json").write_text(json.dumps({
            "session_id": sid, "session_key": sid, "platform": platform,
            "created_at": stamp, "last_active": stamp, "message_count": 3,
            "preview": sid}))

    chats = [f"20261016_15{i:02d}00_{'abcdef'[i]}" for i in range(4)]
    for i, sid in enumerate(chats):
        _write(sid, "mission-control", 10 * (i + 1))
    # A four-part id stamped with the user's own platform. The chat listings skip
    # it by name, so the probe below cannot confuse the two halves' read counts,
    # and it must still be absent from the response.
    orphan = "20261016_152000_autocode_9f2a"
    _write(orphan, "mission-control", 5)

    reads = []
    real_read = sessions_router._read_session_json

    def slow_read(path):
        reads.append(path.name)
        time.sleep(PROBE_READ_SECONDS)     # blocking, exactly as read_text() is
        return real_read(path)

    monkeypatch.setattr(sessions_router, "_read_session_json", slow_read)

    ticks = 0

    async def peer():
        nonlocal ticks
        while True:
            await asyncio.sleep(PROBE_TICK_SECONDS)
            ticks += 1

    task = asyncio.ensure_future(peer())
    await asyncio.sleep(PROBE_TICK_SECONDS * 3)
    before_t = ticks
    assert before_t >= 1, "the probe coroutine never got scheduled, so the tick counts compare nothing"

    ticks = 0
    sessions_router._collect_chat_sessions(tmp_path)   # blocking, on the loop, as it used to be
    leg1_reads = len(reads)
    inline_ticks = ticks

    ticks = 0
    reads.clear()          # each leg counts its own reads, not the run's total
    transport = httpx.ASGITransport(app=server.app, client=("127.0.0.1", 9999))
    async with httpx.AsyncClient(transport=transport,
                                base_url="http://lloyd-test") as client:
        resp = await client.get("/api/sessions")
    leg2_reads = len(reads)
    ticks_during = ticks
    task.cancel()

    payload = resp.json()
    assert leg1_reads == 4, (
        f"the chat listing read {leg1_reads} files through `_read_session_json` "
        "where 4 were expected: either the four-part half is being opened again, "
        "or the collector no longer reads through the MODULE-LEVEL name — and a "
        "local alias is unpatchable, which would make both legs below measure an "
        "unslowed read")
    assert inline_ticks == 0, (
        f"a coroutine on the same loop advanced {inline_ticks} times while the chat "
        "listing's body ran inline — the probe no longer blocks, so this test can no "
        "longer show what the endpoint used to do to every other route")
    assert leg2_reads == leg1_reads, (
        f"GET /api/sessions paid for {leg2_reads} session reads where the body paid "
        f"for {leg1_reads}: the two legs are no longer the same body, so the "
        "comparison below compares nothing")
    assert ticks_during >= int(leg2_reads * PROBE_READ_SECONDS
                               / PROBE_TICK_SECONDS * 0.5), (
        f"a coroutine on the same loop advanced only {ticks_during} times while "
        f"{leg2_reads} slowed reads ran — the chat listing is still on the event "
        "loop, which is the stall this clause is about")
    assert [s["id"] for s in payload["sessions"]] == chats, (
        f"offloading the walk changed which chats the listing returns, or their "
        f"newest-first order: {payload['sessions']}")
    assert payload["count"] == len(chats), (
        "`count` no longer carries every conversation the listing settled "
        "because of its page size")
    assert orphan not in [s["id"] for s in payload["sessions"]], (
        "the four-part half leaked into the user's chat history")


def test_the_chat_listing_opens_only_the_chat_shaped_files(tmp_path, monkeypatch):
    """The four-part half stays unread after the move into the collector.

    #2650 offloaded the background listing and left this one inline; the property
    that keeps either listing cheap is that 10,083 of the live directory's
    10,169 files (read 2026-10-16) are decided by the filename and cost no read at
    all. Moving the body into `_collect_chat_sessions` is where that could silently
    regress — a collector that decided membership from the file's contents would
    open the machine half too, and the response would look identical while the
    cost went back to a whole-directory parse. So the counter, not the payload, is
    the assertion here.

    The counter also pins the seam itself: the collector must call
    `_read_session_json` as a MODULE-LEVEL name, because a local alias would leave
    this patch counting 0 reads and the loop-yield probe beside it measuring an
    unslowed read.
    """
    from datetime import datetime, timedelta

    from app.routers import sessions as sessions_router

    def _write(sid, platform, mins_ago):
        stamp = (datetime.now().astimezone() - timedelta(minutes=mins_ago)).isoformat()
        (tmp_path / f"{sid}.json").write_text(json.dumps({
            "session_id": sid, "session_key": sid, "platform": platform,
            "created_at": stamp, "last_active": stamp, "message_count": 3,
            "preview": sid}))

    runs = [f"20261016_1200{i}0_autocode_9f2a" for i in range(3)]
    _write(runs[0], "mission-control", 5)      # the #1064 orphan: still unread here
    _write(runs[1], "autonomy", 15)
    _write(runs[2], "bench", 25)
    chats = ["20261016_130000_abcdef", "20261016_131000_123456", "20261016_132000_worker1"]
    _write(chats[0], "mission-control", 35)
    _write(chats[1], "mission-control", 45)
    _write(chats[2], "worker", 55)             # chat-shaped: opened, then not listed

    reads = []
    real_read = sessions_router._read_session_json

    def counting_read(path):
        reads.append(path.name)
        return real_read(path)

    monkeypatch.setattr(sessions_router, "_read_session_json", counting_read)

    full = sessions_router._collect_chat_sessions(tmp_path)
    assert sorted(reads) == sorted(f"{c}.json" for c in chats), (
        f"the chat listing opened {sorted(reads)}; only the 3 chat-shaped files may "
        "be read — the four-part half, including the one stamped "
        "`mission-control`, is decided by its name and costs no read")
    assert [s["id"] for s in full["sessions"]] == chats[:2], (
        f"the listing returned {full['sessions']}; a `worker` session is a machine "
        "session and a four-part name is not a chat")
    assert full["count"] == 2, full["count"]

    # `count` is the UNSLICED total while `sessions` is the page: slicing inside
    # the collector before counting would report a page size as a directory size.
    page = sessions_router._collect_chat_sessions(tmp_path, limit=1)
    assert [s["id"] for s in page["sessions"]] == [chats[0]], page["sessions"]
    assert page["count"] == 2, (
        "`count` became the page length inside the collector, so a caller can no "
        "longer tell '2 conversations' from '2 of 2 shown'")


# ── #1154 clause 2: a session body's own clock says which clock it is ────────

def _has_offset(stamp: str) -> bool:
    from datetime import datetime
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).tzinfo is not None


@pytest.mark.anyio
async def test_every_session_body_writer_stamps_an_offset(tmp_path, monkeypatch):
    """#1154: `created_at`/`last_active` were naive, and a naive stamp cannot be
    assumed local — eight `autonomy` files carry naive UTC. Every writer of those
    two fields now emits local time WITH its offset: `create_session`, the lazy
    create and the update in `_save_session_meta`, `_append_messages`, and the
    review grader's `write_session`. The compaction swap in `messages.py` is
    pinned by the source scan below."""
    from app import sessions_io
    from scripts.automod import review

    monkeypatch.setattr(sessions_io, "SESSIONS_DIR", tmp_path)

    created = sessions_io.create_session(
        "20260924_101112_autocode_ab12", platform="worker", sessions_dir=tmp_path)
    lazy = "20260924_101113_ef5678"
    await sessions_io._save_session_meta(lazy, "primary", "hi")
    lazy_created = json.loads((tmp_path / f"{lazy}.json").read_text())["created_at"]
    await sessions_io._save_session_meta(lazy, "primary", "again")      # update path
    await sessions_io._append_messages(created, [{"role": "user", "content": "x"}])
    graded = review.write_session(tmp_path, item_id=1154, round_id="SM_x", model="primary")

    stamps = {"lazy create": lazy_created}
    for sid in (created, lazy, graded):
        body = json.loads((tmp_path / f"{sid}.json").read_text())
        stamps[f"{sid}.created_at"] = body["created_at"]
        stamps[f"{sid}.last_active"] = body["last_active"]
    naive = {k: v for k, v in stamps.items() if not _has_offset(v)}
    assert naive == {}, f"naive session body stamps written: {naive}"
    assert _has_offset(sessions_io.session_now_iso())


def test_no_session_body_writer_stamps_a_naive_now():
    """The source half: no `created_at`/`last_active` assignment in the writers
    uses a bare `datetime.now().isoformat()` or a zone-less `time.strftime` —
    which is how `messages.py` (whose compaction swap D11 removed) is held to the
    same rule."""
    naive = re.compile(
        r'(last_active|created_at)["\']\]?\s*[:=][^\n]*'
        r'(datetime\.now\(\)\.isoformat\(\)|time\.strftime\()')
    offenders = []
    for rel in ("app/sessions_io.py", "app/routers/messages.py",
                "scripts/automod/review.py", "app/session_shape.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        for i, line in enumerate(text.splitlines(), 1):
            if naive.search(line):
                offenders.append(f"{rel}:{i}: {line.strip()}")
    assert offenders == []
    msgs = (ROOT / "app" / "routers" / "messages.py").read_text(encoding="utf-8")
    # D11 removed the compaction swap, the one place this router wrote the
    # stamp itself; `/compact` now leaves the messages and `last_active` to
    # `sessions_io`. A new direct write here must use the offset-bearing helper.
    assert ('data["last_active"]' not in msgs
            or 'data["last_active"] = session_now_iso()' in msgs)
    # `now` in those two functions is the offset-bearing helper, not a naive now.
    sio = (ROOT / "app" / "sessions_io.py").read_text(encoding="utf-8")
    assert sio.count("now = session_now_iso()") == 2
    # The two script mints no longer stamp at all: #5162 gave them the shared
    # builder, so there is no `created_at` assignment left in either file to go
    # naive, and `tests/test_background_inner_voice.py` proves they still write an
    # offset-bearing stamp by running them and reading the record.
    for rel in ("scripts/automod/review.py", "scripts/automod/canary_smoke.py"):
        assert '"created_at"' not in (ROOT / rel).read_text(encoding="utf-8"), rel


@pytest.mark.anyio
async def test_a_mixed_naive_and_aware_directory_lists_in_instant_order(tmp_path, monkeypatch):
    """Old files stay naive, new ones carry an offset, the old Inner Voice stub
    wrote `Z` — all in one directory, forever. Every listing that orders by
    `last_active` must take the mix without a `TypeError` and order it by
    INSTANT, not by string: `"…T11:30:00"` and `"…T18:45:00+00:00"` sort the
    wrong way round as text. Run in America/Los_Angeles so a naive stamp means a
    known instant, through the chat listing, the Inner Voice listing, the
    Background listing and the landing tab's recent chats."""
    import httpx

    import server
    from app.routers import dashboard as dash
    from app.routers import inner_voice as iv_router
    from app.routers import sessions as sessions_router

    monkeypatch.setattr(sessions_router, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(iv_router, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr("app.paths.SESSIONS_DIR", tmp_path)

    # Instants, PDT = UTC-7:  a 17:00Z  b 17:30Z  c 18:00Z  d 18:30Z  e 18:45Z
    stamps = {
        "a": "2026-09-20T10:00:00",          # naive local (old writer)
        "b": "2026-09-20T17:30:00Z",         # old Inner Voice stub
        "c": "2026-09-20T11:00:00-07:00",    # new writer
        "d": "2026-09-20T11:30:00",          # naive local, sorts after c as text
        "e": "2026-09-20T18:45:00+00:00",    # aware UTC, sorts first as text
    }
    expected = ["e", "d", "c", "b", "a"]
    chat_ids, bg_ids = {}, {}
    for i, (key, stamp) in enumerate(stamps.items()):
        chat = f"20260920_10{i:02d}00_{key}{key}1154"
        bg = f"20260920_10{i:02d}00_autocode_{key}{key}54"
        chat_ids[key], bg_ids[key] = chat, bg
        for sid, platform in ((chat, "mission-control"), (bg, "worker")):
            body = {"session_id": sid, "title": sid, "platform": platform,
                    "inner_voice": platform != "worker", "messages": [],
                    "created_at": stamp, "last_active": stamp}
            path = tmp_path / f"{sid}.json"
            path.write_text(json.dumps(body), encoding="utf-8")
            # mtime in the REVERSE order, so a listing that fell back to it fails.
            mtime = 1_800_000_000 + expected.index(key) * 60
            os.utime(path, (mtime, mtime))

    saved_tz = os.environ.get("TZ")
    os.environ["TZ"] = "America/Los_Angeles"
    time.tzset()
    try:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            chats = (await client.get("/api/sessions")).json()["sessions"]
            ivs = (await client.get("/api/inner_voice/sessions")).json()["sessions"]
            bgs = (await client.get("/api/background/sessions")).json()["sessions"]
        recent = dash._scan_recent_sessions()
    finally:
        if saved_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved_tz
        time.tzset()

    want_chat = [chat_ids[k] for k in expected]
    want_bg = [bg_ids[k] for k in expected]
    assert [s["id"] for s in chats] == want_chat
    assert [s["session_id"] for s in ivs] == want_chat
    assert [s["id"] for s in bgs] == want_bg
    assert [r["session_id"] for r in recent] == want_chat


# ── the one citation that crosses into TypeScript (#3570) ──────────────────
#
# Six files rest a load-bearing claim on what the Chrome extension's client
# posts: that a `platform: browser` session is a human conversation, so it
# belongs in the chat listing, the embedded corpus and the miner's `browser`
# class. All eight of those sites cited `lloyd-client.ts` line 15, and that
# line is blank. It had been blank since the file's last edit (`15344e51`,
# 2026-09-28) — the platform word is in the body of `createBrowserSession`, five
# lines below, and the companion claim ("the panel sends a real user turn per
# follow-up") is `fireKickoff`.
#
# Nothing in the tree could catch that. The architecture span rail keeps a
# citation only `if hit.suffix == ".py"`
# (`tests/test_architecture_coverage_doc_claims.py:1994`, and the file says so at
# `:8327-8330`), and the seven Python-comment sites are outside the doc corpus by
# construction. So this is the rail: a symbol name is the only spelling of a
# TypeScript citation that cannot go stale, and these nodes resolve every symbol
# the prose names against the file as it stands.

#: The TypeScript client that mints a `browser` session, and the only file the
#: platform-classification prose may point at for that claim.
TS_CLIENT = ROOT / "chrome-extension" / "src" / "background" / "lloyd-client.ts"

#: Every prose file whose comment or docstring rests on that client. Six files,
#: eight sites before #3570: `app/routers/sessions.py` and this file carry two
#: each (the mint claim and the sentence that names the other senders).
_TS_PROSE_SITES = (
    ROOT / "app" / "routers" / "sessions.py",
    ROOT / "app" / "sessions_io.py",
    ROOT / "architecture" / "background-runs.md",
    ROOT / "scripts" / "extract-trajectories.py",
    ROOT / "tests" / "test_session_platform_checks.py",
    ROOT / "tests" / "test_trajectory_extraction.py",
)

#: The spelling #3570 retires. Graded by nothing else in the tree, which is how
#: eight sites carried a blank line's number at once.
_TS_LINE_CITATION = re.compile(r"lloyd-client\.ts`?:(\d+)")

#: A citation is a BACKTICKED path. Requiring the backticks is what separates a
#: citation from a mention of the filename: `tests/test_trajectory_extraction.py`
#: asserts the architecture page names the file, and an assertion about a path is
#: not an appeal to what the file says, so grading it as a citation would demand a
#: symbol from a sentence that is about the path itself. The reach is the mention's
#: line plus two, capped, because a citation wrapped so the name falls at the start
#: of the next line is how a comment gets written here — refusing to read that
#: far would push every site to name the symbol mid-sentence to satisfy the
#: checker rather than to inform a reader. The closing backtick is optional
#: because the retired spelling carried its number INSIDE the backticks.
#: The path must carry a slash. This repo already rules that a directory-less
#: basename plus a number is a citation no rail can read
#: (`_BASENAME_LINE_CITATION`, `tests/test_architecture_coverage_doc_claims.py`), and
#: the same reason applies one step earlier: a bare `lloyd-client.ts` in prose is
#: often just naming the file the code is pointed at — `def _ts_definitions`'s
#: docstring, an error message's subject — and demanding a symbol from those turns
#: the checker into grading its own commentary instead of the eight sites it exists
#: to hold. The full path is the citation; `_TS_LINE_CITATION` still catches a bare
#: basename carrying a number, which is clause 4's separate refusal.
_TS_MENTION = re.compile(
    r"`(?P<path>[\w.-]+/[\w./-]*lloyd-client\.ts)"
    r"(?P<line>:\d+)?`?(?P<gap>[^\n]*(?:\n[^\n]*){0,2})")

#: How far into that reach a backticked name still counts as THIS citation's: a
#: symbol two paragraphs down is not evidence the citation named it, and an
#: uncapped reach turns a checker into a keyword search.
_CITATION_WINDOW = 200

#: A backticked camelCase identifier: the shape of a TypeScript function name.
#: Deliberately not `[A-Za-z_]\w*`, which would sweep in `browser` and
#: `mission-control`-shaped platform words and turn this check into a list of
#: every word the prose mentions.
_TS_SYMBOL_SPAN = re.compile(r"`(?P<sym>[a-z]+(?:[A-Z]\w+)+)`")

#: Every definition `lloyd-client.ts` makes — `createBrowserSession`,
#: `patchBrowserMetadata`, `fireKickoff` — exported or not: a prose citation that
#: names a local is still a citation to something that must exist.
_TS_DEFINITION = re.compile(
    r"^(?:export\s+)?(?:async\s+)?(?:function|const|let|class)\s+"
    r"(?P<name>[A-Za-z_$][\w$]*)", re.M)


def _ts_definitions() -> "set[str]":
    """Every name `lloyd-client.ts` defines, read from the file as it stands."""
    return set(_TS_DEFINITION.findall(TS_CLIENT.read_text(encoding="utf-8")))


def _cited_ts_symbols(text: str) -> "list[tuple[str, list[str]]]":
    """Each `lloyd-client.ts` mention in prose, with the symbols named beside it.

    Returns one `(mention, symbols)` pair per occurrence, where `symbols` is the
    camelCase identifiers backticked on the same line after it. An empty list is
    the failure this function exists to find: a citation that names a file and no
    symbol asserts a location nothing can check.
    """
    out = []
    for m in _TS_MENTION.finditer(text):
        out.append((m.group(0), _TS_SYMBOL_SPAN.findall(m.group("gap"))))
    return out


@pytest.mark.parametrize("site", [str(p.relative_to(ROOT)) for p in _TS_PROSE_SITES])
def test_no_platform_prose_cites_the_typescript_client_by_line_number(site):
    """The acceptance check as a node: eight sites carried `:15`, a blank line.

    Repo-wide, the same claim is `git grep -n "lloyd-client\\.ts:[0-9]"` printing
    nothing; this reads the six files directly so the rule holds in a tree where
    git is unavailable, and the repo-wide sweep below is its sibling.
    """
    text = (ROOT / site).read_text(encoding="utf-8")
    bad = _TS_LINE_CITATION.findall(text)
    assert not bad, (
        f"{site} cites the TypeScript client by line ({bad[0]!r}). No rail reads a "
        ".ts line number — `py_anchor_citations` keeps `.py` only — so the number "
        "drifted to a blank line unnoticed; name the symbol instead.")


def test_no_file_in_the_repo_cites_the_typescript_client_by_line_number():
    """`git grep` over every tracked file, not just the six the item listed.

    The eight were found by a repo-wide grep, so the check has to be repo-wide
    too: a ninth site would otherwise be a green run and a stale pointer.
    """
    import subprocess
    out = subprocess.run(
        ["git", "grep", "-n", r"lloyd-client\.ts:[0-9]", "--", "."],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert out.returncode == 1 and not out.stdout.strip(), (
        "a tracked file still cites lloyd-client.ts by line — the symbol form is "
        f"the only one nothing grades:\n{out.stdout}")


@pytest.mark.parametrize("site", [str(p.relative_to(ROOT)) for p in _TS_PROSE_SITES])
def test_every_typescript_symbol_the_platform_prose_names_is_defined_in_the_client(site):
    """The check that did not exist: resolve the name across the language boundary.

    Two failure shapes, both silent before this node: a mention that names no
    symbol at all (it asserts a location nothing can read), and a mention naming a
    symbol the file does not define (a rename on the TypeScript side, which no
    import graph reports into Python).
    """
    text = (ROOT / site).read_text(encoding="utf-8")
    defs = _ts_definitions()
    for mention, syms in _cited_ts_symbols(text):
        assert syms, (
            f"{site} mentions the client ({mention!r}) without naming a symbol; the "
            "citation would then assert a line number nothing in this repo grades.")
        for sym in syms:
            assert sym in defs, (
                f"{site} names `{sym}` in `lloyd-client.ts`; the file defines "
                f"{sorted(d for d in defs if d[0].islower())!r}.")


@pytest.mark.parametrize("site", [str(p.relative_to(ROOT)) for p in _TS_PROSE_SITES])
def test_every_site_that_counts_browser_sessions_as_human_names_the_mint(site):
    """Clause 1 by name: the evidence for "a person typed this" is the mint.

    The node above accepts ANY symbol the client defines, which is the right rule for
    a citation but not enough for this clause: a site could cite `fireKickoff` alone
    and still leave the platform claim — that the session is created with
    `platform: "browser"` — resting on nothing. The mint is what posts that word, so
    every one of the six sites must name `createBrowserSession` beside the path.
    """
    text = (ROOT / site).read_text(encoding="utf-8")
    named = [syms for _m, syms in _cited_ts_symbols(text)]
    assert named, f"{site} cites the client nowhere, so the claim has no evidence left"
    for syms in named:
        assert "createBrowserSession" in syms, (
            f"{site}: a citation of the client that names {syms} proves the turn claim "
            "at best; `createBrowserSession` is what posts `platform: \"browser\"`.")


def test_the_typescript_symbol_check_fails_on_a_name_the_client_does_not_export():
    """The control for the node above, so a green corpus is not an empty scan.

    `postBrowserTurn` is a plausible name — it is the shape of the two real ones —
    and it is not in the file, so a check that only *appears* to resolve symbols
    has to be caught here rather than by the next drifted citation.

    The seed is assembled at run time, not written out as one citation literal,
    because this file is itself part of the corpus the node above reads: a literal
    citation naming the fake symbol would sit in the source and fail that node, so
    the control would be the thing the check is rejecting. The scan found exactly
    that on this node's first run, which is the behaviour the control exists to show.
    """
    defs = _ts_definitions()
    seed_path = "chrome-extension/src/background/lloyd-client.ts"
    seed_name = "postBrowserTurn"
    seeded = f"the panel mints in `{seed_path}`, `{seed_name}`)"
    mention, syms = _cited_ts_symbols(seeded)[0]
    assert syms == ["postBrowserTurn"], (mention, syms)
    assert "postBrowserTurn" not in defs, (
        "the seeded name resolved, so this control proves nothing about the check")

    text = (ROOT / "app" / "sessions_io.py").read_text(encoding="utf-8")
    swapped = text.replace("`fireKickoff`", "`postBrowserTurn`")
    unresolved = [s for _m, ss in _cited_ts_symbols(swapped) for s in ss if s not in defs]
    assert unresolved == ["postBrowserTurn"], unresolved


def test_the_two_symbols_the_platform_prose_relies_on_are_the_client_own_two():
    """The positive half, named: the mint and the turn are different functions.

    `createBrowserSession` is the evidence for `platform: "browser",
    inner_voice: true`; `fireKickoff` is the evidence that a follow-up in the
    panel is a real user turn. Collapsing them into one name would make the
    second claim rest on a function that posts no turn at all.
    """
    defs = _ts_definitions()
    assert {"createBrowserSession", "fireKickoff"} <= defs, sorted(defs)
    assert "createBrowserSession" in TS_CLIENT.read_text(
        encoding="utf-8").split("fireKickoff")[0], (
        "`createBrowserSession`'s definition must stand on its own in the file")


@pytest.mark.parametrize("site", [
    "app/sessions_io.py", "architecture/background-runs.md"])
def test_the_mint_claim_names_create_browser_session_and_the_turn_claim_names_fire_kickoff(site):
    """Clause 1 and 2 together, at the two sentences that carry both claims.

    The flat sentence in `sessions_io`'s `INTERACTIVE_PLATFORMS` comment and this
    doc's browser paragraph are the two places that say the panel posts a real
    turn; each must name `fireKickoff` for it. Both also justify counting the
    session as a conversation, which is `createBrowserSession`'s evidence.
    """
    text = " ".join((ROOT / site).read_text(encoding="utf-8").split())
    anchor = "the panel sends a real user turn per follow-up"
    assert anchor in text, f"{site} no longer carries the companion claim at all"
    window = text[text.index(anchor):text.index(anchor) + 320]
    assert "fireKickoff" in window, (
        f"{site}: the companion claim names no function — {window[:200]!r}")
    assert "`lloyd-client.ts`, `fireKickoff`" in text or "lloyd-client.ts`, `createBrowserSession`" in text, (
        f"{site}: the client citation is not in the symbol form")
    assert "createBrowserSession" in text, (
        f"{site}: the mint claim lost its symbol")


def test_no_site_cites_lloyd_client_ts_by_number_anywhere_in_the_working_tree():
    """Same claim as the git sweep, without git — a worktree walk over text files.

    Kept because the review runs in a worktree and `git grep` there is correct,
    but a checkout without git must not read as a pass: this walks the tracked
    extensions directly.
    """
    hits = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or path.suffix not in (".py", ".md", ".ts", ".tsx"):
            continue
        if ".git" in path.parts or "chrome-extension" == path.parent.name:
            continue
        if _TS_LINE_CITATION.search(path.read_text(encoding="utf-8", errors="ignore")):
            hits.append(str(path.relative_to(ROOT)))
    assert not hits, f"line-number citations to the client survive in {hits}"


# ── clause 5: the sibling citations in the same comment blocks ─────────────
#
# Found while re-reading the same paragraphs: `RightChatSidebar.tsx:196` lands on
# a closing brace, while the `platform: 'mission-control',` the sentence is about
# is at `:199`, inside the `api.createSession` call. Its two siblings in those
# blocks are correct and stay line-cited — `InnerVoicePage.tsx:145` really is
# `platform: 'mission-control',` and `:146` really is `inner_voice: true,`. The
# difference is that these are checked here, so a re-drift fails a test instead of
# quietly landing on a brace.

_WEB_CITATIONS = {
    "web/src/components/RightChatSidebar.tsx": "platform: 'mission-control',",
    "web/src/components/pages/InnerVoicePage.tsx": "platform: 'mission-control',",
}


@pytest.mark.parametrize("site", ["app/routers/sessions.py",
                                  "tests/test_session_platform_checks.py"])
def test_every_web_citation_in_the_platform_comment_lands_on_the_line_it_names(site):
    """A `.tsx:NN` in these two comments must be the platform post it claims to be.

    Not a ban on numbers here — these are the two files whose comment justifies
    `mission-control` being interactive, and a number that resolves is evidence.
    The rule is that the number must still say what the sentence says it says.
    """
    text = (ROOT / site).read_text(encoding="utf-8")
    flat = " ".join(text.split())
    cited = re.findall(r"(web/src/components/(?:pages/)?\w+\.tsx):(\d+)", flat)
    assert cited, f"{site} no longer cites either web sender at all"
    for rel, num in cited:
        want = _WEB_CITATIONS.get(rel)
        if want is None:
            continue
        lines = (ROOT / rel).read_text(encoding="utf-8").splitlines()
        got = lines[int(num) - 1].strip()
        assert got == want, (
            f"{site} cites {rel}:{num}, which is {got!r}, not the {want!r} the "
            "sentence claims is there")


def test_the_right_chat_sidebar_citation_names_the_call_it_lands_inside():
    """`api.createSession` beside the number, so a reader who arrives after a
    re-drift can still find the post — and so the sentence does not depend on the
    number alone for its meaning.
    """
    for site in ("app/routers/sessions.py", "tests/test_session_platform_checks.py"):
        flat = " ".join((ROOT / site).read_text(encoding="utf-8").split())
        i = flat.find("RightChatSidebar.tsx:")
        assert i >= 0, site
        assert "api.createSession" in flat[i:i + 120], (
            f"{site}: the sidebar citation carries a number and no call name")


def test_the_inner_voice_page_citation_is_left_at_the_line_that_resolves():
    """The sibling the item says must NOT be touched, pinned so it cannot drift
    along with the one that was wrong.
    """
    flat = " ".join((ROOT / "app" / "routers" / "sessions.py").read_text(
        encoding="utf-8").split())
    assert "InnerVoicePage.tsx:145" in flat, "the correct citation was rewritten too"
    line = (ROOT / "web" / "src" / "components" / "pages" / "InnerVoicePage.tsx"
            ).read_text(encoding="utf-8").splitlines()[144]
    assert line.strip() == "platform: 'mission-control',", line


# ─────────────────────── #3815: the reduction sidecar ───────────────────────
# `app/harness/microcompact.reduction_sidecar_path` writes
# `sessions/<sid>.microcompact-reduced.json` into the same `*.json` glob as the
# transcripts, and its payload is `{schema, cleared_call_ids, reduced_call_ids}` —
# no `platform` key at all. The `or "mission-control"` default below therefore made
# every sidecar look interactive: measured over the 107 sidecars on disk on
# 2026-11-05, `is_conversation_session` returned True for exactly the 2 whose id is
# chat-shaped (3-part), and the other 105 fell through to the Background listing.
# These nodes pin the count at 0. The naming rule itself is
# tests/test_microcompact_sidecar_naming.py; the denominators that consume this
# answer are tests/test_session_sidecar_denominators.py.

#: A payload of exactly the keys relief writes, and nothing else.
SIDECAR_PAYLOAD = {"schema": "microcompact-reduced.v1",
                   "cleared_call_ids": ["toolu_01A", "toolu_01B"],
                   "reduced_call_ids": []}


def test_a_reduction_sidecar_is_never_a_conversation_whatever_platform_it_carries():
    """#3815 clause 2: `is_conversation_session` is False for a sidecar NAME
    whatever platform the payload holds or defaults to, chat-shaped id included.

    The name is asked first, before the platform half, which is the only order that
    works: the payload relief writes has no `platform` key, so the platform half on
    its own answers with the `or "mission-control"` default and says True. Both id
    shapes are covered because both are on disk — 2 three-part
    (`20261029_092125_iv1da3.microcompact-reduced.json` is the oldest) and 105
    four-part — and a fix that leaned on the existing four-part shape rule would
    leave those 2 counting as conversations.
    """
    from app.sessions_io import is_conversation_session

    payloads = [
        ("no platform key at all — what relief actually writes", SIDECAR_PAYLOAD),
        ("the default the empty payload used to reach", {"platform": "mission-control"}),
        ("a human platform stamped by hand", {"platform": "telegram"}),
        ("a machine platform", {"platform": "autonomy"}),
        ("the bench platform", {"platform": "bench"}),
        ("an empty payload", {}),
    ]
    for label, payload in payloads:
        # Chat-shaped (3-part) sidecar: the case that measured True, 2 of 107.
        assert is_conversation_session(
            "20261029_092125_iv1da3.microcompact-reduced.json", payload) is False, label
        # Four-part sidecar: the case the old shape rule already hid in the
        # Background listing, asserted here so it stays a name decision and not an
        # accident of the shape half.
        assert is_conversation_session(
            "20261105_101010_autocode_76b7.microcompact-reduced.json",
            payload) is False, label


def test_the_sidecar_refusal_is_the_name_and_not_the_payload(tmp_path):
    """The control that makes the node above mean something.

    The SAME payload under the SAME name minus the suffix is a conversation — the
    no-platform default still fires for a real head, which is what keeps a
    pre-`platform`-field transcript from vanishing from the Chat tab (pinned by
    `test_a_four_part_id_is_never_a_conversation_whatever_its_platform` above). So the
    only thing separating True from False in the pair below is
    `.microcompact-reduced.json` on the end: if the guard were reading the payload
    instead of the name, both answers would be the same.
    """
    from app.sessions_io import is_conversation_session

    head = "20261029_092125_iv1da3"
    assert is_conversation_session(f"{head}.json", SIDECAR_PAYLOAD) is True
    assert is_conversation_session(
        f"{head}.microcompact-reduced.json", SIDECAR_PAYLOAD) is False


def test_the_sidecar_name_rule_is_reached_from_its_definition_not_restated():
    """`app/sessions_io.py` must not keep a third copy of the suffix.

    This file already carries one sanctioned restatement —
    `scripts/groundskeeper/retention-sweep.py`, stdlib-only, pinned to the writer by
    tests/test_microcompact_sidecar_naming.py. A second one inside the module that
    every router imports is the failure this item exists to prevent, and it is exactly
    what a local `.endswith(".microcompact-reduced.json")` in here would be.
    """
    import ast

    src = _DEFINITION.read_text(encoding="utf-8")
    tree = ast.parse(src)

    # Docstrings and comments may NAME the suffix — the prose is where the file
    # explains what it defers to. A STRING VALUE may not: that would be a copy of
    # the suffix, which is the thing with behaviour attached to it.
    doc_nodes = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef,
                             ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr) \
                    and isinstance(body[0].value, ast.Constant):
                doc_nodes.add(id(body[0].value))
    offenders = [c.value for c in ast.walk(tree)
                 if isinstance(c, ast.Constant) and isinstance(c.value, str)
                 and "microcompact-reduced" in c.value
                 and id(c) not in doc_nodes]
    assert offenders == [], (
        f"app/sessions_io.py holds the suffix as a value {offenders}; it must call "
        "app.harness.microcompact.is_reduction_sidecar (through is_session_head)")
    assert "from app.harness.microcompact import is_reduction_sidecar" in src, (
        "is_session_head no longer reaches the writer's predicate at its definition")


# ── The side-panel's page label reaches the chat row (#4688) ────────────────
#
# `PATCH /api/sessions/{id}/metadata` has exactly one writer and, until this
# round, no consumer anywhere in `web/src`: two comments promised a session-list
# page label that nothing rendered, so a rename of the payload shape was
# invisible to the whole suite. These two nodes pin the two halves of the path
# that now ends in `SessionRow` (web/src/components/SessionsPanel.tsx) — the
# merge, then the ship.
#
# Over HTTP where the write is involved, because the seam is the point: the
# PATCH lands through `sessions_io.mutate_session`, which resolves
# `sessions_io.SESSIONS_DIR`, while the GET reads the router's own module-level
# `SESSIONS_DIR` (`app/routers/sessions.py:18`) — a fixture that handed
# `_collect_chat_sessions` a directory of its own could not see a patch that
# never reached disk, which is precisely the failure a written-but-unread field
# hides.

#: The live write on disk when #4688 was triaged: platform `browser`, one
#: non-empty `browser_metadata` among the newest 400 session JSONs.
_BROWSER_SID = "20261128_091117_ivc296"
_PLAIN_SID = "20260916_135908_abc123"
_PAGE_URL = "https://www.youtube.com/watch?v=DhUtuBb41Ug"


def _write_session(tmp_path, sid, platform="browser", **extra):
    body = {"session_id": sid, "platform": platform, "title": "",
            "preview": "check out this tab", "messages": [], **extra}
    (tmp_path / f"{sid}.json").write_text(json.dumps(body), encoding="utf-8")
    return sid


def _patched_client(monkeypatch, tmp_path):
    import httpx

    import server
    from app import sessions_io
    from app.routers import sessions as sessions_router

    monkeypatch.setattr(sessions_router, "SESSIONS_DIR", tmp_path)
    # mutate_session resolves the directory from its own module, not the
    # router's; patching only the router writes into the live sessions dir.
    monkeypatch.setattr(sessions_io, "SESSIONS_DIR", tmp_path)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                             base_url="http://test")


@pytest.mark.anyio
async def test_the_metadata_patch_merges_and_the_chat_row_ships_it(tmp_path, monkeypatch):
    """PATCH merges into `browser_metadata`, and GET /api/sessions ships the pair.

    A second PATCH carrying only `{title}` must leave the earlier `url` in the
    row: the panel writes `{url, title}` at kickoff and then re-patches the
    title alone from `chrome.tabs.onUpdated`
    (`chrome-extension/src/background/service-worker.ts`), so a replacing write
    dropped the url out of every browser row the instant its tab finished
    loading — and `browserPageLabel` (web/src/lib/sessionLabel.ts) needs the url
    precisely while a title is still in flight.
    """
    _write_session(tmp_path, _BROWSER_SID)
    _write_session(tmp_path, _PLAIN_SID, platform="mission-control")

    async with _patched_client(monkeypatch, tmp_path) as client:
        first = await client.patch(
            f"/api/sessions/{_BROWSER_SID}/metadata",
            json={"url": _PAGE_URL, "title": "(218) Startups Are Side P"})
        assert first.status_code == 200, first.text
        assert first.json()["browser_metadata"] == {
            "url": _PAGE_URL, "title": "(218) Startups Are Side P"}, (
            "the kickoff PATCH did not echo the pair it wrote")

        second = await client.patch(
            f"/api/sessions/{_BROWSER_SID}/metadata",
            json={"title": "(218) Startups Are Side Projects Now"})
        assert second.status_code == 200, second.text
        merged = second.json()["browser_metadata"]
        assert merged == {"url": _PAGE_URL,
                          "title": "(218) Startups Are Side Projects Now"}, (
            f"a title-only re-patch must keep the url, got {merged}")

        rows = {r["id"]: r
                for r in (await client.get("/api/sessions")).json()["sessions"]}

    assert _BROWSER_SID in rows, (
        f"a platform=browser conversation must be listed; rows were {sorted(rows)}")
    assert rows[_BROWSER_SID]["browser_metadata"] == merged, (
        "GET /api/sessions shipped a different browser_metadata than the PATCH "
        f"wrote ({rows[_BROWSER_SID].get('browser_metadata')!r}), so the page "
        "label SessionRow renders would read an absent or stale pair")
    assert rows[_PLAIN_SID]["browser_metadata"] is None, (
        "the key must ship as null for a session with no page rather than go "
        "missing: browserPageLabel's empty answer is what stops the row "
        "rendering a blank line")


def test_the_chat_listing_ships_metadata_already_on_disk(tmp_path):
    """The row carries `browser_metadata` written by anything, not just the PATCH.

    #1064, #1143, #1271 and #2598 all cite this field as the witness that a
    `platform: browser` session is a human chat rather than a machine run, so
    the key's name is a contract in both directions: the ship here is the one
    place a reader of those items can see it, and renaming it has to redden a
    node before it silently strands four items' evidence and one rendered label.
    """
    from app.routers.sessions import _collect_chat_sessions

    _write_session(tmp_path, _BROWSER_SID,
                   browser_metadata={"url": _PAGE_URL,
                                     "title": "(218) Startups Are Side P"})
    _write_session(tmp_path, _PLAIN_SID, platform="mission-control")

    rows = {r["id"]: r for r in _collect_chat_sessions(tmp_path)["sessions"]}
    assert rows[_BROWSER_SID]["browser_metadata"] == {
        "url": _PAGE_URL, "title": "(218) Startups Are Side P"}, (
        "the field stopped riding on the row under the name both comments "
        "promise; SessionRow reads it through browserPageLabel")


# ── #5162: the two out-of-tree mints share the builder; the pin runs all three ─

#: How far a freshly minted `created_at` may sit from the wall clock and still be
#: the time it claims. Ten minutes: a mint writes its stamp in the same call that
#: returns the id, so anything larger is a wrong zone, not a slow reader — and
#: eight hours, the size of the defect this exists for, is far outside it.
STAMP_SKEW_SECONDS = 600


def _load_script_minter(rel: str, alias: str):
    """Load one `scripts/` minter as a module, by file path.

    The gate imports these as `scripts.automod.<name>`; a test loads them by path
    because that package's `__init__` is the automod CLI's own, and this file
    already loads `review.py` this way for the mint census above.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(alias, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stamp_is_offset_bearing(stamp: str) -> tuple[bool, str]:
    """Does `stamp` say what time it is, in a zone a reader can place?

    Three readings, all three load-bearing, because the shape the canary minted
    until #5162 — `time.strftime("%Y-%m-%dT%H:%M:%SZ")` on a UTC-8 box — survives
    the first two. Python 3.11's `datetime.fromisoformat` accepts the `Z`, so it
    parses; and it comes back tz-aware, so a `tzinfo is not None` check passes.
    What it cannot survive is the third reading: the instant it names is eight
    hours away from the wall clock it was written next to, so every age computed
    from it — a retention window, a session's own duration — is wrong by the
    box's offset. #1154 is the item that made session stamps offset-bearing
    (`app/sessions_io.py::session_now_iso`); this node is what keeps a mint from
    opting back out of it.

    Returns `(ok, why)` so a failing assert can say which reading failed rather
    than only that something did.
    """
    from datetime import datetime, timezone

    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError as exc:
        return False, f"does not parse as an ISO timestamp ({exc})"
    if parsed.tzinfo is None:
        return False, "parses naive: no offset, so the reader assumes a zone"
    skew = abs((datetime.now(timezone.utc) - parsed).total_seconds())
    if skew > STAMP_SKEW_SECONDS:
        return False, (f"names an instant {skew / 3600:.2f} h from the wall clock")
    return True, "offset-bearing and current"


def test_the_three_session_writers_agree_on_the_key_set(tmp_path, monkeypatch):
    """`create_session`, `write_session` and the canary mint, run into one
    directory, put three records with one key set on disk.

    The expected keys are read out of the file `create_session` itself wrote, not
    typed here: a hand-typed list drifts the same way the three literals did, and
    then the test and the code are wrong together with nobody the wiser.

    What they were wrong about, measured at base `5875dd132` by parsing the three
    dict literals out of the three files: `create_session` wrote 14 keys,
    `scripts/automod/review.py::write_session` 12 and
    `scripts/automod/canary_smoke.py` 7. The grader mint lacked exactly
    `experiment_id` and `inner_voice_evaluate_user_turns`; the canary mint those
    two plus `session_id`, `source`, `last_active`, `preview` and
    `message_count`. Nothing crashed, because every reader defaults a missing key
    (`app/sessions_io._session_fields_of`,
    `app/routers/_messages_inner_voice._session_iv_flags`) — which is the whole
    reason this is a pin rather than a bugfix, and why it had to be an execution
    comparison: two producers were omitting the field that makes a source's
    observability switch able to fire at all, and only a test that runs the
    mints can see an omission of that kind.

    The grader's record carries one key more than the canonical 14, named in the
    assert below: `start_cwd`, the #2701 pin that records the directory the round
    started outside of. It is added after the record is built, no chat session
    needs it, and this node requires it to be the ONLY difference — a mint that
    invents a second private key is the drift this node exists to catch.
    """
    import app.sessions_io as S
    from app.background_sources import AUTOMOD_REVIEW, OUT_OF_TREE_SOURCES

    monkeypatch.setattr(S, "SESSIONS_DIR", tmp_path)

    chat_id = S.create_session("20261213_000000_pin_0000",
                              title="the canonical writer", platform="chat")
    review = _load_script_minter("scripts/automod/review.py", "s5162_review")
    canary = _load_script_minter("scripts/automod/canary_smoke.py", "s5162_canary")
    review_id = review.write_session(tmp_path, item_id=5162,
                                     round_id="SM_PIN", model="primary")
    canary_id = canary.mint_canary_session(tmp_path, model="primary")

    def _keys(sid: str) -> set:
        assert (tmp_path / f"{sid}.json").exists(), (
            f"{sid} was returned by a writer that put no record on disk")
        return set(json.loads((tmp_path / f"{sid}.json").read_text(
            encoding="utf-8")).keys())

    canonical = _keys(chat_id)
    # The derived set must still be the one that can carry the switch, or the
    # comparison below is comparing a shrunk fixture and the drift returns.
    for key in ("experiment_id", "inner_voice_evaluate_user_turns", "session_id",
                "source", "last_active", "preview", "message_count"):
        assert key in canonical, f"{key} missing from the canonical record"

    records = {AUTOMOD_REVIEW: _keys(review_id), "canary": _keys(canary_id)}
    assert set(records) == set(OUT_OF_TREE_SOURCES), (
        "the registry and this node are checking different producers")
    assert records["canary"] == canonical, (
        f"the canary record drifted: missing {sorted(canonical - records['canary'])}, "
        f"extra {sorted(records['canary'] - canonical)}")
    assert records[AUTOMOD_REVIEW] - canonical == {"start_cwd"}, (
        f"the grader record carries the private keys "
        f"{sorted(records[AUTOMOD_REVIEW] - canonical)}; `start_cwd` (#2701) is "
        f"the only one it is allowed, and it may not lose the canonical set: "
        f"missing {sorted(canonical - records[AUTOMOD_REVIEW])}")
    assert canonical <= records[AUTOMOD_REVIEW]


def test_the_shared_session_builder_is_importable_without_the_app_package():
    """The gate can build a session record and cannot import the app package.

    `scripts/automod/review.py` runs inside the gate, where importing
    `app.sessions_io` means importing the world (config, paths, the KG) to get a
    dict literal — that is the reason both mints hand-typed one for as long as
    they did, and it is the excuse this node retires. The builder is loaded by
    file path in a child process that is given no `PYTHONPATH` and a cwd outside
    the checkout, so `import app` fails there by construction rather than by
    assertion; if `app/session_shape.py` ever grows an `app.` or `workers.`
    import, the load itself reddens. The AST leg names which import, because "the
    subprocess exited 1" is not a failure message anyone can act on.
    """
    import ast
    import os
    import subprocess
    import sys
    import tempfile

    builder = ROOT / "app" / "session_shape.py"
    tree = ast.parse(builder.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module)
    app_imports = sorted(m for m in imported
                         if m.split(".")[0] in ("app", "workers", "agent_mcp",
                                                "scripts"))
    assert not app_imports, (
        f"the shared builder imports the app package after all: {app_imports} — "
        f"and then the gate cannot mint through it")

    script = (
        "import importlib.util, json, sys\n"
        f"ROOT = {str(ROOT)!r}\n"
        "try:\n"
        "    import app  # noqa: F401\n"
        "except ImportError:\n"
        "    pass\n"
        "else:\n"
        "    sys.exit('the app package WAS importable, so this proves nothing')\n"
        "spec = importlib.util.spec_from_file_location('bare_shape', ROOT + "
        "'/app/session_shape.py')\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "rec = mod.session_record(session_id='20261213_000000_pin_0000',\n"
        "                        platform='worker', model='primary')\n"
        "rec['created_at'] = mod.session_now_iso()\n"
        "print(json.dumps(sorted(rec)))\n")
    # The inherited `PYTHONPATH` is the trap, and the gate is what sets it:
    # `scripts/automod/gate.py` runs the suite with `PYTHONPATH=<worktree>`, and a
    # child inherits the environment, so a spawned process can `import app` from
    # the checkout whatever its cwd is. That is why this node read green in a
    # hand-run shell and red at the gate's `tests` rung on commit `d1cbfde25` —
    # the child's own guard fired, on a true statement about the child's env and a
    # false one about the builder. The fix is on this side of the seam: hand the
    # child the environment this node claims to be testing. cwd outside the
    # checkout, stdin so no script directory joins `sys.path`, and no inherited
    # path are the three ways `import app` could reach a child, and all three are
    # closed here rather than one. The child's `sys.exit` guard stays as the second
    # instrument, which is what the stripped env makes meaningful: put an `app.`
    # import into the builder and the load still has to fail, while an inherited
    # path would only ever report the env.
    bare_env = {k: v for k, v in os.environ.items()
                if k not in ("PYTHONPATH", "PYTHONHOME")}
    with tempfile.TemporaryDirectory() as outside:
        done = subprocess.run([sys.executable, "-"], input=script, cwd=outside,
                              capture_output=True, text=True, timeout=120,
                              env=bare_env)
    assert done.returncode == 0, (
        f"the builder would not load without the app package:\n"
        f"{done.stdout}\n{done.stderr}")
    keys = json.loads(done.stdout.strip())
    assert "inner_voice_evaluate_user_turns" in keys and "experiment_id" in keys, keys


def test_neither_out_of_tree_mint_types_a_session_record():
    """Both script mints call the builder; neither file holds the literal back.

    "Hand-typing" is given a definition here rather than asserted by feel: a
    `dict` literal in one of these two files that carries both `created_at` and
    `platform` as keys is a session record, because that pair is what makes a
    record a record — an id-shaped dict with them is what a reader parses. The
    builder call is the positive half; without it the negative half would be
    satisfied by deleting the mint outright, which the census above already
    refuses and this one should too.
    """
    import ast

    for rel, func in (("scripts/automod/review.py", "write_session"),
                      ("scripts/automod/canary_smoke.py", "mint_canary_session")):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        typed = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                keys = {k.value for k in node.keys if isinstance(k, ast.Constant)}
                if {"created_at", "platform"} <= keys:
                    typed.append(node.lineno)
        assert not typed, (
            f"{rel} hand-types a session record again at line(s) {typed}; the "
            f"builder is `app/session_shape.py::session_record`")
        body = [n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == func]
        assert body, f"{rel} no longer defines {func}"
        calls = [n for n in ast.walk(body[0])
                 if isinstance(n, ast.Call)
                 and (getattr(n.func, "id", None) == "session_record")]
        assert calls, f"{rel}::{func} builds its record without the shared builder"


def test_the_canary_stamp_carries_the_offset_its_readers_assume(tmp_path):
    """The canary's `created_at` is a moment, not a wall clock wearing a `Z`.

    `scripts/automod/canary_smoke.py` stamped it
    `time.strftime("%Y-%m-%dT%H:%M:%SZ")`: the local time, formatted by hand, with
    a UTC designator appended that nothing had earned. On this box (UTC-8) every
    canary session was therefore filed eight hours in its own past, which is the
    number a retention window or a duration subtracts. The leg that reddens a
    regression is deliberately NOT read off this machine's zone — it constructs
    the exact shape (a UTC-8 wall clock, naive, with `Z` glued on) so the node
    fails the same way on a UTC runner, where the naive stamp would otherwise be
    indistinguishable from a correct one.
    """
    from datetime import datetime, timedelta, timezone

    canary = _load_script_minter("scripts/automod/canary_smoke.py", "s5162_canary_ts")
    sid = canary.mint_canary_session(tmp_path, model="primary")
    stamp = json.loads((tmp_path / f"{sid}.json").read_text(
        encoding="utf-8"))["created_at"]

    ok, why = _stamp_is_offset_bearing(stamp)
    assert ok, f"the canary's created_at ({stamp!r}) {why}"
    # And it is the LOCAL zone carrying the offset, not a Z coerced onto a UTC
    # box: the item's own post-landing check is that this box's stamp shows an
    # offset rather than a Z.
    assert stamp.endswith("Z") is False, (
        f"the canary stamp is {stamp!r}: a trailing Z on a UTC-8 box is the shape "
        f"this replaced, and `astimezone()` would have written -08:00")
    assert (datetime.fromisoformat(stamp).utcoffset()
            == datetime.now().astimezone().utcoffset()), stamp

    # The regression leg, zone-independent: 2026-12-13T00:00:00 in a UTC-8
    # timezone is a real instant; the same digits naive plus a Z is eight hours
    # away from it, and must be refused here on any box.
    offender = (datetime.now(timezone(timedelta(hours=-8)))
                .replace(tzinfo=None).isoformat(timespec="seconds") + "Z")
    ok, why = _stamp_is_offset_bearing(offender)
    assert not ok, (
        f"a naive local stamp wearing a Z ({offender!r}) passed the check, so the "
        f"check cannot tell a zone from a suffix and this node is decoration")
    # A stamp with no suffix at all is the other half of the same lie.
    ok, why = _stamp_is_offset_bearing(
        datetime.now().isoformat(timespec="seconds"))
    assert not ok, "a bare naive stamp passed the check"


def test_the_grader_posts_the_scope_its_session_source_names(tmp_path, monkeypatch):
    """The mint's `source` and the POST's `grant_scope` come from one literal.

    The mint and the turn are two surfaces: `write_session` writes a record whose
    `source` the server reads as the identity of the run, while `_grade_once`
    POSTs a `grant_scope` that is what the authority gate actually honours. They
    were two spellings of the same name (`"worker:automod-review"` typed into the
    payload), so renaming the source in the mint would have left the grader
    asking for a scope no source owns — and, worse, the run table would report
    one name while the sessions said another. This crosses that boundary by
    calling the real `_grade_once` with only its transport replaced, so the
    payload under test is the one the grader would have sent.
    """
    from app.background_sources import AUTOMOD_REVIEW

    review = _load_script_minter("scripts/automod/review.py", "s5162_scope")
    sent: dict = {}

    def _capture(url, payload, timeout):
        sent["url"], sent["payload"] = url, payload
        return iter(())          # no events: `_grade_once` is done either way

    monkeypatch.setattr(review, "_post_stream", _capture)
    sid = review.write_session(tmp_path, item_id=5162, round_id="SM_PIN",
                              model="primary")
    # The keys `run_grader` puts in the report it hands `_grade_once`, so the
    # call below is the call the gate makes rather than a partial one.
    report = {"ok": False, "error": "", "session_id": sid, "text": "",
              "stop_reason": None, "structured": None, "structured_error": ""}
    review._grade_once(report, backend="http://127.0.0.1:1", session_id=sid,
                       payload_prompt="grade this", timeout=5, model="primary",
                       max_turns=1)

    assert "payload" in sent, (
        "`_grade_once` reached no transport, so there was no payload to read and "
        "this node proved nothing about the scope it claims to pin")
    posted = sent["payload"]
    minted = json.loads((tmp_path / f"{sid}.json").read_text(encoding="utf-8"))
    assert posted["grant_scope"] == f"worker:{minted['source']}", (
        f"the grader POSTs {posted['grant_scope']!r} while its own session record "
        f"says source={minted['source']!r}")
    assert posted["grant_scope"] == f"worker:{AUTOMOD_REVIEW}"
    assert posted["session_id"] == sid
