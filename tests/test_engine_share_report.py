"""#4240 clause tests for `app/engine_share.py`: the share, its floor, its ceiling.

The corpus is seeded through `app.transcript_entries` — the builders
`app/routers/messages.py` and `app/run_recorder.py` use themselves — and through
`usage_store.record_usage`, so the reader is pinned against the rows the writers
really persist. That matters because one turn writes TWO stats shapes: the
per-iteration block (which rides on the flushed text row AND on the tool-call row
of the same iteration, so an unguarded sum counts it twice) and the turn-total
`stream_stats` block (whose `duration_ms` is the whole turn, and which the item's
literal reading sums as if it were engine time).

Those are the two mistakes the triage measurement caught on live data, and they
are distinguishable by number. On the `autotriage` fixture the correct share is
0.300; skipping the de-dupe says 0.400; also taking the turn-total row says
1.400 — above 1.0, which is what the triage found in 1,258 of 1,503 live
sessions. Each fixture class is built so exactly one misreading produces its
published number.

A missing duration is the third failure mode and the one that reads silently as a
fast engine: `owed-check` carries transcripts with no stats at all (#1052's
reconstructed rows), and the report must answer with a coverage fraction and a
refusal, never a share.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from app import engine_share, paths, usage_store
from app.transcript_entries import (build_assistant_text_entry, build_tool_call,
                                    build_tool_call_entry,
                                    build_tool_result_entry)

TODAY = date(2026, 11, 17)


def _iter_stats(iteration: int, duration_ms: int) -> dict:
    """What the writers stamp on an iteration that ended in a tool call: the
    per-iteration block — `iteration` present, `num_turns` absent."""
    return {"input_tokens": 100, "output_tokens": 5, "cache_read": 50,
            "cache_create": 0, "duration_ms": duration_ms,
            "iteration": iteration, "model": "primary"}


def _turn_stats(duration_ms: int, num_turns: int) -> dict:
    """`stream_stats` as the eager path writes it on the turn's last row."""
    return {"input_tokens": 400, "output_tokens": 12, "cache_create": 0,
            "cache_read": 200, "cost_usd": None, "duration_ms": duration_ms,
            "num_turns": num_turns, "model": "primary"}


def _write_session(root, *, sid: str, day: str, source: str,
                   platform: str = "worker", iterations: list,
                   turn_ms: int, num_turns: int, tool_ms: int, tool_calls: int,
                   duplicate_stats: bool = True,
                   measured_turn_row: bool = True,
                   tool_batch_ms: "int | None" = None):
    """One transcript plus its usage row, shaped the way the writers shape them.

    `iterations` is the list of `(iteration, engine_ms)` blocks that reached a
    stats row. With `duplicate_stats` each block rides on BOTH a flushed text row
    and the tool-call row of its own iteration, exactly as the eager chat path
    writes an iteration that streamed prose and then called a tool.
    `measured_turn_row` adds the final assistant row whose stats are
    `stream_stats` — the turn-total block the scoping rule must reject.
    """
    entries: list[dict] = []
    stamp = f"{day}T09:00:00"
    for iteration, duration_ms in iterations:
        stats = _iter_stats(iteration, duration_ms)
        if duplicate_stats:
            entries.append(build_assistant_text_entry(
                f"thinking out loud {iteration}", timestamp=stamp,
                stats=dict(stats), turn_id="t1"))
        entries.append(build_tool_call_entry(
            build_tool_call(f"c{iteration}", "Bash", "{}"),
            timestamp=stamp, stats=stats, turn_id="t1"))
        entries.append(build_tool_result_entry(
            f"c{iteration}", "ok", timestamp=stamp, turn_id="t1"))
    if measured_turn_row:
        entries.append(build_assistant_text_entry(
            "the answer", timestamp=stamp, stats=_turn_stats(turn_ms, num_turns),
            turn_id="t1"))
    else:
        # #1052's reconstructed rows: `_tool_pair(..., evt=None)` and
        # `_unpersisted_pairs` persist a row with stats ABSENT, not zero, so the
        # transcript has content and the numerator has nothing.
        entries.append(build_assistant_text_entry(
            "the answer, with nothing persisted about how long it took",
            timestamp=stamp, turn_id="t1"))
    doc = {"session_id": sid, "title": sid, "created": stamp, "updated": stamp,
           "messageCount": len(entries), "platform": platform,
           "source": source, "messages": entries}
    root.joinpath(f"{sid}.json").write_text(json.dumps(doc))
    usage_store.record_usage(session_id=sid, model="primary",
                             input_tokens=400, output_tokens=12,
                             duration_ms=turn_ms, num_turns=num_turns,
                             tool_ms_total=tool_ms, tool_calls=tool_calls,
                             tool_batch_ms_total=tool_batch_ms)


def _corpus(root, *, cls: str, n: int, **kw):
    """`n` copies of one session shape, so a class has an n worth publishing."""
    defaults = dict(iterations=[], turn_ms=10_000, num_turns=2, tool_ms=0,
                    tool_calls=0)
    defaults.update(kw)
    for i in range(n):
        _write_session(root, sid=f"20261116_{cls}_{i:04d}", day="2026-11-16",
                       source=cls, **defaults)


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    """Five classes, each pinning a different property of the reader.

    autotriage      — the scoping rule: 2 of 3 counted iterations persisted,
                      engine 3,000 ms of a 10,000 ms turn → 0.300 every session.
    youtube-digest  — engine-bound: 7,000 ms of 10,000 → 0.700, n=35. The class a
                      decode arm pays for.
    autocode        — Kundel's compile-bound case: 1,500 ms engine, 7,000 ms tool
                      dispatch in a 10,000 ms turn → 0.150 engine / 0.700 tool.
    owed-check      — thin coverage: 4 of 5 transcripts carry no stats at all.
    bench           — the clock guard: one session's engine ms (8,000) exceeds its
                      turn (1,000), beside two honest ones (500/1,000).
    """
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(usage_store, "DB_PATH", tmp_path / "usage.db")
    _corpus(sessions, cls="autotriage", n=40, iterations=[(1, 1000), (2, 2000)],
            turn_ms=10_000, num_turns=3, tool_ms=3_500, tool_calls=2)
    _corpus(sessions, cls="youtube-digest", n=35,
            iterations=[(1, 3000), (2, 4000)], turn_ms=10_000, num_turns=2,
            tool_ms=1_000, tool_calls=2)
    _corpus(sessions, cls="autocode", n=31, iterations=[(1, 1500)],
            turn_ms=10_000, num_turns=2, tool_ms=7_000, tool_calls=9)
    _corpus(sessions, cls="owed-check", n=4, turn_ms=9_000, num_turns=4,
            tool_ms=500, tool_calls=1, duplicate_stats=False,
            measured_turn_row=False)
    _write_session(sessions, sid="20261116_owed-check_0004", day="2026-11-16",
                   source="owed-check", iterations=[(1, 1000)],
                   turn_ms=10_000, num_turns=2, tool_ms=500, tool_calls=1)
    _corpus(sessions, cls="bench", n=2, iterations=[(1, 500)], turn_ms=1_000,
            num_turns=1, tool_ms=100, tool_calls=1)
    _write_session(sessions, sid="20261116_bench_0002", day="2026-11-16",
                   source="bench", iterations=[(1, 8000)], turn_ms=1_000,
                   num_turns=1, tool_ms=100, tool_calls=1)
    return {"sessions": sessions, "db": tmp_path / "usage.db"}


