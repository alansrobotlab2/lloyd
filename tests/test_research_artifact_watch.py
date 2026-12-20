"""Both absence arms of the research registry have a scheduled reader (#4273, #4971).

`ResearchStore.stats()` names two ways a note can be gone. `missing_artifacts`
({count, paths}) reports every topic row whose note is gone from disk, and until #4273
only a chat `research_stats` call or the CLI ever read it. `undurable_notes`
({count, ids}) reports every `written` row whose own snapshot copy refused to land, and
until #4971 nothing at all read it.
`workers.fleet_watchdog._check_research_artifacts` is now the deterministic reader of
both: through `app.research_store`, both arms recorded every run, alerting whenever this
read names a path or a row id the last record did not — one rule over both arms, and
whatever the count did on the way there, which is what #4743 widened out of #4273's
count-rise gate. The body names the newly-missing paths under a first sentence that
states which way the missing count actually moved, and says of an unsnapshotted row that
the vault note is the only copy rather than offering a restore that has nothing to work
from.

Where a body's parts sit in it is also tested here, because only part of a body is ever
read: `discord.home_channel` is null on this box, so an alert reaches a person solely
through `app.discord_notify._survive_the_dropped_alert`, which writes it to the daily note
as `message[:1000]`. The recover command and the sentence naming who may run it therefore
have to be inside that slice (#5250).

The registry here is the real `ResearchStore`, on the scratch path
`tests/conftest.py::_isolate_research_store` gives every test; the queue is a scratch
`WorkQueue`; `_alert` is captured through monkeypatch.
"""
import ast
import datetime as dt
import inspect
import json
import textwrap

import pytest

import workers.fleet_watchdog as fw
from app import research_store
from workers.queue import WorkQueue

NOW = dt.datetime(2026, 11, 25, 12, 0, tzinfo=dt.timezone.utc)


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setattr(fw, "_state", {})
    return WorkQueue(str(tmp_path / "watch.db"))


@pytest.fixture
def sent(monkeypatch):
    out: list[str] = []

    async def fake_alert(message):
        out.append(message)

    monkeypatch.setattr(fw, "_alert", fake_alert)
    return out


def _lose(path: str) -> None:
    """A row naming a note that is not on disk — the shape `stats()` counts."""
    s = research_store.store()
    tid = s.propose(f"a topic whose note {path} went missing")["id"]
    with s._connect() as conn:
        conn.execute("UPDATE topics SET status='archived', artifact_path=? WHERE id=?",
                     (path, tid))


def _restore(path: str) -> None:
    """A note stops being missing — the missing set loses this path.

    Seen from the watch, a `research_store recover` (#4723) is exactly this movement:
    the row stops naming a path that is gone. Clearing `artifact_path` performs that
    movement without writing a note into the scratch tree, and it is the same shape the
    pre-existing clause-4 fall case uses.
    """
    s = research_store.store()
    with s._connect() as conn:
        conn.execute("UPDATE topics SET artifact_path=NULL WHERE artifact_path=?",
                     (path,))


def _settle_undurable(tmp_path, monkeypatch, name: str) -> int:
    """A `written` row whose snapshot copy could not land — the producer's own shape.

    `_snapshot_note` never raises and never logs (`app/research_store.py:640-665`), so the
    whole of the trace is the row's `extra` and the `undurable_notes` arm `stats()` builds
    from it. Pointing the snapshot root *under a plain file* is the refusal: its
    `mkdir(parents=True, exist_ok=True)` raises `NotADirectoryError`, an `OSError`, which
    is exactly what `_snapshot_note` catches. The note itself is on disk, so the row lands
    in `undurable_notes` and NOT in `missing_artifacts` — which is the point of the two
    arms being separate.
    """
    note = tmp_path / name
    note.write_bytes(b"# a real note\n\n" + b"x" * 400)
    blocker = tmp_path / f"blocked-{name}"
    blocker.write_text("")                       # a file where a directory must be
    monkeypatch.setattr(research_store, "_default_note_store", blocker / "snaps")
    s = research_store.store()
    tid = s.propose(f"a note that cannot be snapshotted: {name}")["id"]
    s.finish(tid, "written", artifact_path=str(note))
    return tid


def _snapshot_landed(topic_id: int) -> None:
    """An id leaves the undurable arm: the row now records that its copy did land.

    This is the shrinking half of the arm's movement — the same shape a re-settled row
    makes from the watch's side, and it must stay silent (#4971 clause 2).
    """
    s = research_store.store()
    with s._connect() as conn:
        conn.execute("UPDATE topics SET extra=? WHERE id=?",
                     (json.dumps({"note_durable": True}), int(topic_id)))


def _record(queue) -> dict:
    return json.loads(queue.wm_get(fw._RESEARCH_ARTIFACT_WM_SOURCE,
                                   fw._RESEARCH_ARTIFACT_RECORD_KEY))


def _later(hours: float) -> dt.datetime:
    return NOW + dt.timedelta(hours=hours)


def test_the_check_reads_both_absence_arms_through_the_store(queue, tmp_path, monkeypatch):
    """#4971 clause 1, first half: both figures are the store's own `stats()` payload, and
    the reader names no database file and no subprocess — `app.research_store` is the only
    opener.

    The undurable arm comes from a real settle here, not from a hand-written `extra`: the
    reader's job is to carry what `_snapshot_note`'s failure leaves behind, and the only
    thing that proves it is reading the right FIELD is the producer writing it.
    """
    _lose("/nonexistent/research/one.md")
    tid = _settle_undurable(tmp_path, monkeypatch, "one.md")
    stats = research_store.store().stats()
    want, want_und = stats["missing_artifacts"], stats["undurable_notes"]
    got = fw._research_missing_artifacts()
    assert got == {"count": want["count"], "paths": want["paths"],
                   "undurable_notes": {"count": want_und["count"],
                                       "ids": want_und["ids"]}}, got
    assert got == {"count": 1, "paths": ["/nonexistent/research/one.md"],
                   "undurable_notes": {"count": 1, "ids": [tid]}}, (got, tid)
    assert want_und["ids"] == [tid] and want["count"] == 1, (
        "a row whose copy failed to land must NOT also be counted as missing from disk")
    for fn in (fw._research_missing_artifacts, fw._check_research_artifacts):
        # The executed code only: `ast.unparse` drops comments, and the docstring is
        # removed, since both may NAME the file this reader is forbidden to open.
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        body = tree.body[0].body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            tree.body[0].body = body[1:]
        code = ast.unparse(tree)
        assert "research_store" in code or fn is fw._check_research_artifacts
        for banned in ("sqlite3", "research.db", "subprocess", "_connect(", "open("):
            assert banned not in code, (fn.__name__, banned)


async def test_the_first_run_records_a_baseline_and_alerts_nothing(queue, sent):
    """Clause 2."""
    _lose("/nonexistent/research/a.md")
    _lose("/nonexistent/research/b.md")
    out = await fw._check_research_artifacts(queue, now=NOW)
    assert out["previous"] is None and out["alerted"] is False, out
    assert sent == []
    rec = _record(queue)
    assert rec["count"] == 2
    assert sorted(rec["paths"]) == ["/nonexistent/research/a.md",
                                    "/nonexistent/research/b.md"]


async def test_a_rise_alerts_with_both_counts_and_only_the_new_paths(queue, sent):
    """Clause 3."""
    _lose("/nonexistent/research/old.md")
    await fw._check_research_artifacts(queue, now=NOW)
    _lose("/nonexistent/research/new-1.md")
    _lose("/nonexistent/research/new-2.md")
    out = await fw._check_research_artifacts(queue, now=_later(7))
    assert out["alerted"] is True and len(sent) == 1, (out, sent)
    msg = sent[0]
    assert "from 1 to 3" in msg, msg
    assert "/nonexistent/research/new-1.md" in msg and "/nonexistent/research/new-2.md" in msg
    assert "/nonexistent/research/old.md" not in msg, (
        "a path already missing at the baseline is not news")
    assert sorted(out["new_paths"]) == ["/nonexistent/research/new-1.md",
                                        "/nonexistent/research/new-2.md"]


