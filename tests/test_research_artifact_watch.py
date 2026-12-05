"""The research registry's missing-artifact count has a scheduled reader (#4273).

`ResearchStore.stats()["missing_artifacts"]` reports every topic row whose note is gone
from disk, and until #4273 only a chat `research_stats` call or the CLI ever read it.
`workers.fleet_watchdog._check_research_artifacts` is the deterministic reader: through
`app.research_store`, recorded every run, alerting whenever the missing set gained a
path the last record did not name — whatever the count did on the way there, which is
what #4743 widened out of #4273's count-rise gate — and naming the newly-missing paths
under a first sentence that states which way the count actually moved.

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


def _record(queue) -> dict:
    return json.loads(queue.wm_get(fw._RESEARCH_ARTIFACT_WM_SOURCE,
                                   fw._RESEARCH_ARTIFACT_RECORD_KEY))


def _later(hours: float) -> dt.datetime:
    return NOW + dt.timedelta(hours=hours)


def test_the_check_reads_the_count_and_paths_through_the_store(queue):
    """Clause 1: the figure is the store's own `stats()` payload, and the reader names
    no database file and no subprocess — `app.research_store` is the only opener."""
    _lose("/nonexistent/research/one.md")
    want = research_store.store().stats()["missing_artifacts"]
    got = fw._research_missing_artifacts()
    assert got == {"count": want["count"], "paths": want["paths"]} == {
        "count": 1, "paths": ["/nonexistent/research/one.md"]}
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


# ── #4865 clause 4: the alert for a never-committed loss; nothing new for a tracked one ─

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