def _collect(corpus, **kw):
    return engine_share.collect(sessions_dir=corpus["sessions"],
                                db_path=corpus["db"], today=TODAY, **kw)


def _class(report, name):
    return next(c for c in report["classes"] if c["class"] == name)


def _row(text, name):
    return next(line for line in text.splitlines() if line.startswith(name))


def test_the_share_is_the_per_iteration_sum_not_every_stats_row(corpus):
    """Clause 1: p50, p90 and n per class, over the scoped and de-duped numerator.

    autotriage persists iterations 1 and 2 at 1,000 and 2,000 ms of a 10,000 ms
    turn, and each block is written twice (flushed text row and tool-call row), so
    a reader that skips the de-dupe says 4,000/10,000 = 0.400 and one that also
    takes the turn-total row says 14,000/10,000 = 1.400. Scoped and de-duped the
    answer is 0.300.
    """
    report = _collect(corpus)
    cls = _class(report, "autotriage")
    assert cls["sessions"] == 40 and cls["coverage"] == 1.0
    assert (cls["p50"], cls["p90"]) == (pytest.approx(0.3), pytest.approx(0.3))
    assert (cls["engine_ms"], cls["turn_ms"]) == (120_000, 400_000)
    # 2 persisted iterations per session against 3 counted by the harness: an
    # iteration that answers in prose alone never reaches a stats row.
    assert (cls["iterations"], cls["iterations_expected"]) == (80, 120)
    row = _row(engine_share.format_report(report), "autotriage")
    assert "40/40" in row and "0.300" in row and "120,000/400,000" in row
    assert "0.350" in row and "80" in row


def test_the_floor_refuses_a_share_the_transcripts_cannot_support(corpus):
    """Clause 2: a class whose rows carry no stats prints coverage and a refusal.

    Four of the five `owed-check` transcripts are the reconstructed shape — rows
    with stats ABSENT (#1052's choice), not zero — so 1 session of 5 carries a
    measurement. Publishing that as 1,000 ms over the class's 46,000 ms of turn
    would read as an engine that answers in 2 % of its turn; the report prints
    `1/5` and `coverage too thin to interpret` instead.
    """
    report = _collect(corpus)
    cls = _class(report, "owed-check")
    assert (cls["measured"], cls["sessions"]) == (1, 5)
    assert cls["refusal"] == "coverage too thin to interpret"
    assert cls["p50"] is None and cls["p90"] is None and cls["pooled"] is None
    row = _row(engine_share.format_report(report), "owed-check")
    assert "coverage too thin to interpret" in row and "1/5" in row
    # The proof the clause asks for: the refused row's share columns are dashes,
    # never a 0.000 that a reader would take for a measured instant engine. The
    # tool column still prints, over the one session that has a turn row at all
    # (500 ms of its 10,000 ms), because tool time is booked independently of
    # whether the engine stamped a span.
    assert "0.000" not in row and "0.050" in row
    assert row.count("—") == 3


def test_the_floor_is_a_number_and_not_a_mood(corpus):
    """The same class publishes when the floor is lowered under its coverage."""
    cls = _class(_collect(corpus, coverage_floor=0.2), "owed-check")
    assert cls["refusal"] is None
    assert cls["p50"] == pytest.approx(0.1)          # 1,000 ms of 10,000 ms


def test_an_engine_span_longer_than_its_turn_gets_no_ratio(corpus):
    """Clause 3: `engine_ms > turn_ms` is a clock disagreement, not a share.

    `bench_0002` persisted 8,000 ms of engine inside a 1,000 ms turn. It is named
    in the report and dropped from the numerator, the denominator and the
    percentiles alike, so the class publishes 0.500 — the honest sessions' share —
    instead of a ratio above 1.
    """
    cls = _class(_collect(corpus), "bench")
    assert cls["mismatched"] == ["20261116_bench_0002"]
    assert (cls["engine_ms"], cls["turn_ms"]) == (1_000, 2_000)
    assert cls["p50"] == pytest.approx(0.5)
    text = engine_share.format_report(_collect(corpus))
    assert "clock mismatch" in text and "20261116_bench_0002" in text
    assert "engine 8,000 ms > turn 1,000 ms" in text


def test_no_share_above_one_survives_anywhere(corpus):
    """Clause 3 as a property: no published ratio of any kind exceeds 1.0.

    Checked over every column of every class and over the two pooled lines,
    because the guard cannot be satisfied by dropping a session from the share
    while its broken clock still sits in a class total — the shape the first live
    run showed, where an excluded session left engine and tool shares summing to
    1.107 on one class.
    """
    report = _collect(corpus)
    ratios = []
    for cls in report["classes"]:
        ratios += [r for r in (cls["p50"], cls["p90"], cls["pooled"],
                               cls["tool_share"], cls["coverage"])
                   if r is not None]
    text = engine_share.format_report(report)
    # The two pooled lines print `= k/N = d.ddd`, so the pattern has to cross the
    # fraction to reach the ratio. Matched with `findall` and asserted by count:
    # a pattern that silently stops matching those lines would leave this test
    # checking only the per-class columns and still reporting green.
    pooled = re.findall(
        r"(?:pooled engine_ms|tool_ms_total)/turn_ms=[\d,]+/[\d,]+ = (\d\.\d{3})",
        text)
    assert len(pooled) == 2, (
        f"the check expects both pooled lines to print a ratio, got {pooled}")
    ratios += [float(v) for v in pooled]
    assert len(ratios) > 10, "the fixture publishes ratios to be checked"
    assert max(ratios) <= 1.0, ratios