async def test_a_level_count_that_gained_a_newly_missing_note_alerts(queue, sent):
    """#4743 clause 1: the swap the count hides.

    `{count:2, paths:[a,b]}` then `{count:2, paths:[a,d]}` — b's note comes back and d's
    goes inside one window — is no rise, so the old gate printed nothing while a note
    really was missing. Since #4723 made `research_store recover` the routine way to put
    a note back, the restore half is one command and this window is ordinary.
    """
    _lose("/nonexistent/research/a.md")
    _lose("/nonexistent/research/b.md")
    await fw._check_research_artifacts(queue, now=NOW)

    _lose("/nonexistent/research/d.md")
    _restore("/nonexistent/research/b.md")
    out = await fw._check_research_artifacts(queue, now=_later(7))

    assert out is not None, "the 7 h window is outside the 6 h cadence, so it ran"
    assert out["previous"]["count"] == out["current"]["count"] == 2, out
    assert out["new_paths"] == ["/nonexistent/research/d.md"], out
    assert out["alerted"] is True, out
    assert len(sent) == 1, sent
    msg = sent[0]
    assert "/nonexistent/research/d.md" in msg, msg
    assert "/nonexistent/research/b.md" not in msg, (
        "the restored path left the missing set — re-listing it sends a reader to a "
        "note that is back on disk")
    assert "rose" not in msg, f"a level count must not be reported as a rise: {msg}"
    assert "python -m app.research_store recover" in msg, msg


async def test_a_falling_count_that_still_gained_a_newly_missing_note_alerts(queue, sent):
    """#4743 clause 1's hardest case, and why the rule is one condition not two.

    `{count:3, [a,b,c]}` → `{count:2, [a,d]}`: two notes back, one gone. The count FELL,
    so "alert on a swap but not on a fall" cannot be satisfied at the same time as "alert
    when a note went missing" — a lost note would go silent for the arithmetic reason
    that two others came back. The satisfiable rule is the one here: a newly-missing path
    fires, and the body says "fell" because that is what the numbers did.
    """
    _lose("/nonexistent/research/a.md")
    _lose("/nonexistent/research/b.md")
    _lose("/nonexistent/research/c.md")
    await fw._check_research_artifacts(queue, now=NOW)

    _lose("/nonexistent/research/d.md")
    _restore("/nonexistent/research/b.md")
    _restore("/nonexistent/research/c.md")
    out = await fw._check_research_artifacts(queue, now=_later(7))

    assert out is not None, "the 7 h window is outside the 6 h cadence, so it ran"
    assert out["previous"]["count"] == 3 and out["current"]["count"] == 2, out
    assert out["alerted"] is True, out
    assert out["new_paths"] == ["/nonexistent/research/d.md"], out
    assert len(sent) == 1, sent
    msg = sent[0]
    assert "fell from 3 to 2" in msg, msg
    assert "rose" not in msg, f"a falling count must not be reported as a rise: {msg}"
    assert "/nonexistent/research/d.md" in msg, msg
    assert "python -m app.research_store recover" in msg, msg


async def test_no_newly_missing_path_alerts_nothing_and_still_rewrites_the_record(queue,
                                                                                 sent):
    """Clause 2 (#4743) and #4273's clause 4 together: silence means `new_paths` is
    empty.

    Under #4273 this node's docstring read "no alert unless the count rose". The count is
    no longer the trigger, so what still holds here is the other half of that clause: an
    unchanged set alerts nothing, and so does a fall made only of notes coming back —
    that fall is a row clearing `artifact_path`, which removes a path from the missing
    set and adds none. The record follows every run either way, so the next comparison is
    against this run and not a stale high-water mark.
    """
    _lose("/nonexistent/research/x.md")
    _lose("/nonexistent/research/y.md")
    await fw._check_research_artifacts(queue, now=NOW)

    tie = await fw._check_research_artifacts(queue, now=_later(7))
    assert tie["alerted"] is False and sent == []
    assert _record(queue)["at"] == _later(7).isoformat()

    # A fall: one note restored by settling its row onto a path that now exists.
    s = research_store.store()
    with s._connect() as conn:
        conn.execute("UPDATE topics SET artifact_path=NULL WHERE artifact_path=?",
                     ("/nonexistent/research/x.md",))
    fall = await fw._check_research_artifacts(queue, now=_later(14))
    assert fall["alerted"] is False and sent == [], (fall, sent)
    rec = _record(queue)
    assert rec["count"] == 1 and rec["paths"] == ["/nonexistent/research/y.md"]

    # ...so a rise back to 2 is measured from 1, not from the old record of 2.
    _lose("/nonexistent/research/z.md")
    rise = await fw._check_research_artifacts(queue, now=_later(21))
    assert rise["alerted"] is True and "from 1 to 2" in sent[0], sent


async def test_the_cadence_holds_and_an_unreadable_registry_records_nothing(queue, sent):
    """The 6 h cadence (inside clause 5's 24 h bound), and a store that raises is
    recorded as no reading, never as a zero that a later rise would be measured from."""
    assert fw._RESEARCH_ARTIFACT_SCAN_SECONDS <= 24 * 3600
    assert await fw._check_research_artifacts(queue, now=NOW, reader=lambda: {
        "count": 0, "paths": []}) is not None
    assert await fw._check_research_artifacts(queue, now=_later(1)) is None

    def boom():
        raise research_store.StoreUnavailable("registry unreadable")

    assert await fw._check_research_artifacts(queue, now=_later(7), reader=boom) is None
    assert _record(queue)["count"] == 0, "the failed read overwrote the record"
    assert sent == []


def test_the_alarm_body_names_a_runnable_restore_command():
    """Clause 4 (#4723): an ask a reader cannot obey is not an alarm.

    The 2026-11-28 22:56 and 2026-11-29 04:56 lines both end "restore the note or
    re-settle the topic" (`memory/2026-11-28.md:44`, `memory/2026-11-29.md:18`) and name
    no command, while every other alarm in that window either named its command
    (`systemctl --user status lloyd-backend.service`) or self-cleared. The body now
    prints the restore route the registry actually has, and the assertion below keeps
    the sentence from outliving the CLI it advertises: the subcommand it names is the
    one `_main` registers.
    """
    msg = fw._research_artifact_message(
        {"count": 1, "paths": ["/vault/knowledge/research/old.md"]},
        {"count": 3, "paths": ["/vault/knowledge/research/old.md",
                               "/vault/knowledge/research/a.md",
                               "/vault/knowledge/research/b.md"]},
        ["/vault/knowledge/research/a.md", "/vault/knowledge/research/b.md"])
    assert "python -m app.research_store recover" in msg, msg
    for path in ("/vault/knowledge/research/a.md", "/vault/knowledge/research/b.md"):
        assert path in msg, msg
    assert "/vault/knowledge/research/old.md" not in msg.split("Missing now")[1], (
        "the restore line re-listed a path that was already missing at the baseline")

    # The advertised command exists: `recover` is registered by the CLI and is a
    # module-level callable, so nothing about this sentence is aspirational.
    assert '"recover"' in inspect.getsource(research_store._main), (
        "the alarm names a subcommand `python -m app.research_store` does not register")
    assert callable(research_store.recover)


def test_the_alarm_body_states_the_direction_the_two_counts_show():
    """#4743 clause 3: the first sentence takes its verb from the two counts.

    "rose from N to M" only when M>N. A level or falling fire names both counts and the
    newly-missing paths and claims no rise — a body that printed "rose from 3 to 2" would
    be a worse alarm than the silence it replaced, because the magnitude is what a reader
    triages first. All three branches keep #4723's restore command and list only the
    paths that are newly missing.
    """
    rise = fw._research_artifact_message(
        {"count": 1, "paths": ["/r/old.md"]},
        {"count": 3, "paths": ["/r/old.md", "/r/a.md", "/r/b.md"]},
        ["/r/a.md", "/r/b.md"])
    level = fw._research_artifact_message(
        {"count": 2, "paths": ["/r/a.md", "/r/b.md"]},
        {"count": 2, "paths": ["/r/a.md", "/r/d.md"]},
        ["/r/d.md"])
    fall = fw._research_artifact_message(
        {"count": 3, "paths": ["/r/a.md", "/r/b.md", "/r/c.md"]},
        {"count": 2, "paths": ["/r/a.md", "/r/d.md"]},
        ["/r/d.md"])

    assert "rose from 1 to 3" in rise, rise
    assert "rose" not in level, f"a level fire may not claim a rise: {level}"
    assert "count level" in level and "2 missing now, 2 at the last check" in level, level
    assert "rose" not in fall, f"a falling fire may not claim a rise: {fall}"
    assert "fell from 3 to 2" in fall, fall

    for label, msg, news in (("rise", rise, ("/r/a.md", "/r/b.md")),
                             ("level", level, ("/r/d.md",)),
                             ("fall", fall, ("/r/d.md",))):
        assert "python -m app.research_store recover" in msg, label
        after = msg.split("Missing now")[1]
        for path in news:
            assert path in after, (label, path)
        assert "/r/old.md" not in after, (
            f"{label}: a path missing at the baseline is not news")


# ── #4971: the watch reads, records, diffs and alerts on `undurable_notes` too ───────

async def test_the_record_written_on_every_run_names_both_arms(queue, sent, tmp_path,
                                                               monkeypatch):
    """#4971 clause 1, second half: the watermark record this run writes names both arms,
    so the NEXT window diffs against both.

    A first run baselines and stays silent; what it leaves behind is the whole contract,
    because an arm the record does not name has no previous value to diff against and so
    can never fire on a later run.
    """
    _lose("/nonexistent/research/a.md")
    tid = _settle_undurable(tmp_path, monkeypatch, "a.md")
    out = await fw._check_research_artifacts(queue, now=NOW)
    assert out["alerted"] is False and sent == [], (out, sent)
    rec = _record(queue)
    assert rec["count"] == 1 and rec["paths"] == ["/nonexistent/research/a.md"], rec
    assert rec["undurable_notes"] == {"count": 1, "ids": [tid]}, rec
    assert rec["at"] == NOW.isoformat(), rec


async def test_a_record_written_from_a_reader_lacking_the_arm_still_names_both(queue,
                                                                              sent):
    """#4971 clause 1 over a reader that predates it: the record is normalised, not copied.

    `_research_missing_artifacts` names both arms today, but the record is what the next
    window compares itself against, and a record that silently omits an arm makes that arm
    unreadable for every later run — the exact hole #4971 is closing.
    """
    out = await fw._check_research_artifacts(queue, now=NOW,
                                             reader=lambda: {"count": 0, "paths": []})
    assert out is not None and out["alerted"] is False, out
    assert _record(queue)["undurable_notes"] == {"count": 0, "ids": []}, _record(queue)


async def test_one_rule_over_both_arms_a_new_id_fires_a_level_or_shrinking_set_is_silent(
        queue, sent, tmp_path, monkeypatch):
    """#4971 clause 2: the fire condition is unchanged, applied to the ids as it is to the
    paths — newly-unlisted fires, unchanged or shrinking is silent.

    This is the same single rule #4743 settled for paths, not a second gate: an id the
    last record did not name is the finding whatever either count did, and a row whose
    copy later lands (the arm shrinking, the twin of a note being restored) is not news.
    """
    first = _settle_undurable(tmp_path, monkeypatch, "first.md")
    await fw._check_research_artifacts(queue, now=NOW)

    tie = await fw._check_research_artifacts(queue, now=_later(7))
    assert tie["alerted"] is False and tie["new_ids"] == [], tie
    assert sent == [], sent

    second = _settle_undurable(tmp_path, monkeypatch, "second.md")
    fire = await fw._check_research_artifacts(queue, now=_later(14))
    assert fire["alerted"] is True and fire["new_ids"] == [second], fire
    assert len(sent) == 1, sent
    # The rendered id LIST, not a substring of the prose: an alert body quotes item
    # numbers too, and `#1` must be matched against the ids it lists, not the sentences.
    assert sent[0].partition("topic id ")[2].partition(".")[0] == f"#{second}", sent[0]
    assert f"#{first}" not in sent[0], sent[0]
    assert "python -m app.research_store recover" not in sent[0], (
        "#4971 clause 4 through the check: an undurable-only alert must not advertise a "
        f"restore for a copy that was never written: {sent[0]}")

    _snapshot_landed(first)
    fell = await fw._check_research_artifacts(queue, now=_later(21))
    assert fell["alerted"] is False and fell["new_ids"] == [], fell
    assert len(sent) == 1, sent


async def test_both_arms_reading_zero_alerts_nothing_across_two_windows(queue, sent):
    """#4971 clause 3, first half: today's live state stays silent.

    Measured on 2026-12-07 at `6bba1ba68`: `stats()` reads `missing_artifacts {count: 0,
    paths: []}` and `undurable_notes {count: 0, ids: []}`. Silence is therefore the
    expected outcome of every window until one of the two arms moves, and this node is
    what stops the widening from turning the watch into a per-window reminder.
    """
    def both_zero():
        return {"count": 0, "paths": [], "undurable_notes": {"count": 0, "ids": []}}

    first = await fw._check_research_artifacts(queue, now=NOW, reader=both_zero)
    assert first["alerted"] is False and first["new_paths"] == [] \
        and first["new_ids"] == [], first
    second = await fw._check_research_artifacts(queue, now=_later(7), reader=both_zero)
    assert second["alerted"] is False and sent == [], (second, sent)
    assert _record(queue) == {"count": 0, "paths": [],
                              "undurable_notes": {"count": 0, "ids": []},
                              "at": _later(7).isoformat()}, _record(queue)


async def test_an_undurable_arm_over_a_record_naming_no_ids_alerts_once_naming_the_id(
        queue, sent):
    """#4971 clause 3, second half: `{count: 1, ids: [7]}` over a record naming no id
    alerts exactly once, and the body names id 7.

    Injected rather than produced, so the number in the alert is the number in the clause
    and the node says nothing about how the row came to be unsnapshotted — that seam is
    the real-settle node above.
    """
    def none():
        return {"count": 0, "paths": [], "undurable_notes": {"count": 0, "ids": []}}

    def one():
        return {"count": 0, "paths": [], "undurable_notes": {"count": 1, "ids": [7]}}

    assert await fw._check_research_artifacts(queue, now=NOW, reader=none) is not None
    out = await fw._check_research_artifacts(queue, now=_later(7), reader=one)
    assert out["alerted"] is True and out["new_ids"] == [7], out
    assert len(sent) == 1, sent
    assert "#7" in sent[0], sent[0]
    assert out["previous"]["undurable_notes"] == {"count": 0, "ids": []}, out


def test_an_undurable_fire_names_the_row_id_and_says_the_vault_note_is_the_only_copy():
    """#4971 clause 4, first half: no restore for a row that has nothing to restore from.

    `research_store recover` reads the snapshot directory (#4723), and an undurable row is
    precisely the one whose snapshot was never written — `recover_note` answers None for
    it. An alarm that told the reader to run it would send them to a file that does not
    exist, and the finding would be dismissed as a broken restore rather than acted on as
    the loss of the store's only second copy.
    """
    msg = fw._research_artifact_message(
        {"count": 0, "paths": [], "undurable_notes": {"count": 0, "ids": []}},
        {"count": 0, "paths": [], "undurable_notes": {"count": 1, "ids": [7]}},
        [], [7])
    assert "#7" in msg, msg
    assert "have no snapshot copy" in msg, msg
    assert "the note in the vault working tree is the only copy" in msg, msg
    assert "python -m app.research_store recover" not in msg, msg
    assert "rose" not in msg, f"a fire with nothing newly missing may not claim a rise: {msg}"


def test_a_mixed_fire_keeps_the_restore_and_its_direction_is_the_missing_arm_s_alone():
    """#4971 clause 4, second half: the two findings in one body, each with its own route.

    The restore sentence stays for the missing paths — that arm HAS copies — and the rose /
    level / fell verb keeps being computed from the `missing_artifacts` counts alone, even
    when the undurable arm is the one that moved most. A body that reported "rose from 0 to
    3" off a mixture of the two arms would send a reader to count notes that are fine.
    """
    msg = fw._research_artifact_message(
        {"count": 1, "paths": ["/r/old.md"],
         "undurable_notes": {"count": 0, "ids": []}},
        {"count": 3, "paths": ["/r/old.md", "/r/a.md", "/r/b.md"],
         "undurable_notes": {"count": 2, "ids": [7, 9]}},
        ["/r/a.md", "/r/b.md"], [7, 9])
    assert "rose from 1 to 3" in msg, msg
    head, sep, tail = msg.partition("have no snapshot copy")
    assert sep, f"the undurable section is absent: {msg}"
    assert "python -m app.research_store recover" in head, msg
    assert "python -m app.research_store recover" not in tail, (
        "the restore is offered for the missing paths, never for an unsnapshotted row")
    assert "#7" in tail and "#9" in tail, msg
    assert "/r/a.md" in head and "/r/b.md" in head, msg

    level = fw._research_artifact_message(
        {"count": 2, "paths": ["/r/a.md", "/r/b.md"],
         "undurable_notes": {"count": 0, "ids": []}},
        {"count": 2, "paths": ["/r/a.md", "/r/c.md"],
         "undurable_notes": {"count": 3, "ids": [7, 8, 9]}},
        ["/r/c.md"], [7, 8, 9])
    assert "rose" not in level, (
        "three rows newly unsnapshotted must not turn a level missing count into a rise: "
        f"{level}")