def test_a_class_where_every_session_disagrees_says_why(corpus):
    """Two refusal reasons, not one blurred message."""
    _write_session(corpus["sessions"], sid="20261116_broken_0000",
                   day="2026-11-16", source="broken-clock",
                   iterations=[(1, 5000)], turn_ms=1_000, num_turns=1,
                   tool_ms=100, tool_calls=1)
    cls = _class(_collect(corpus), "broken-clock")
    assert cls["coverage"] == 1.0 and cls["shares"] == []
    assert "every measured one disagreed on the clocks" in cls["refusal"]
    assert "coverage too thin" not in cls["refusal"]


def test_tool_share_and_call_count_ride_beside_every_share(corpus):
    """Clause 5a: the remainder is printed with the share it does not explain."""
    text = engine_share.format_report(_collect(corpus))
    columns = _row_header(text)
    for heading in ("class", "n", "coverage", "p50", "p90", "engine_ms/turn_ms",
                    "tool_ms/turn", "tool_calls"):
        assert heading in columns, f"{heading} missing from the table header"
    autocode = _class(_collect(corpus), "autocode")
    assert (autocode["p50"], autocode["tool_share"], autocode["tool_calls"]) == (
        pytest.approx(0.15), pytest.approx(0.7), 279)
    # The caveat matters as much as the number: `tool_ms_total` is a sum of
    # per-call spans, so it is a floor on the remainder ONLY if no two calls
    # overlapped. The live autocode class measured 0.367 + 0.706 = 1.073 on
    # 2026-11-17, which is that overlap, not a broken clock.
    assert "a SUM of per-call spans" in text
    # Each publishable class also gets the two columns added up, so a reader can
    # see whether they can still describe one turn. Pinned off the report dict
    # rather than typed figures.
    assert (f"engine + tool over turn_ms: {autocode['pooled']:.3f} + "
            f"{autocode['tool_share']:.3f} = "
            f"{autocode['pooled'] + autocode['tool_share']:.3f}") in text


def _row_header(text):
    return next(line for line in text.splitlines() if "tool_calls" in line
                and "coverage" in line)


def test_the_report_ends_naming_arms_with_a_verdict(corpus):
    """Clause 5b: a ruling per throughput arm, naming the class it read."""
    text = engine_share.format_report(_collect(corpus))
    decision = text[text.index("\ndecision:\n"):]
    ruling_lines = [ln for ln in decision.splitlines() if ln.strip().startswith("#")]
    assert len(ruling_lines) == 4
    for item in ("#2144", "#3771", "#4128", "#2019"):
        assert any(item in ln for ln in ruling_lines), f"{item} has no ruling"
    for line in ruling_lines:
        assert "SUPPORTS" in line or "CAPS" in line, line
    assert "youtube-digest" in decision and "0.700" in decision
    # The counterweight the ruling has to state too: the class whose turn is
    # already 70 % tool dispatch is where the same win does not reach.
    assert "autocode" in decision


def test_a_decode_arm_is_capped_when_no_class_is_engine_bound():
    """The other reading of the same instrument: nothing at 0.5 means nothing to buy."""
    rulings = engine_share.decide(
        [{"class": "autocode", "sessions": 31, "p50": 0.15, "p90": 0.40,
          "tool_share": 0.70},
         {"class": "autotriage", "sessions": 40, "p50": 0.30, "p90": 0.30,
          "tool_share": 0.35}], min_class_n=30)
    by_item = {r["item"]: r for r in rulings}
    assert by_item["#2144"]["verdict"] == "caps"
    assert by_item["#4128"]["verdict"] == "caps"
    assert "0.500" in by_item["#2144"]["why"]
    assert by_item["#3771"]["verdict"] == "caps"


def test_a_prefill_ruling_never_claims_a_split_these_columns_cannot_make():
    """Prefill is inside the engine share but not separable from it: a turn keeps
    one `ttft_ms_first` (the first chunk of its first iteration), so no summing
    recovers a per-iteration prefill. The ruling says so in every class shape."""
    for publishable in ([{"class": "youtube-digest", "sessions": 35, "p50": 0.7,
                          "p90": 0.8, "tool_share": 0.1}], []):
        by_item = {r["item"]: r
                   for r in engine_share.decide(publishable, min_class_n=30)}
        assert by_item["#3771"]["verdict"] == "caps"
        assert "ttft" in by_item["#3771"]["why"]
        assert "#520" in by_item["#3771"]["why"]


def test_a_class_below_the_publication_bar_does_not_rule(corpus):
    """`n >= 30` is the item's own bar, so a class at n=18 decides nothing even at
    a share that would otherwise clear 0.5."""
    _corpus(corpus["sessions"], cls="deep-research", n=18,
            iterations=[(1, 9000)], turn_ms=10_000, num_turns=2,
            tool_ms=200, tool_calls=1)
    report = _collect(corpus)
    assert _class(report, "deep-research")["p50"] == pytest.approx(0.9)
    decision = engine_share.format_report(report)
    decision = decision[decision.index("\ndecision:\n"):]
    assert "deep-research" not in decision
    assert "youtube-digest" in decision          # the class that does clear the bar


def test_no_ruling_means_the_instrument_is_disabled(corpus):
    """#543 close-out discipline, the clause #2275 used."""
    report = _collect(corpus)
    report["decision"] = []
    assert "instrument is disabled" in engine_share.format_report(report)


def test_the_automod_line_prices_a_decode_win_against_the_round(corpus):
    """The worked example the item asks the report to reach, as printed numbers."""
    line = _row(engine_share.format_report(_collect(corpus)), "automod rounds")
    # autocode: 31 sessions x 1,500 ms engine of 10,000 ms turn = 0.150.
    assert "engine_ms/turn_ms=46,500/310,000 = 0.150" in line
    assert "2x decode win caps at 0.075" in line


def test_the_gate_ladder_seconds_are_never_a_denominator(corpus, monkeypatch):
    """#2378's reuse ruling in the direction that can fail: a ladder figure of
    any size moves no published number, because the ladder runs detached from
    every turn and its seconds are in a round's wall clock, not in a turn's.

    Proved by difference. A stubbed ledger reporting 9,000,000 s is allowed to
    change exactly one printed line — its own — while every class column, both
    pooled lines and the automod sentence come back identical. Asserting the
    stub reached the page first is what makes the rest falsifiable: without it,
    a report that never printed the ladder at all would pass a diff test for the
    wrong reason.
    """
    import scripts.automod.backlog as B

    def collect_with(ladder):
        monkeypatch.setattr(B, "gate_duration_stats", lambda path: ladder)
        return engine_share.collect(sessions_dir=corpus["sessions"],
                                    db_path=corpus["db"], today=TODAY)

    quiet = collect_with({"n": 0})
    loud = collect_with({"mean_s": 9_000_000.0, "median_s": 9_000_000.0,
                         "p90_s": 9_000_000.0, "n": 500})
    quiet_text = engine_share.format_report(quiet)
    loud_text = engine_share.format_report(loud)
    assert "median 9000000.0 s / p90 9000000.0 s over 500 rounds" in loud_text
    assert "no ledger history (n=0)" in quiet_text
    assert len(quiet_text.splitlines()) == len(loud_text.splitlines())
    changed = [(a, b) for a, b in zip(quiet_text.splitlines(),
                                      loud_text.splitlines()) if a != b]
    assert len(changed) == 1 and "SEPARATE denominator" in changed[0][1], changed
    keys = ("sessions", "measured", "engine_ms", "turn_ms", "tool_ms",
            "tool_calls", "coverage", "p50", "p90", "pooled")
    assert [[c[k] for k in keys] for c in loud["classes"]] == \
        [[c[k] for k in keys] for c in quiet["classes"]]
    # #2378 also ruled the two wait columns out of any sum: the ladder's own
    # waiting must not be priced as work a faster engine could remove.
    assert "rung_wait" not in loud_text and "waited_s" not in loud_text


def test_the_reused_ladder_helper_is_called_not_re_derived(corpus, monkeypatch):
    """A stubbed ledger proves the report reads the scorecard's own function."""
    calls = []

    def fake_stats(path):
        calls.append(str(path))
        return {"mean_s": 900.0, "median_s": 850.0, "p90_s": 1400.0, "n": 7}

    import scripts.automod.backlog as B
    monkeypatch.setattr(B, "gate_duration_stats", fake_stats)
    text = engine_share.format_report(_collect(corpus))
    assert calls and "median 850.0 s / p90 1400.0 s over 7 rounds" in text


def test_job_class_is_the_writer_that_made_the_session():
    """The class comes off the session's own metadata, never from a guess.

    `autonomy-task:24` and `autonomy-task:84` are one class (the mint rule puts
    the task number in `source`, and per-task classes all sit under the
    publication bar), and a session with no source is named by its platform,
    which is what separates the interactive paths from the worker ones.
    """
    assert engine_share.job_class({"source": "autotriage"}) == "autotriage"
    assert engine_share.job_class({"source": "autonomy-task:84"}) == "autonomy-task"
    assert engine_share.job_class({"source": "", "platform": "mission-control"}) \
        == "mission-control"
    assert engine_share.job_class({}) == "unknown"


def test_the_window_is_a_file_name_and_never_a_clock_subtraction(tmp_path,
                                                                 monkeypatch):
    """#1001: `usage.ts` is naive UTC and the session stamps are naive local.

    A file dated 20 days ago stays out of a 7-day window even though its own
    `updated` stamp says minutes ago, and a file dated today is in even though its
    rows are old. Nothing here compares the two stores' clocks, so neither frame
    can silently move the population — which is the trap #2275's finding recorded.
    """
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(usage_store, "DB_PATH", tmp_path / "usage.db")
    _write_session(sessions, sid="20261025_old_0000", day="2026-10-25",
                   source="old", iterations=[(1, 1000)], turn_ms=2_000,
                   num_turns=1, tool_ms=0, tool_calls=0)
    _write_session(sessions, sid="20261117_new_0000", day="2026-11-17",
                   source="fresh", iterations=[(1, 1000)], turn_ms=2_000,
                   num_turns=1, tool_ms=0, tool_calls=0)
    report = engine_share.collect(sessions_dir=sessions,
                                  db_path=tmp_path / "usage.db", today=TODAY)
    assert report["files_in_window"] == 1
    assert [c["class"] for c in report["classes"]] == ["fresh"]


def test_a_session_with_no_usage_row_is_not_a_denominator(tmp_path, monkeypatch):
    """A transcript with no turn clock is not a turn whose engine was instant."""
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(usage_store, "DB_PATH", tmp_path / "usage.db")
    _write_session(sessions, sid="20261116_orphan_0000", day="2026-11-16",
                   source="orphan", iterations=[(1, 1000)], turn_ms=5_000,
                   num_turns=1, tool_ms=0, tool_calls=0)
    conn = usage_store._conn()
    conn.execute("DELETE FROM usage")
    conn.commit()
    report = engine_share.collect(sessions_dir=sessions,
                                  db_path=tmp_path / "usage.db", today=TODAY)
    assert report["sessions_joined"] == 0 and report["classes"] == []
    assert "joined_to_usage=0" in engine_share.format_report(report)


def test_sweep_writes_one_dated_row_set_and_prunes_its_own(corpus, tmp_path):
    """The store is bounded by the module that writes it — #2275's precedent,
    because the retention sweep's table is a vault file a code round cannot
    stage."""
    out = tmp_path / "engine-share"
    out.mkdir()
    (out / "2026-01-01.json").write_text("{}")
    report = engine_share.sweep(sessions_dir=corpus["sessions"],
                                db_path=corpus["db"], out_dir=out, today=TODAY)
    assert (out / "2026-11-17.json").is_file()
    assert not (out / "2026-01-01.json").exists()
    assert report["pruned"]["files"] == 1
    stored = json.loads((out / "2026-11-17.json").read_text())
    assert stored["schema"] == engine_share.SCHEMA
    assert "text" not in stored
    engine_share.sweep(sessions_dir=corpus["sessions"], db_path=corpus["db"],
                       out_dir=tmp_path / "second", today=TODAY, write=False)
    assert not (tmp_path / "second").exists()