async def test_a_record_from_before_the_widening_baselines_the_undurable_arm(queue, sent,
                                                                            tmp_path,
                                                                            monkeypatch):
    """#4971 clause 5: the live record names no ids, and that is this arm's baseline.

    `_RESEARCH_ARTIFACT_RECORD_KEY` holds the value `eac75fb2` writes today —
    `{count, paths, at}` — and that is what is on disk right now (measured 2026-12-07 at
    `6bba1ba68`: `{"count": 0, "paths": [], "at": "2026-12-07T19:15:21.834420+00:00"}`).
    The first run after this lands therefore reads a payload with no `undurable_notes`
    key. It must record the ids, alert nothing, and keep diffing the missing arm against
    that record — and it must not INDEX the missing key, because the `except` two frames
    out logs "the previous record is unreadable; treating this run as the first" and
    returns None, which reads to the next reader as a registry outage and not as the shape
    bug it is.
    """
    queue.wm_set(fw._RESEARCH_ARTIFACT_WM_SOURCE, fw._RESEARCH_ARTIFACT_RECORD_KEY,
                 json.dumps({"count": 1, "paths": ["/nonexistent/research/live.md"],
                             "at": "2026-12-07T19:15:21.834420+00:00"}))
    tid = _settle_undurable(tmp_path, monkeypatch, "live.md")

    out = await fw._check_research_artifacts(queue, now=_later(7))
    assert out is not None, "a record with no undurable key read as an unreadable registry"
    assert out["alerted"] is False and out["new_paths"] == [] and out["new_ids"] == [], (
        "the run that first reads the second arm alerted instead of baselining it: that "
        f"row may have been unsnapshotted for weeks: {out}")
    assert out["previous"]["count"] == 1 and \
        out["previous"]["paths"] == ["/nonexistent/research/live.md"], (
        "the missing arm lost its baseline: the pre-widening record was not used as the "
        f"previous value: {out}")
    assert out["previous"]["undurable_notes"] == {"count": 0, "ids": []}, out
    assert sent == [], sent

    rec = _record(queue)
    assert rec["undurable_notes"] == {"count": 1, "ids": [tid]}, (
        f"the record rewrite dropped the new arm: {rec}")

    # The baseline is ONE run, not a permanent blindness, and the missing arm kept its
    # own: in the next window a path newly gone and a row newly unsnapshotted both fire,
    # and the id the baseline recorded is not re-reported as news.
    _lose("/nonexistent/research/after.md")
    second = _settle_undurable(tmp_path, monkeypatch, "second.md")
    again = await fw._check_research_artifacts(queue, now=_later(14))
    assert again["alerted"] is True, again
    assert again["new_paths"] == ["/nonexistent/research/after.md"], again
    assert again["new_ids"] == [second], again
    assert len(sent) == 1, sent
    assert "python -m app.research_store recover" in sent[0], sent[0]
    assert sent[0].partition("topic id ")[2].partition(".")[0] == f"#{second}", (
        "the alert must list exactly the ids that are news, matched against the id list "
        f"rather than as prose: {sent[0]}")
    assert f"#{tid}" not in sent[0], (
        f"an id the last record already named is not news: {sent[0]}")


def _bracketed_loss(tracked="never_tracked", pid_b=2836,
                    name="2026-12-04-single-agent-orchestration.md"):
    """One loss record shaped as `app.research_untracked_probe` writes it.

    The numbers are that item's measurements: a 240 s bracket (the shortest exposure
    measured over the twelve newest notes in `knowledge/research/` was 2 min 50 s, so a
    4 min beat is the cadence that can bracket it), the vault HEAD shas of two of today's
    real commits, and the live `agent-obsidian-sync` pid read off `supervisorctl status`
    on 2026-12-04.
    """
    return {
        "path": f"knowledge/research/{name}",
        "absolute_path": f"/home/alansrobotlab/obsidian/knowledge/research/{name}",
        "first_detected_missing_at": "2026-12-04T21:18:55+00:00",
        "bracket_start": "2026-12-04T21:14:55+00:00",
        "bracket_end": "2026-12-04T21:18:55+00:00",
        "bracket_seconds": 240,
        "tracked": tracked,
        "head_at_bracket_start": "3615b20a9",
        "head_at_bracket_end": "42cbab3ad",
        "sync_at_bracket_start": {"program": "agent-obsidian-sync", "state": "RUNNING",
                                 "pid": 2836, "uptime": "10 days, 7:52:03"},
        "sync_at_bracket_end": {"program": "agent-obsidian-sync", "state": "RUNNING",
                               "pid": pid_b, "uptime": "10 days, 7:56:03"},
        "sync_pid_changed_over_bracket": pid_b != 2836,
    }


def _probe_with(losses):
    def runner():
        return {"at": NOW.isoformat(), "losses": losses, "settled": [], "dropped": []}
    return runner


async def test_a_never_tracked_loss_alerts_naming_the_path_the_bracket_and_the_sync_state(
        queue, sent):
    """#4865 clause 4: the alert for a note that never reached a commit names the path,
    both ends of the bracket and its length in seconds, that `git log -- <path>` is empty,
    both sampled HEAD shas, and the `agent-obsidian-sync` program's state over the window.

    The recovery command is in the body too because every loss of this class has been
    recoverable and anonymous — the snapshot copy exists, so the reader's first act is
    `research_store recover`, not archaeology.
    """
    loss = _bracketed_loss()
    out = await fw._check_research_untracked(queue, now=NOW,
                                             probe_runner=_probe_with([loss]))
    assert out["alerted"] is True, out
    assert len(sent) == 1, sent
    msg = sent[0]
    assert loss["path"] in msg, msg
    assert loss["bracket_start"] in msg and loss["bracket_end"] in msg, msg
    assert "240 s" in msg, msg
    assert "never reached a commit" in msg.lower(), msg
    assert loss["head_at_bracket_start"] in msg, msg
    assert loss["head_at_bracket_end"] in msg, msg
    assert "agent-obsidian-sync" in msg, msg
    assert "2836" in msg, msg
    assert "research_store recover" in msg, msg
    # The limit of the claim, stated in the message itself. #4723's triage closed by
    # naming a deleter that turned out to be a path which never existed in this repo
    # (`scripts/obsidian_sync.py`), so an alert that reads as a verdict is how a guess
    # becomes the record — and this one reports a window the sync client could have used,
    # not a deletion it performed.
    assert "not a culprit" in msg.lower(), msg


async def test_a_sync_restart_inside_the_bracket_is_reported_as_a_restart(queue, sent):
    """A pid change across the bracket is a different sentence from an unchanged one, and
    the two imply opposite things about a restart being the trigger. Both forms have to be
    in the code, or the alert asserts whichever shape the sample reader happened to be in
    when it was written."""
    out = await fw._check_research_untracked(
        queue, now=NOW, probe_runner=_probe_with([_bracketed_loss(pid_b=3001)]))
    assert out["alerted"] is True and len(sent) == 1
    msg = sent[0]
    assert "3001" in msg and "restart" in msg.lower(), msg
    assert "live across the whole window" not in msg, msg


async def test_an_unreadable_sync_state_says_the_bracket_is_not_attributable(queue,
                                                                            sent):
    """"Could not ask" is never written as "was not running": with either end UNKNOWN the
    alert says the bracket cannot be attributed to the sync client, because a reader who
    was told the client was absent would go and check something that was in fact the
    deleter."""
    loss = _bracketed_loss()
    loss["sync_at_bracket_end"] = {"program": "agent-obsidian-sync", "state": "UNKNOWN",
                                  "pid": None,
                                  "reason": "exit 4: unix socket refused connection"}
    out = await fw._check_research_untracked(queue, now=NOW,
                                             probe_runner=_probe_with([loss]))
    assert out["alerted"] is True and len(sent) == 1
    msg = sent[0]
    assert "could not be read" in msg and "cannot be attributed" in msg, msg
    assert "live across the whole window" not in msg, msg


async def test_a_loss_of_a_path_with_commit_history_posts_nothing_new(queue, sent):
    """#4865 clause 4, second half: a path that reached a commit is a `git log` question
    the vault has already answered, and the registry arm above alerts on the registry's
    own loss of it (#4743) — so a second post for one loss is how an alarm teaches its
    reader to skip it. The record still comes back and still lands in `losses.jsonl`,
    because the durable half is the deliverable here and the alert is only its loud edge.
    """
    out = await fw._check_research_untracked(
        queue, now=NOW,
        probe_runner=_probe_with([_bracketed_loss(tracked="tracked")]))
    assert out["alerted"] is False, out
    assert sent == [], sent
    assert out["losses"][0]["tracked"] == "tracked", out


async def test_a_mixed_cohort_alerts_once_and_names_only_the_untracked_note(queue, sent):
    """The two arms of the classification inside one beat: a lost note that has commit
    history and a lost note that never had any are reported by the same probe run, and
    only the second is worth a post. With a mixed cohort the post must still be about one
    note — a message that pastes in the tracked path too would send the reader to check a
    deletion the vault's own history already names."""
    tracked, untracked = (_bracketed_loss(tracked="tracked",
                                          name="2026-12-03-sourcey-config-as-capability.md"),
                          _bracketed_loss(tracked="never_tracked"))
    out = await fw._check_research_untracked(
        queue, now=NOW, probe_runner=_probe_with([tracked, untracked]))
    assert out["alerted"] is True and len(sent) == 1, (out, sent)
    msg = sent[0]
    assert untracked["path"] in msg, msg
    assert tracked["path"] not in msg, msg
    assert "Research note deleted" in msg, msg


# ── #5197: the restore command now travels with its addressee ─────────────────
#
# `python -m app.research_store recover` was landed by #4723 as the thing to run when this
# alert fires, and it stayed the only sentence about who may run it. On 2026-12-13 an
# unattended Config Application lane read exactly that sentence on a day with no
# human-authored session, restored three notes into the vault working tree, and committed
# them — an act #4723 and #4860 reserve to a person. The command has to stay in the body
# (a person triaging a real loss needs it), so the fix is the addressee, and the addressee
# has to sit where the command sits: in the recoverable-loss arms, never in the undurable
# arm, which has nothing to restore from (#4971 clause 4).

RECOVER_COMMAND = "python -m app.research_store recover"

#: The clause both restore arms now end on, and which the undurable arm must never carry.
ADDRESSEE_CLAUSE = "it does not restore"


def test_the_restore_hint_keeps_the_command_and_names_the_person_it_addresses():
    """#5197 clause 3: the missing-artifact hint says who the command is for.

    Both halves are load-bearing. Drop the command and the alarm is a report with no
    route, which is the state #4723 landed to fix. Keep the command alone and the alarm is
    an instruction to whoever reads it, attended or not — which is what an unattended lane
    acted on. So the literal command stays and the addressee goes with it: a person, not a
    lane, and the wording states the reservation is #4723's and #4860's rather than
    inventing a new rule here.
    """
    hint = fw._RESEARCH_RESTORE_HINT
    assert RECOVER_COMMAND in hint, hint
    assert "person" in hint, f"the hint names no addressee: {hint}"
    assert ADDRESSEE_CLAUSE in hint, f"the hint never tells a lane to stop: {hint}"
    assert "lane" in hint, f"the addressee must exclude the automated reader too: {hint}"
    assert "#5197" in hint, f"the addressee must be traceable to its item: {hint}"

    # And it survives assembly into the arm, not just the constant it was written in.
    msg = fw._research_artifact_message(
        {"count": 0, "paths": [], "undurable_notes": {"count": 0, "ids": []}},
        {"count": 1, "paths": ["/r/gone.md"], "undurable_notes": {"count": 0, "ids": []}},
        ["/r/gone.md"], [])
    assert RECOVER_COMMAND in msg and ADDRESSEE_CLAUSE in msg, msg
    assert "/r/gone.md" in msg, msg


def test_the_untracked_loss_alert_addresses_the_same_person():
    """#5197 clause 4: the other alert that prints the command carries the addressee too.

    Two builders print `research_store recover` at a reader — the registry arm above and
    the never-tracked loss alert here — and a fix to one of them leaves the other printing
    a bare instruction. This alert is the one that fires for the class of loss the
    2026-12-13 restores were about, so leaving it unaddressed would leave the widest
    surface of the two unchanged.
    """
    msg = fw._research_untracked_loss_message([_bracketed_loss()])
    assert RECOVER_COMMAND in msg, msg
    assert "person" in msg, f"the alert names no addressee: {msg}"
    assert ADDRESSEE_CLAUSE in msg, f"the alert never tells a lane to stop: {msg}"
    assert "#5197" in msg, msg
    # The two claims the alert had before this change are still standing in it.
    assert "not a culprit" in msg.lower(), msg
    assert "never reached a commit" in msg.lower(), msg


def test_the_addressee_stays_inside_the_arms_that_have_a_copy_to_restore():
    """#5197 clause 5: an undurable fire gets neither command nor addressee.

    #4971 clause 4 already forbids the command in an undurable-only body and in the
    undurable section of a mixed one; the addressee sentence inherits that ban by the same
    reasoning, because a sentence explaining WHO may restore still tells a reader that
    restoring is on the table for a row whose snapshot was never written. A mixed fire is
    the real test: the restore arm and the undurable arm share one body, so the addressee
    has to be on the correct side of the split.
    """
    undurable = fw._research_artifact_message(
        {"count": 0, "paths": [], "undurable_notes": {"count": 0, "ids": []}},
        {"count": 0, "paths": [], "undurable_notes": {"count": 1, "ids": [7]}},
        [], [7])
    assert "#7" in undurable, undurable
    assert RECOVER_COMMAND not in undurable, undurable
    assert ADDRESSEE_CLAUSE not in undurable, (
        f"an undurable row has nothing to restore, so it may not be addressed: {undurable}")
    assert "person" not in undurable, (
        f"the addressee sentence leaked into a fire with no restore: {undurable}")

    mixed = fw._research_artifact_message(
        {"count": 1, "paths": ["/r/old.md"],
         "undurable_notes": {"count": 0, "ids": []}},
        {"count": 3, "paths": ["/r/old.md", "/r/a.md", "/r/b.md"],
         "undurable_notes": {"count": 2, "ids": [7, 9]}},
        ["/r/a.md", "/r/b.md"], [7, 9])
    head, sep, tail = mixed.partition("have no snapshot copy")
    assert sep, f"the undurable section is absent: {mixed}"
    assert RECOVER_COMMAND in head and ADDRESSEE_CLAUSE in head, mixed
    assert RECOVER_COMMAND not in tail, tail
    assert ADDRESSEE_CLAUSE not in tail, (
        f"the addressee must not follow a row that has no copy: {tail}")
    assert "#7" in tail and "#9" in tail, tail


# ── #5250: the pointer has to sit inside the 1000 chars the daily note keeps ─────
#
# A person never reads this alert in a terminal. `discord.home_channel` is null with an
# empty token by Alan's standing ruling, so `app.discord_notify.discord_alert` takes its
# drop branch and `_survive_the_dropped_alert` writes the body onto today's daily note as
# `message[:1000]` (`app/discord_notify.py:519`). One loss block is ~1000 chars on its own,
# so a recoverable paragraph placed AFTER the blocks is cut out of the line entirely:
# measured on the real 2026-12-12 payload, a one-note message is 2181 chars with the
# literal command at 1182 and its addressee at 1377, and a three-note message is 4204 chars
# with them at 3205 and 3400. The three untracked-loss lines in `memory/2026-12-12.md`
# (17:22, 19:24, 21:17 PST) are the shipped consequence — 1162-1163 chars each, 14 timestamp
# + 148 prefix + exactly 1000 of body, and none of them carries either substring — while the
# two registry lines that day do carry the command, because that body is short enough to fit.
# So the ordering is the deliverable here, and a test on the whole string would prove
# nothing: only the slice is read.

#: The three `never_tracked` losses the probe recorded for the fires of 2026-12-12 (PST),
#: copied verbatim out of `~/lloyd-data/research-untracked-probe/losses.jsonl` — the file
#: the alert's own pointer paragraph names. The stamps are UTC, which is why the brackets
#: read as 2026-12-13 for the fires of that afternoon. Committed rather than read at test
#: time because the gate runs the suite in a fresh data root where that path does not
#: exist, and because the offsets these nodes quote have to be derivable from bytes in the
#: diff.
_LOSS_UNICODE = {
    "absolute_path": ("/home/alansrobotlab/obsidian/knowledge/research/"
                      "2026-12-13-unicode-case-folding-versus-naive-lowercasing-for-"
                      "deduplicat.md"),
    "bracket_end": "2026-12-13T01:22:48.948739+00:00",
    "bracket_seconds": 284,
    "bracket_start": "2026-12-13T01:18:04.559980+00:00",
    "first_detected_missing_at": "2026-12-13T01:22:48.948739+00:00",
    "head_at_bracket_end": "1feea222f",
    "head_at_bracket_start": "1feea222f",
    "path": ("knowledge/research/2026-12-13-unicode-case-folding-versus-naive-"
             "lowercasing-for-deduplicat.md"),
    "sync_at_bracket_end": {
        "pid": 1755, "program": "agent-obsidian-sync",
        "raw": ("agent-obsidian-sync              RUNNING   pid 1755, uptime "
                "2 days, 23:53:45"),
        "state": "RUNNING", "uptime": "2 days, 23:53:45"},
    "sync_at_bracket_start": {
        "pid": 1755, "program": "agent-obsidian-sync",
        "raw": ("agent-obsidian-sync              RUNNING   pid 1755, uptime "
                "2 days, 23:49:00"),
        "state": "RUNNING", "uptime": "2 days, 23:49:00"},
    "sync_pid_changed_over_bracket": False,
    "tracked": "never_tracked",
}