def test_the_cli_reads_the_two_stores_it_did_not_write(corpus, capsys):
    """The process boundary: run as a separate process by whatever schedules it,
    over rows two other modules left behind.

    `--today` names the day the window ends at, because this corpus is a dated
    one: every file `transcript_paths` walks is selected on the date in its *name*
    (#1001's rule, pinned by `test_the_window_is_a_file_name_and_never_a_clock_subtraction`),
    and every reader above pins its anchor with `today=TODAY`. The CLI was the one
    surface that could not, so its anchor was `datetime.now()`: the transcripts
    here are dated 2026-11-16, `days=7` is inclusive so the window from a
    2026-11-24 clock starts 2026-11-17, and from that day on the walk admitted none
    of them. The run did not look broken — rc 0, a full table, a `decision:` block,
    only the class rows gone — which is why the fix is a day the caller names
    rather than a corpus re-cut to today's date. The expected output below is
    unchanged from the day this node was written; only the argv gained the day.
    """
    rc = engine_share.main(["--sessions-dir", str(corpus["sessions"]),
                            "--db", str(corpus["db"]), "--today", "2026-11-17",
                            "--dry-run"])
    assert rc == 0
    printed = capsys.readouterr().out
    assert "decision:" in printed and "autotriage" in printed
    assert "report-only" in printed


def test_the_cli_day_moves_the_window_and_names_the_row_set(corpus, capsys,
                                                            tmp_path):
    """`--today` is read, not accepted: the same store answers twice, differently.

    Both arms read one corpus, one `usage.db`, one `days=7`. Pinned to the day the
    files carry it prints the classes; pinned seven days later the same files are
    outside the window and no class is published. A flag parsed and dropped before
    `collect` would leave both arms printing `autotriage`, and a CLI with no such
    flag would die on `unrecognized arguments` with exit 2. #4950 makes the empty
    arm a refusal rather than rc 0: its output names both stores it read, but its
    decision block says no ruling is possible instead of pricing arms off no data.

    The third arm crosses the writing half of the same boundary in the compact
    spelling `YYYYMMDD` — the one a transcript file name carries — and the row set
    still lands under the ISO name `2026-11-17.json`: two spellings in, one out,
    because the store's names sort as dates only in ISO (#4136's ruling in
    `app/tool_quality.py`).
    """
    stores = ["--sessions-dir", str(corpus["sessions"]),
              "--db", str(corpus["db"])]
    assert engine_share.main(stores + ["--today", "2026-11-17",
                                       "--dry-run"]) == 0
    in_window = capsys.readouterr().out
    assert "autotriage" in in_window
    expected = engine_share.format_report(engine_share.collect(
        sessions_dir=corpus["sessions"], db_path=corpus["db"], today="2026-11-17"))
    assert in_window == expected + "\n"

    assert engine_share.main(stores + ["--today", "2026-11-24",
                                       "--dry-run"]) != 0
    moved = capsys.readouterr().out
    assert "autotriage" not in moved
    assert "joined_to_usage=0" in moved
    assert "session files dated 2026-11-17 or newer" in moved
    assert str(corpus["sessions"]) in moved
    assert str(corpus["db"]) in moved

    out = tmp_path / "engine-share"
    assert engine_share.main(stores + ["--out-dir", str(out),
                                       "--today", "20261117"]) == 0
    capsys.readouterr()
    assert [p.name for p in out.iterdir()] == ["2026-11-17.json"]


def test_empty_window_refuses_without_ruling_or_publishing(corpus, capsys, tmp_path):
    """#4950: an empty corpus is not evidence for a share ruling.

    The same dated fixtures can be moved outside the seven-day window without any
    input changing. The CLI must name its two stores so that a scratch or moved
    data root is distinguishable from a genuinely empty corpus, and it must not
    publish the four arms' old CAPS/SUPPORTS conclusions. A non-dry run must also
    leave the row-set directory untouched.
    """
    stores = ["--sessions-dir", str(corpus["sessions"]),
              "--db", str(corpus["db"])]
    rc = engine_share.main(stores + ["--today", "2026-11-24", "--dry-run"])
    printed = capsys.readouterr().out

    assert rc != 0
    assert str(paths.DATA_ROOT) in printed
    assert str(corpus["sessions"]) in printed
    assert str(corpus["db"]) in printed
    decision = printed[printed.index("\ndecision:\n"):]
    assert "no ruling is possible on an empty corpus" in decision
    assert "#2144" not in decision and "#4128" not in decision
    assert "CAPS" not in decision and "SUPPORTS" not in decision

    out = tmp_path / "empty-engine-share"
    report = engine_share.sweep(sessions_dir=corpus["sessions"], db_path=corpus["db"],
                                out_dir=out, today="2026-11-24", write=True)
    capsys.readouterr()
    assert engine_share.empty_corpus(report)
    assert not out.exists()

    rc = engine_share.main(stores + ["--out-dir", str(out), "--today", "2026-11-24"])
    capsys.readouterr()
    assert rc != 0
    assert not out.exists()


def test_empty_join_refuses_even_when_session_files_exist(tmp_path, monkeypatch, capsys):
    """A transcript without a usage row leaves sessions_joined empty, not files_in_window."""
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    db = tmp_path / "usage.db"
    monkeypatch.setattr(usage_store, "DB_PATH", db)
    _write_session(sessions, sid="20261116_orphan_4950", day="2026-11-16",
                   source="orphan", iterations=[(1, 1000)], turn_ms=5_000,
                   num_turns=1, tool_ms=0, tool_calls=0)
    conn = usage_store._conn()
    conn.execute("DELETE FROM usage")
    conn.commit()

    rc = engine_share.main(["--sessions-dir", str(sessions), "--db", str(db),
                            "--today", TODAY.isoformat(), "--dry-run"])
    printed = capsys.readouterr().out
    assert rc != 0
    assert "files_in_window=1" in printed
    assert "joined_to_usage=0" in printed
    assert str(sessions) in printed and str(db) in printed
    decision = printed[printed.index("\ndecision:\n"):]
    assert "no ruling is possible on an empty corpus" in decision
    assert "CAPS" not in decision and "SUPPORTS" not in decision