_LOSS_HARMONY = {
    "absolute_path": ("/home/alansrobotlab/obsidian/knowledge/research/"
                      "2026-12-13-openai-s-harmony-response-format-documented-channel-"
                      "semantic.md"),
    "bracket_end": "2026-12-13T03:24:36.190906+00:00",
    "bracket_seconds": 268,
    "bracket_start": "2026-12-13T03:20:07.675561+00:00",
    "first_detected_missing_at": "2026-12-13T03:24:36.190906+00:00",
    "head_at_bracket_end": "d61a82c0d",
    "head_at_bracket_start": "d61a82c0d",
    "path": ("knowledge/research/2026-12-13-openai-s-harmony-response-format-documented-"
             "channel-semantic.md"),
    "sync_at_bracket_end": {
        "pid": 1755, "program": "agent-obsidian-sync",
        "raw": ("agent-obsidian-sync              RUNNING   pid 1755, uptime "
                "3 days, 1:55:32"),
        "state": "RUNNING", "uptime": "3 days, 1:55:32"},
    "sync_at_bracket_start": {
        "pid": 1755, "program": "agent-obsidian-sync",
        "raw": ("agent-obsidian-sync              RUNNING   pid 1755, uptime "
                "3 days, 1:51:03"),
        "state": "RUNNING", "uptime": "3 days, 1:51:03"},
    "sync_pid_changed_over_bracket": False,
    "tracked": "never_tracked",
}

_LOSS_LOOPED = {
    "absolute_path": ("/home/alansrobotlab/obsidian/knowledge/research/"
                      "2026-12-13-looped-multi-pass-decoding-independent-runs-of-the-"
                      "looped-qw.md"),
    "bracket_end": "2026-12-13T05:17:03.916920+00:00",
    "bracket_seconds": 251,
    "bracket_start": "2026-12-13T05:12:52.186358+00:00",
    "first_detected_missing_at": "2026-12-13T05:17:03.916920+00:00",
    "head_at_bracket_end": "d61a82c0d",
    "head_at_bracket_start": "d61a82c0d",
    "path": ("knowledge/research/2026-12-13-looped-multi-pass-decoding-independent-runs-"
             "of-the-looped-qw.md"),
    "sync_at_bracket_end": {
        "pid": 1755, "program": "agent-obsidian-sync",
        "raw": ("agent-obsidian-sync              RUNNING   pid 1755, uptime "
                "3 days, 3:47:59"),
        "state": "RUNNING", "uptime": "3 days, 3:47:59"},
    "sync_at_bracket_start": {
        "pid": 1755, "program": "agent-obsidian-sync",
        "raw": ("agent-obsidian-sync              RUNNING   pid 1755, uptime "
                "3 days, 3:43:48"),
        "state": "RUNNING", "uptime": "3 days, 3:43:48"},
    "sync_pid_changed_over_bracket": False,
    "tracked": "never_tracked",
}

#: The one fire that day carrying all three losses (`_check_research_untracked` posts the
#: whole untracked cohort of a beat in a single message), and the shape whose pre-fix
#: offsets — command at 3205, addressee at 3400 — are the furthest outside the fold.
_THREE_LOSSES = [_LOSS_UNICODE, _LOSS_HARMONY, _LOSS_LOOPED]

#: The addressee phrase as a person would search for it on the page. `ADDRESSEE_CLAUSE`
#: above is the lane-stopping half; this is the half that names WHO acts, and #5250 is
#: about that half reaching a human reader.
ADDRESSEE_PHRASE = "person reading this"

#: What the note line's body is cut to by `app/discord_notify._survive_the_dropped_alert`.
#: Repeated here as the number the assertions slice on, not imported: the cap is shared
#: with every other alarm and #5250 explicitly does not touch it.
DAILY_NOTE_FOLD_CHARS = 1000


def test_the_recover_command_precedes_the_first_loss_block():
    """#5250 clause 1: the recovery pointer comes before the evidence, not after it.

    The blocks are ~1000 chars each, so "after the blocks" is a sentence placed where the
    only reader of it cannot see it. This is the ordering stated as an ordering, so that a
    later refactor which re-sorts the paragraphs for looks rather than for reach restores
    the failure while every substring assertion in the file still passes.
    """
    msg = fw._research_untracked_loss_message([_LOSS_UNICODE])
    assert msg.index(RECOVER_COMMAND) < msg.index("- knowledge/research/"), (
        f"the recover command sits at {msg.index(RECOVER_COMMAND)} and the first loss "
        f"block at {msg.index('- knowledge/research/')}, so the pointer is once again "
        f"below a block and off the page: {msg[:200]}")
    assert msg.index(ADDRESSEE_PHRASE) < msg.index("- knowledge/research/"), msg


def test_one_real_loss_keeps_both_the_command_and_its_addressee_in_the_fold():
    """#5250 clause 2: on the real 2026-12-12 payload, both halves survive the cut.

    Asserted on `msg[:1000]` and not on `msg`, because the whole string is what the
    builder returns and the slice is what the human surface keeps — pre-fix the message
    contained both substrings (command at 1182, addressee at 1377 of 2181 chars) and yet
    reached the note with neither. Measured after the move: length 2186, command at 170,
    addressee at 370, and the first loss block opening at 650.
    """
    msg = fw._research_untracked_loss_message([_LOSS_UNICODE])
    assert len(msg) > DAILY_NOTE_FOLD_CHARS, (
        f"a {len(msg)}-char body fits the fold, so this node is no longer testing the "
        "shape that loses the pointer — it needs a real loss, not a stub")
    folded = msg[:DAILY_NOTE_FOLD_CHARS]
    assert RECOVER_COMMAND in folded, (
        f"the recover command is past the fold again; the note line ends at "
        f"{folded[-60:]!r}")
    assert ADDRESSEE_PHRASE in folded, (
        f"the addressee is past the fold again; the note line ends at {folded[-60:]!r}")
    # The lane-stopping half travels with them, at 628 of the same 1000.
    assert ADDRESSEE_CLAUSE in folded, folded


def test_a_three_note_fire_keeps_both_inside_the_fold_too():
    """#5250 clause 3: the multi-loss shape, which is the one that got worst.

    All three of the 2026-12-12 losses arrive in one message, because a beat posts its
    whole untracked cohort: pre-fix that body is 4204 chars with the command at 3205 and
    the addressee at 3400 — three times as far out of reach as the single-note case. A fix
    that front-loads only for one loss would pass the node above and still fail here.
    """
    msg = fw._research_untracked_loss_message(_THREE_LOSSES)
    assert len(msg) > DAILY_NOTE_FOLD_CHARS, len(msg)
    for loss in _THREE_LOSSES:
        assert loss["path"] in msg, f"a cohort fire dropped {loss['path']}: {msg}"
    folded = msg[:DAILY_NOTE_FOLD_CHARS]
    assert RECOVER_COMMAND in folded, folded[-120:]
    assert ADDRESSEE_PHRASE in folded, folded[-120:]
    assert ADDRESSEE_CLAUSE in folded, folded


def test_the_pointer_and_the_limit_of_claim_are_still_below_the_blocks():
    """#5250 clause 4: the move moved ONE paragraph, and nothing else.

    The `losses.jsonl`/`samples.jsonl` pointer is the durable half — the bracket, both
    HEAD shas and the sync state live in that file — and the candidate-not-culprit
    paragraph is the limit of the claim (#4723's triage closed by naming a deleter that
    does not exist in this repo). Both stay after the last loss block: they are read after
    the reader knows a copy exists and who may restore it, and moving them too would put
    the caveat inside the fold while the command it qualifies is outside it.
    """
    msg = fw._research_untracked_loss_message(_THREE_LOSSES)
    assert "`~/lloyd-data/research-untracked-probe/losses.jsonl`" in msg, msg
    assert "`samples.jsonl`" in msg, msg
    assert "This names a candidate's window, not a culprit:" in msg, msg
    pointer_at = msg.index("The bracket, both HEAD shas")
    last_block_at = max(msg.index(loss["path"]) for loss in _THREE_LOSSES)
    assert pointer_at > last_block_at, (
        f"the evidence pointer moved up with the recover paragraph: it is at {pointer_at} "
        f"and the last loss block starts at {last_block_at}")