def test_empty_scratch_data_root_refuses_in_a_fresh_process(tmp_path):
    """The real `python -m app.engine_share` boundary resolves LLOYD_DATA at import.

    In-process monkeypatching cannot prove this: DATA_ROOT and the two store paths
    are import-time constants in app.paths. This child process starts with a new
    scratch root, so its printed paths are the paths of the stores it actually read.
    """
    root = tmp_path / "scratch-data"
    env = dict(os.environ, LLOYD_DATA=str(root))
    completed = subprocess.run(
        [sys.executable, "-m", "app.engine_share", "--dry-run", "--today", "2026-11-24"],
        cwd=Path(engine_share.__file__).resolve().parent.parent, env=env,
        text=True, capture_output=True, check=False)

    assert completed.returncode != 0, completed.stderr
    assert f"DATA_ROOT={root}" in completed.stdout
    assert f"SESSIONS_DIR={root / 'sessions'}" in completed.stdout
    assert f"USAGE_DB={root / 'usage.db'}" in completed.stdout
    decision = completed.stdout[completed.stdout.index("\ndecision:\n"):]
    assert "no ruling is possible on an empty corpus" in decision
    assert not re.search(r"^  #\d+ .* (?:CAPS|SUPPORTS):", decision, re.MULTILINE)


def test_the_dead_column_is_reported_as_dead_until_it_is_filled(corpus):
    """`duration_api_ms` is null on every row these fixtures wrote, and the report
    prints that rather than hiding it — the figure the post-landing check watches
    grow without anybody running the query by hand."""
    report = _collect(corpus)
    assert report["usage_rows"] == {"rows": 114, "rows_with_api_ms": 0}
    assert "duration_api_ms filled on 0/114 rows" in engine_share.format_report(
        report)


def test_the_scoping_rule_rejects_the_turn_shape_by_both_keys():
    """`is_iteration_stats` needs both keys, so a later writer adding one to the
    other shape cannot quietly move the numerator."""
    assert engine_share.is_iteration_stats(_iter_stats(1, 10))
    assert not engine_share.is_iteration_stats(_turn_stats(10, 2))
    assert not engine_share.is_iteration_stats({"iteration": 1, "num_turns": 2,
                                                "duration_ms": 10})
    assert not engine_share.is_iteration_stats({"duration_ms": 10})
    assert not engine_share.is_iteration_stats(None)


def test_percentile_is_the_same_nearest_rank_the_gate_ladder_uses():
    """Matching `gate_duration_stats`, so the two tables' p90s are comparable —
    not a mean, and not a linear interpolation."""
    assert engine_share.percentile([], 0.5) is None
    assert engine_share.percentile([1, 2, 3, 4], 0.5) == 3
    assert engine_share.percentile(list(range(1, 11)), 0.9) == 9
    assert engine_share.percentile([0.5], 0.9) == 0.5


# ── #4386: the tool_batch figure beside engine and tool_ms_total ─────────────────

_BATCH_LINE = "    engine + tool_batch over turn_ms:"


def test_the_batch_figure_prints_for_every_publishable_class(corpus):
    """A class whose rows carry `tool_batch_ms_total` gets `engine + tool_batch /
    turn_ms` beside its `engine + tool` line; the overlap that pushes the
    per-call sum over 1.0 cannot push this one there."""
    # autocode's shape with overlapping calls: engine 1,500, per-call sum 9,500 —
    # over the turn — and one 6,000 ms batch window for them.
    _corpus(corpus["sessions"], cls="overlapper", n=31, iterations=[(1, 1500)],
            turn_ms=10_000, num_turns=2, tool_ms=9_500, tool_calls=4,
            tool_batch_ms=6_000)
    report = _collect(corpus)
    text = engine_share.format_report(report)
    cls = _class(report, "overlapper")
    assert cls["batch_sessions"] == 31 and cls["batch_ms"] == 31 * 6_000
    assert cls["batch_share"] == pytest.approx(0.6)
    assert "engine + tool over turn_ms: 0.150 + 0.950 = 1.100" in text
    assert (f"{_BATCH_LINE} 0.150 + 0.600 = 0.750  (tool_batch_ms_total 186,000 ms "
            "over the 31/31 measured sessions whose row carries it)") in text
    publishable = [c["class"] for c in report["classes"] if c["publishable"]]
    lines = text.splitlines()
    for name in publishable:
        at = next(i for i, ln in enumerate(lines) if ln.startswith(name + " "))
        block = lines[at + 1:at + 6]
        assert any(ln.startswith(_BATCH_LINE) for ln in block), (name, block)
    assert max(c["batch_share"] + c["batch_pooled"] for c in report["classes"]
               if c.get("batch_share") is not None) <= 1.0


def test_a_tool_ms_only_class_renders_every_existing_line_unchanged(corpus):
    """No row in the fixture's five classes carries the column: every line the
    report printed before #4386 is printed exactly as before — the same text as
    a report whose class dicts never had the batch keys — and the one added line
    says the figure is unmeasured instead of printing a zero."""
    report = _collect(corpus)
    text = engine_share.format_report(report)
    stripped = {**report, "classes": [
        {k: v for k, v in c.items() if not k.startswith("batch_")}
        for c in report["classes"]]}
    before = engine_share.format_report(stripped)
    assert ([ln for ln in text.splitlines() if not ln.startswith(_BATCH_LINE)]
            == [ln for ln in before.splitlines() if not ln.startswith(_BATCH_LINE)])
    added = [ln for ln in text.splitlines() if ln.startswith(_BATCH_LINE)]
    assert added and all("NULL on every row" in ln for ln in added), added
    for name in ("#2144", "#3771", "#4128", "#2019"):
        assert name in text


# ─────────────────────────────────────────────────────────────────────────────
# #4891 — the denominator of a session that has more than one usage row.
#
# A row of usage.db is one TURN (usage_store.record_usage inserts one per turn), and
# read_usage_totals folds with GROUP BY session_id. Until this section that fold read
# duration_ms, tool_ms_total, tool_calls and tool_batch_ms_total BARE out of the
# GROUP BY, which yields an ARBITRARY row of the group: right for a single-row
# session, and one of its turns presented as the whole session for a multi-row one.
# The same query already aggregated COUNT(*) AS turns and SUM(num_turns) AS
# iterations, and this module's docstring already said the truth — "the join is by
# session_id and the denominator is the sum of that session's rows" — so the fold was
# not doing what the page above it states.
#
# Measured 2026-12-05 over ~/lloyd-data/usage.db: 1,010 of 28,899 sessions carry more
# than one row, and in every one of those 1,010 the bare read differs from the sum, so
# the understatement landed on precisely the long multi-turn sessions that carry the
# most engine ms. In the window this report prints, autocode's turn_ms read
# 517,957,231 ms against a true 723,409,999 (engine share 0.268 printed against a true
# 0.192), and 12 sessions were thrown out as clock mismatches by a comparison against
# ONE turn; the summed denominator throws out 0 of them.
#
# Every fixture above this line writes exactly ONE usage row per session, which is why
# all 26 of those tests were blind to it. Each node below puts several turns on one
# session — record_usage several times under one session_id, which the schema allows
# because session_id carries no UNIQUE constraint (app/usage_store.py:67-70) — and
# every expected number is chosen so that NO single row of it equals that number.
#
# The autocode class the corpus fixture builds is n=31 at engine 46,500 ms of
# 310,000 ms of turn and 217,000 ms of tool, so a class total that must move is one
# number and mine moves it by an amount no single row could produce by accident.
# ─────────────────────────────────────────────────────────────────────────────

def _multi_turn_session(root, *, sid, turns, engine_ms, tool_calls=3):
    """One autocode session whose usage rows are SEVERAL TURNS of one conversation.

    `turns` is a list of `(duration_ms, tool_ms, tool_batch_ms)` triples, one per turn,
    each becoming its own `usage` row under `sid` — exactly what the writers do when a
    conversation runs three turns. `_write_session` writes the transcript and the first
    row, so engine time is declared once, on one iteration block, as a SESSION total:
    that is why the reader de-duplicates it with max(), and why a session of three rows
    contributes `engine_ms` once to the numerator while its denominator is the sum of
    all three rows.

    Every caller passes durations and tool spans that differ from one another, so no
    single row of the group can equal the expected class total.
    """
    first, rest = turns[0], turns[1:]
    _write_session(root, sid=sid, day="2026-11-16", source="autocode",
                   iterations=[(1, engine_ms)], turn_ms=first[0], num_turns=2,
                   tool_ms=first[1], tool_calls=tool_calls,
                   tool_batch_ms=first[2])
    for duration_ms, tool_ms, batch_ms in rest:
        usage_store.record_usage(
            session_id=sid, model="primary", input_tokens=400, output_tokens=12,
            duration_ms=duration_ms, num_turns=2, tool_ms_total=tool_ms,
            tool_calls=tool_calls, tool_batch_ms_total=batch_ms)


def _autocode_figures(report) -> list:
    """autocode's published figures only: the table row with its session-count and
    coverage cells cut off, plus its engine+tool and engine+tool_batch lines.

    Byte-identity of THESE is what "a clock mismatch folds nothing" means. The two
    cells that are dropped are the honest bookkeeping of a session being present in
    the corpus at all (`sessions` and the k/N coverage fraction, which count every
    session file whether or not it joined); the pooled share, both denominator sums,
    both share lines and the tool-call count must be identical with and without it.
    """
    lines = engine_share.format_report(report).splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("autocode "))
    row = lines[start]
    # The three dropped cells are `{class:<22} {sessions:>5} {coverage:>12} ` = 42
    # characters, and what must remain begins on the p50 figure. Asserted rather than
    # trusted: a widened column would quietly put the coverage fraction back into the
    # compared text, and the comparison would then be pinning something else.
    assert len(row[:42].strip().split()) == 3 and row[42:].strip()[:1].isdigit(), repr(row)
    out = [row[42:]]
    for ln in lines[start + 1:]:
        if ln.startswith("    engine + tool"):
            out.append(ln)
        elif not ln.startswith("    "):
            break
    return out


def _autocode_class(corpus, sid, **kw):
    """Add one multi-turn autocode session to the corpus and return that class."""
    _multi_turn_session(corpus["sessions"], sid=sid, **kw)
    return _class(_collect(corpus), "autocode")

def test_a_multi_turn_session_denominator_is_the_sum_of_its_rows(corpus):
    """Clause 1: two turns of 400,000 and 600,000 ms make the class denominator
    1,310,000 ms, and its tool ms 221,000 — neither of which is any single row.

    The base autocode class is 31 single-row sessions at 310,000 ms of turn and
    217,000 ms of tool, so the added session's 1,000,000 / 4,000 has to arrive whole.
    Its two rows carry different values in every column on purpose: a bare read yields
    whichever row SQLite's group scanner stopped on, so a fixture whose rows agreed
    would pass on the broken fold, and these give two different wrong answers, neither
    of them the expected one.

    Engine ms is 300,000 — below BOTH rows — so the session is joined under either
    reading and the only thing this node can fail on is the denominator.
    """
    cls = _autocode_class(corpus, sid="20261116_autocode_9000", engine_ms=300_000,
                          turns=[(400_000, 1_000, None), (600_000, 3_000, None)])
    assert cls["turn_ms"] == 1_310_000, (
        "the class denominator is one turn of a two-turn session, so every share of "
        "this class is divided by part of its own time")
    assert cls["tool_ms"] == 221_000, "tool ms is one row's span, not the session's"
    assert cls["engine_ms"] == 346_500, (
        "engine ms stays de-duplicated across a session's rows: it is one session "
        "total, and summing it per row would count it twice")
    assert cls["tool_share"] == pytest.approx(0.169, abs=0.0005)

    row = _row(engine_share.format_report(_collect(corpus)), "autocode")
    assert "346,500/1,310,000" in row, (
        f"the sums have to reach the printed row, not just the dict: {row}")


def test_the_batch_term_sums_every_row_of_the_session(corpus):
    """Clause 2: three turns carrying batch spans 1,000 / 2,000 / 3,000 make the class
    batch figure 6,000 ms in the printed `engine + tool_batch` line.

    Same shape one column over, and the more dangerous half of the bug: the fold lists
    all four summed columns together, so a fix that sums `duration_ms` and leaves
    `tool_batch_ms_total` bare prints a line dividing ONE row's batch span by a summed
    denominator — a figure belonging to neither the turn nor the session, and the worst
    kind to publish because it looks folded. Neither single row (1,000, 2,000, 3,000)
    equals the expected 6,000.
    """
    cls = _autocode_class(corpus, sid="20261116_autocode_9001", engine_ms=300_000,
                          turns=[(400_000, 0, 1_000), (500_000, 0, 2_000),
                                 (600_000, 0, 3_000)])
    assert cls["batch_ms"] == 6_000, "the batch term is one row of a three-row session"
    assert cls["batch_sessions"] == 1 and cls["measured"] == 32

    # Every publishable class prints its own batch line, and the ones with no batch
    # row anywhere print the "NULL on every row" fallback — so this takes the line
    # that carries a figure, of which there must be exactly one.
    lines = engine_share.format_report(_collect(corpus)).splitlines()
    numbered = [ln for ln in lines
                if ln.startswith("    engine + tool_batch over turn_ms: ")
                and "NULL on every row" not in ln]
    assert len(numbered) == 1, numbered
    assert "6,000 ms over the 1/32" in numbered[0], numbered[0]
    for one_row in ("1,000 ms over", "2,000 ms over", "3,000 ms over"):
        assert not [ln for ln in lines if one_row in ln], (
            f"the printed batch figure is a single row ({one_row})")