def test_the_daily_note_line_written_for_a_research_loss_carries_both(monkeypatch):
    """#5250 clause 5: the seam, tested across it rather than from one side.

    `app/discord_notify._survive_the_dropped_alert` is the writer and the daily note is a
    vault file, so the observable is the string handed to `append_daily_alert_line` — the
    same capture idiom `tests/test_discord_notify_daily_note_collapse.py` uses for a
    refused note line. The fold is asserted to still be a fold: the line carries the sliced
    message and not one char more, because the 1000 cap is shared with every other alarm
    and is out of scope for #5250 — the fix had to be the ordering.
    """
    import app.autonomy as A
    from app.discord_notify import _survive_the_dropped_alert

    written: list[str] = []

    def record(body: str) -> bool:
        written.append(body)
        return True

    monkeypatch.setattr(A, "append_daily_alert_line", record)
    msg = fw._research_untracked_loss_message([_LOSS_UNICODE])
    _survive_the_dropped_alert(msg, "⚠️ Research note lost")

    assert len(written) == 1, (
        f"the research-loss alarm did not reach the note writer once: {written}")
    line = written[0]
    assert RECOVER_COMMAND in line, (
        f"the line on the daily note has no recover command; it ends at {line[-60:]!r}")
    assert ADDRESSEE_PHRASE in line, (
        f"the line on the daily note never says who may restore; it ends at "
        f"{line[-60:]!r}")
    assert msg[:DAILY_NOTE_FOLD_CHARS] in line, line[-80:]
    assert msg[:DAILY_NOTE_FOLD_CHARS + 1] not in line, (
        "the note line carries more than the 1000-char slice, so this node has stopped "
        "testing a fold: the cap in `app/discord_notify.py` is out of scope for #5250 and "
        "must not have been widened")
    # What sits below the cut is still cut — the `losses.jsonl` pointer of this body is at
    # 1662 of 2186, so it cannot be on the line. That is the shared cap's business, not this
    # item's, but it is the reason the ordering is load-bearing, so the node says so rather
    # than letting a widened cap silently un-pin the four nodes above it.
    assert "The bracket, both HEAD shas" not in line, (
        "the note line is no longer truncated at 1000, so the ordering #5250 fixed would "
        "stop being load-bearing without anything saying so")


# ── #5310: a witness that each arm READ, not merely RAN ────────────────────────────
#
# Both arms stamped their own cadence BEFORE the read — `_RESEARCH_ARTIFACT_SCAN_KEY`
# and `_RESEARCH_UNTRACKED_SAMPLE_KEY`, each written ahead of its arm's `run_in_executor` —
# and swallowed the read's failure into a `logger.exception` plus `return None`. The
# optimistic stamp has to stay optimistic — it is the retry throttle, and moving it past
# the read makes the 240 s probe re-read every ~30 s tick while the store is already
# raising — but an optimistic stamp is also the only field that looked like liveness. So
# an arm whose read raised in every window still advanced its stamp in every window and
# named none of them, and the payload it watches is the ambiguous kind: `python -m
# app.research_store stats` printed `missing_artifacts: {count: 0}` and
# `undurable_notes: {count: 0}` on 2026-12-18 whether the registry had been read and was
# clean or had never been read at all. Neither watermark source was read outside this
# module, so there was no staleness reader either, and none could be written against a
# stamp that advances on a window where nothing was read.
#
# The witness added here is `workers/dispatch_watch.py`'s shape — an attempt stamp, a
# clean stamp written only on a call that returned, and `verdict()` reading the attempt
# stamp only to tell a fault from a downtime — and it is PER ARM, because a process-level
# heartbeat cannot separate "the seat is dead"
# from "the seat runs and the read fails", and those need opposite responses.

#: The witness keys, one set per arm, under that arm's own watermark source. Read from
#: the module rather than spelled so a rename fails these nodes instead of silently
#: asserting against a key nothing writes.
CLEAN_KEY = fw._RESEARCH_CLEAN_READ_KEY
FAIL_KEY = fw._RESEARCH_FAILED_READ_KEY
BLIND_ALERT_KEY = fw._RESEARCH_BLIND_ALERT_KEY


def _registry_boom():
    raise research_store.StoreUnavailable("registry unreadable")


def _probe_boom():
    raise OSError("fatal: not a git repository: /home/alansrobotlab/obsidian/.git")


class _Arm:
    """One research watch arm, driven through the arguments it actually takes.

    The two arms inject their read under different keywords (`reader` against
    `probe_runner`) and are judged on different clocks (6 h against 240 s), so a node that
    claims to cover both has to address each arm as it is rather than copy the other's
    call — and each has the other's failure: a registry that will not open, and a vault
    that will not be listed.
    """

    def __init__(self, fn, source, attempt_key, cadence, ok_reading, reader_kwarg, boom):
        self.fn = fn
        self.source = source
        self.attempt_key = attempt_key
        self.cadence = cadence
        self.ok_reading = ok_reading
        self.reader_kwarg = reader_kwarg
        self.boom = boom

    def later(self, when, windows: float) -> dt.datetime:
        """`when` plus a whole number of THIS arm's cadences (a call that is due)."""
        return when + dt.timedelta(seconds=self.cadence * windows)

    async def run(self, queue, when, *, failing=False, reading=None):
        source = (self.boom if failing else
                  ((lambda: reading) if reading is not None else
                   (lambda: self.ok_reading)))
        return await self.fn(queue, now=when, **{self.reader_kwarg: source})

    def stamp(self, queue, key, when) -> None:
        queue.wm_set(self.source, key, when.isoformat())

    def read(self, queue, key):
        return queue.wm_get(self.source, key)


ARMS = {
    "artifacts": _Arm(
        fw._check_research_artifacts, fw._RESEARCH_ARTIFACT_WM_SOURCE,
        fw._RESEARCH_ARTIFACT_SCAN_KEY, fw._RESEARCH_ARTIFACT_SCAN_SECONDS,
        {"count": 0, "paths": []}, "reader", _registry_boom),
    "untracked": _Arm(
        fw._check_research_untracked, fw._RESEARCH_UNTRACKED_WM_SOURCE,
        fw._RESEARCH_UNTRACKED_SAMPLE_KEY, fw._RESEARCH_UNTRACKED_SAMPLE_SECONDS,
        {"at": NOW.isoformat(), "losses": [], "settled": [], "dropped": []},
        "probe_runner", _probe_boom),
}

ARM_PARAMS = [pytest.param("artifacts", id="artifacts"),
              pytest.param("untracked", id="untracked")]


@pytest.mark.parametrize("which", ARM_PARAMS)
async def test_a_failed_read_is_witnessed_and_only_a_clean_read_moves_the_stamp(queue,
                                                                              sent,
                                                                              which):
    """#5310 clauses 1 and 2, executed on both arms.

    The failed window gets its own durable instant, and the clean-read stamp does not
    move on it — which is the whole witness, since the stamp's age is what a later reader
    measures. A success writes no failure marker: the marker means "this window raised",
    not "the arm ran".
    """
    arm = ARMS[which]
    assert await arm.run(queue, NOW) is not None
    assert arm.read(queue, CLEAN_KEY) == NOW.isoformat(), (
        "a read that returned did not advance the clean-read stamp")
    assert arm.read(queue, FAIL_KEY) is None, (
        "a read that returned wrote a failure marker, so the marker no longer means "
        "anything a reader can act on")

    failed = arm.later(NOW, 1.05)
    assert await arm.run(queue, failed, failing=True) is None
    assert arm.read(queue, FAIL_KEY) == failed.isoformat(), (
        "the failed window left no durable record of its own — the silence this item is "
        "about")
    assert arm.read(queue, CLEAN_KEY) == NOW.isoformat(), (
        "a failed read advanced the clean-read stamp, so an arm that read nothing now "
        "looks like an arm that read something")

    back = arm.later(failed, 1.05)
    assert await arm.run(queue, back) is not None
    assert arm.read(queue, CLEAN_KEY) == back.isoformat()
    # The marker is the LAST failed instant, not a currently-blind flag: a recovery does
    # not erase the fact that the window before it raised.
    assert arm.read(queue, FAIL_KEY) == failed.isoformat(), (
        "a completed read cleared the last failure instant, so a reader can no longer "
        "ask when the arm last went wrong")