def test_engine_ms_above_one_turn_but_below_their_sum_is_joined(corpus):
    """Clause 3: engine ms 500,000 against turns of 300,000 and 400,000 is joined, and
    appears in no mismatch list and no clock-mismatch line.

    This is the exclusion the bare read manufactures. The rule as this module documents
    it is "a session whose de-duplicated engine ms exceeds the sum of its
    `usage.duration_ms`"; the shipped comparison was against one row, so whichever row
    SQLite returned the session was thrown out — engine ms and denominator both — and
    the sessions with several turns are the long ones that hold the most engine ms. On
    the live window the shipped comparison throws out 12 sessions and the summed one
    throws out 0, so the report was telling its reader that sessions disagreed about
    time when the only disagreement was one its own query invented.
    """
    sid = "20261116_autocode_9002"
    cls = _autocode_class(corpus, sid=sid, engine_ms=500_000,
                          turns=[(300_000, 5_000, None), (400_000, 5_000, None)])
    report = _collect(corpus)
    assert sid not in [m["session_id"] for m in report["mismatched"]], (
        "excluded because its engine span exceeds ONE turn; the sum of its two turns "
        "contains it, which is the rule the module states")
    assert sid not in cls["mismatched"]
    assert cls["engine_ms"] == 546_500, (
        "the session is missing from the class, so its engine ms AND its denominator "
        "both vanished from every share of this class")
    assert cls["turn_ms"] == 1_010_000 and cls["tool_ms"] == 227_000

    text = engine_share.format_report(report)
    named = [ln for ln in text.splitlines()
             if "clock mismatch" in ln or (": engine " in ln and " ms > turn " in ln)]
    assert not [ln for ln in named if "autocode" in ln], (
        "an autocode session is named as a clock mismatch: " + repr(named))
    assert sum("20261116_bench_0002" in ln for ln in named) == 2, (
        "the corpus's one honest mismatch (bench_0002: engine 8,000 ms of a 1,000 ms "
        f"turn) must be the only session named, on both its lines: {named}")


def test_engine_ms_above_the_sum_of_all_rows_is_still_a_clock_mismatch(corpus):
    """Clause 4, the direction that must not be lost: widening the denominator does not
    disarm the gate, and a mismatch still folds NOTHING.

    Engine ms 800,000 exceeds the SUM of the session's two rows (300,000 + 400,000), so
    it is still named. "Folds nothing" is proved as byte-identity: the autocode row is
    rendered before the session exists and again after, and must be the same string —
    whichever figure the mismatch leaked into (engine_ms, turn_ms, tool_ms, either
    share, the tool-call count), the row would change.

    This node passes on the base tree too, because that session disagrees under either
    denominator. It is a guard, and its job is to fail on the day someone clears the
    noise by dropping the comparison.
    """
    sid = "20261116_autocode_9003"
    before = _autocode_figures(_collect(corpus))
    _multi_turn_session(corpus["sessions"], sid=sid, engine_ms=800_000,
                        turns=[(300_000, 250_000, None), (400_000, 250_000, None)])

    report = _collect(corpus)
    assert [m["session_id"] for m in report["mismatched"]
            if m["session_id"] == sid] == [sid], (
        "the session that disagrees with both readings has to stay named")
    cls = _class(report, "autocode")
    assert cls.get("engine_ms") == 46_500 and cls["turn_ms"] == 310_000
    assert cls["tool_ms"] == 217_000

    assert _autocode_figures(report) == before, (
        "the excluded session moved a published figure, so it is still being folded")


def test_the_above_one_explanation_cites_the_measured_batch_term(corpus):
    """Clause 5: a class that prints above 1.0 explains itself with the measured
    figure, not with parallel calls overlapping.

    The parenthetical this replaces said tool_ms_total "gives each of several calls
    issued together its own span, so on a class that parallelises the two overlap".
    Measured 2026-12-05 against the batch term over the 391 autocode usage rows that
    carry tool_batch_ms_total: the median tool_batch_ms_total / tool_ms_total is 1.0005.
    The batch term charges ONE span to a batch of calls, so it cannot double-count an
    overlap, and it measures the same wall clock as the per-call sum — so the overlap
    story is not what puts a class above 1.0. What did was a denominator read from one
    row of a multi-row session.

    The added session carries no tool_batch_ms_total anywhere, so the note is the only
    explanation on the page for this class's figure, and the retired wording cannot be
    hiding on another line of the same class.
    """
    _autocode_class(corpus, sid="20261116_autocode_9004", engine_ms=300_000,
                    turns=[(400_000, 900_000, None), (600_000, 1_100_000, None)])
    text = engine_share.format_report(_collect(corpus))

    note = [ln for ln in text.splitlines() if ">1 here is not a clock mismatch" in ln]
    assert len(note) == 1, (
        "autocode is above 1.0 and has to say why; a number with no reason is what the "
        f"reader is left with otherwise: {text}")
    assert "1.0005" in note[0] and "n=391" in note[0] and "2026-12-05" in note[0], note[0]
    assert "parallelis" not in note[0] and "own span" not in note[0], note[0]
    assert "no tool event" in note[0], (
        "the note's other half — that these are the sessions whose turns log no tool "
        f"event, so the clocks genuinely disagree there — must survive: {note[0]}")

    header = next(ln for ln in text.splitlines()
                  if ln.startswith("all classes: tool_ms_total/turn_ms"))
    assert "parallelis" not in header and "own span" not in header, header
    assert "1.0005" in header, header