@pytest.mark.parametrize("which", ARM_PARAMS)
async def test_an_arm_still_failing_past_two_of_its_own_cadences_posts_and_reposts_only(
        queue, sent, which):
    """#5310 clause 3: the blind alarm, its contents, and its 24 h ceiling.

    Two of the arm's OWN cadences, not a duration: the bound has to mean 12 h to the
    registry arm and 8 min to the probe, which are the two clocks the item names. The
    first failed window is silent because the arm is not yet two cadences unread.
    """
    assert fw._RESEARCH_BLIND_FACTOR == 2.0, (
        "the contract's bound is two of the arm's own cadences")
    arm = ARMS[which]
    assert await arm.run(queue, NOW) is not None
    assert await arm.run(queue, arm.later(NOW, 1.05), failing=True) is None
    assert sent == [], (
        "the arm posted on its first failed window, before it is two cadences unread")

    blind_at = arm.later(NOW, 2.05)
    assert await arm.run(queue, blind_at, failing=True) is None
    assert len(sent) == 1, sent
    msg = sent[0]
    assert arm.fn.__name__ in msg, f"the alert does not name the arm: {msg}"
    assert NOW.isoformat() in msg, f"the alert does not carry the last good read: {msg}"
    assert "at least 2" in msg, f"the alert does not say how long it has been blind: {msg}"
    assert arm.read(queue, BLIND_ALERT_KEY) == blind_at.isoformat(), (
        "the alarm's own cooldown instant was not persisted, so a restart would re-post")

    # Once per 24 h, not once per window: for the probe that is the difference between
    # one line a day and 216.
    for k in (3.05, 3.5):
        assert await arm.run(queue, arm.later(NOW, k), failing=True) is None
    assert len(sent) == 1, (
        f"a blind arm posted {len(sent)} times while its cooldown was still open")


@pytest.mark.parametrize("which", ARM_PARAMS)
async def test_a_blind_arm_re_posts_once_the_cooldown_is_spent(queue, sent, which):
    """#5310 clause 3, second half: the cooldown expires, it does not latch.

    The stamps are seeded rather than walked. The re-post is 24 h out and the probe's beat
    is 240 s, so walking the fleet there is 362 calls to assert one line of arithmetic —
    and every one of them would go through the cadence gate rather than testing the
    cooldown, which is the thing under test.
    """
    arm = ARMS[which]
    aged = 2.5 * arm.cadence

    def seed(when, *, alert_ago=None):
        arm.stamp(queue, CLEAN_KEY, when - dt.timedelta(seconds=aged))
        arm.stamp(queue, arm.attempt_key,
                  when - dt.timedelta(seconds=arm.cadence * 1.1))
        if alert_ago is not None:
            arm.stamp(queue, BLIND_ALERT_KEY, when - dt.timedelta(seconds=alert_ago))

    # Never posted: the alarm goes out.
    t1 = NOW
    seed(t1)
    assert await arm.run(queue, t1, failing=True) is None
    assert len(sent) == 1, sent

    # Posted an hour ago: suppressed, and the suppression does not consume the condition.
    t2 = NOW + dt.timedelta(hours=1)
    seed(t2, alert_ago=3600)
    assert await arm.run(queue, t2, failing=True) is None
    assert len(sent) == 1, (
        f"a blind arm posted twice in an hour: {len(sent)} posts")

    # The instant the alarm last went out is what ages, so 25 h on it is a fresh post.
    t3 = NOW + dt.timedelta(hours=2)
    seed(t3, alert_ago=25 * 3600)
    assert await arm.run(queue, t3, failing=True) is None
    assert len(sent) == 2, (
        "a month-long blindness gets one post for the month, which is the silence this "
        f"item filed: {len(sent)} posts")


@pytest.mark.parametrize("which", ARM_PARAMS)
async def test_an_arm_that_was_not_run_at_all_announces_nothing(queue, sent, which):
    """#5310 clause 4: a restart is not a blind watch.

    Both stamps aged the same distance is the shape of a seat that was down (or a step that
    was never scheduled), and the alarm must not fire on it: an alert that goes out on
    every restart is an alert that gets skipped on the one restart that mattered. The
    failed read this call makes is still recorded, so the silence is the verdict's, not an
    abandoned witness.
    """
    arm = ARMS[which]
    down = NOW - dt.timedelta(days=3)
    arm.stamp(queue, CLEAN_KEY, down)
    arm.stamp(queue, arm.attempt_key, down)

    assert await arm.run(queue, NOW, failing=True) is None
    assert sent == [], (
        f"a seat that had been down for three days was reported as a blind watch: {sent}")
    assert arm.read(queue, FAIL_KEY) == NOW.isoformat(), (
        "the silence was implemented by skipping the witness, so the failed window that "
        "did happen is unrecorded again")


async def test_a_failed_read_still_returns_none_and_leaves_the_last_good_record(queue,
                                                                              sent):
    """#5310 clause 5: the witness is additive and the old failure contract stands.

    `test_the_cadence_holds_and_an_unreadable_registry_records_nothing` already pins this
    for the cadence and the record; the node here is the same contract re-pinned against
    the keys this change adds, so the change is graded on it rather than on its
    predecessor: a raised read still returns None, and the last good `missing_artifacts`
    record still holds the reading it was given rather than the zero a failed read would
    have written.
    """
    arm = ARMS["artifacts"]
    good = {"count": 1, "paths": ["/nonexistent/research/keep.md"]}
    assert await arm.run(queue, NOW, reading=good) is not None
    assert _record(queue)["paths"] == ["/nonexistent/research/keep.md"], _record(queue)

    assert await arm.run(queue, arm.later(NOW, 1.4), failing=True) is None
    rec = _record(queue)
    assert rec["count"] == 1 and rec["paths"] == ["/nonexistent/research/keep.md"], (
        f"a failed read rewrote the diff baseline: {rec}")
    assert arm.read(queue, CLEAN_KEY) == NOW.isoformat(), (
        "the record was preserved but the clean-read stamp moved, which is the "
        "distinction the witness exists to keep")
    assert sent == []


def test_the_blind_alert_is_actionable_inside_the_slice_the_daily_note_keeps():
    """#5310 clause 3's deliverable, on the surface that is actually read.

    A person never reads this alert in a terminal: `discord.home_channel` is null with an
    empty token by Alan's standing ruling, so `discord_alert` takes its drop branch and
    `_survive_the_dropped_alert` writes `message[:1000]` onto today's daily note
    in `_survive_the_dropped_alert`). So the arm's name, its last completed read, how long
    it has been blind, the per-arm action and the log line to grep have to all sit above
    the cut. The body is longer than the cut (1174 chars on the registry arm's own strings,
    measured here), so the cut is real and the ordering it cuts by is what is being pinned:
    #5250 is the incident in which an alert that worked put its command at 1182 and the
    human's copy never saw it.
    """
    # The action string is the module's own, not a short stand-in, because this node's
    # subject IS length: a paraphrased action makes the body shorter than the one that
    # ships and the assertions below pass on a message nobody will ever read.
    msg = fw._research_blind_message(
        arm="_check_research_artifacts", source=fw._RESEARCH_ARTIFACT_WM_SOURCE,
        cadence_seconds=fw._RESEARCH_ARTIFACT_SCAN_SECONDS,
        fail_log=fw._RESEARCH_ARTIFACT_FAIL_LOG,
        clean=NOW, now=NOW + dt.timedelta(hours=13), unread=2,
        action=fw._RESEARCH_ARTIFACT_BLIND_ACTION)
    folded = msg[:DAILY_NOTE_FOLD_CHARS]
    assert len(msg) > DAILY_NOTE_FOLD_CHARS, (
        f"the body is {len(msg)} chars, so the fold no longer cuts anything and this node "
        "has stopped bounding where the reader's copy ends")
    assert "_check_research_artifacts" in folded, msg[:DAILY_NOTE_FOLD_CHARS]
    assert NOW.isoformat() in folded, folded[-120:]
    assert "at least 2" in folded, folded[-120:]
    assert fw._RESEARCH_ARTIFACT_FAIL_LOG in folded, folded[-120:]
    assert "python -m app.research_store stats" in folded, folded[-120:]
    # What the cut takes is the ordering question, and it is the part that survives this
    # body being lengthened: the watermark keys and the retry-throttle note come after the
    # log line, so when the fold bites it drops the database pointer and keeps the four
    # facts a person acts on. Measured on the shipped strings (1174 chars) the keys are at
    # 837 and the throttle note at 1054, so the cut lands inside the keys paragraph today.
    assert fw._RESEARCH_CLEAN_READ_KEY in msg, msg
    assert msg.index(fw._RESEARCH_CLEAN_READ_KEY) > msg.index(
        fw._RESEARCH_ARTIFACT_FAIL_LOG), (
        "the keys paragraph moved above the log line, so the next lengthening cuts an "
        "actionable fact instead of a pointer")
    assert "retry throttle" not in folded, (
        "the tail moved up past the fold, which means something above it grew and one of "
        "the five assertions above has stopped meaning anything")
