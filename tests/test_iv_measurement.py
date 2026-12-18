"""IV plan R3: the measurement loop — A/B split, human verdicts, weekly outcome
score, the tracked corpus, and the scorer's test-session exclusion."""

from __future__ import annotations

import asyncio
import datetime as dt
import gzip
import inspect
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

import yaml

import pytest

from app import usage_store
from app.inner_voice import ab

ROOT = Path(__file__).resolve().parents[1]


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ---------------------------------------------------------------------------
# Human verdicts
# ---------------------------------------------------------------------------


def _row(**kw) -> int:
    base = dict(session_id="s1", turn_id="t1", sequence_in_turn=1,
                trigger="assistant_message", action="inject", content="go on")
    base.update(kw)
    return usage_store.record_inner_voice_observation(**base)


def test_a_verdict_is_stored_listed_and_cleared():
    rid = _row()
    assert usage_store.set_inner_voice_observation_verdict(rid, "up")
    got = usage_store.list_inner_voice_observations(session_id="s1")[0]
    assert got["verdict"] == "up" and got["verdict_at"]
    assert usage_store.set_inner_voice_observation_verdict(rid, None)
    got = usage_store.list_inner_voice_observations(session_id="s1")[0]
    assert got["verdict"] is None and got["verdict_at"] is None


def test_a_verdict_outside_the_pair_is_refused():
    rid = _row()
    with pytest.raises(ValueError):
        usage_store.set_inner_voice_observation_verdict(rid, "meh")
    assert not usage_store.set_inner_voice_observation_verdict(10**9, "up")


def test_the_route_answers_400_and_404():
    from fastapi import HTTPException
    from app.routers.inner_voice import set_observation_verdict

    rid = _row()
    assert _run(set_observation_verdict(rid, {"verdict": "down"}))["verdict"] == "down"
    with pytest.raises(HTTPException) as e:
        _run(set_observation_verdict(rid, {"verdict": "sideways"}))
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        _run(set_observation_verdict(10**9, {"verdict": "up"}))
    assert e.value.status_code == 404


def test_the_bubble_offers_thumbs():
    src = (ROOT / "web/src/components/ObservationBubble.tsx").read_text()
    assert "innerVoiceSetVerdict" in src and "isLabelable(obs.action)" in src


# ---------------------------------------------------------------------------
# A/B assignment
# ---------------------------------------------------------------------------

_CFG = {"enabled": True, "name": "iv-test", "start": "2026-09-25",
        "end": "2026-10-09", "fraction_on": 0.5}


def test_the_arm_is_a_pure_function_of_the_id():
    ids = [f"20260925_1200{i:02d}_{i:04x}" for i in range(60)]
    first = [ab.arm_for(i, name="iv-test") for i in ids]
    assert first == [ab.arm_for(i, name="iv-test") for i in ids]
    # A different experiment name reshuffles.
    assert first != [ab.arm_for(i, name="iv-other") for i in ids]


def test_the_split_is_roughly_the_fraction():
    ids = [f"20260925_{i:06d}_ab" for i in range(4000)]
    on = sum(ab.arm_for(i, name="iv-test", fraction_on=0.5) == "on" for i in ids)
    assert 1800 < on < 2200
    assert all(ab.arm_for(i, name="x", fraction_on=0.0) == "off" for i in ids[:200])


def test_assignment_only_inside_an_enabled_window():
    d = dt.date(2026, 9, 30)
    got = ab.assignment("20260930_120000_ab12", today=d, cfg=_CFG)
    assert got and got["inner_voice"] == (got["inner_voice_ab"]["arm"] == "on")
    assert got["inner_voice_evaluate_user_turns"] == got["inner_voice"]
    assert ab.assignment("x", today=dt.date(2026, 10, 9), cfg=_CFG) is None  # end exclusive
    assert ab.assignment("x", today=dt.date(2026, 9, 24), cfg=_CFG) is None
    assert ab.assignment("x", today=d, cfg={**_CFG, "enabled": False}) is None
    assert ab.assignment("x", today=d, cfg={"enabled": True}) is None  # no window


def test_a_new_chat_is_created_with_its_arm(monkeypatch, tmp_path):
    import app.sessions_io as sio

    monkeypatch.setattr(sio, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(ab, "ab_config", lambda: {**_CFG, "start": "2000-01-01",
                                                   "end": "2999-01-01"})
    _run(sio._save_session_meta("20260930_120000_ab12", "primary", preview="hi"))
    data = json.loads((tmp_path / "20260930_120000_ab12.json").read_text())
    assert data["inner_voice_ab"]["experiment"] == "iv-test"
    assert data["inner_voice"] == (data["inner_voice_ab"]["arm"] == "on")
    # A worker-shaped id is never enrolled.
    _run(sio._save_session_meta("20260930_120000_autocode_ab12", "primary"))
    w = json.loads((tmp_path / "20260930_120000_autocode_ab12.json").read_text())
    assert "inner_voice_ab" not in w and w["inner_voice"] is False


def test_the_ab_report_reads_outcomes_from_the_event_log(tmp_path):
    from scripts.iv_ab_report import load_sessions, report

    sessions, logs = tmp_path / "s", tmp_path / "e"
    sessions.mkdir()
    logs.mkdir()

    def make(sid, arm, stops, corr=False):
        (sessions / f"{sid}.json").write_text(json.dumps({
            "session_id": sid, "created_at": "2026-09-26T10:00:00",
            "inner_voice": arm == "on",
            "inner_voice_ab": {"experiment": "iv-test", "arm": arm},
            "messages": [{"role": "user", "content": "do it"},
                         {"role": "user", "content": "you didn't finish it" if corr else "thanks"}],
        }))
        lines = [json.dumps({"event": "brain1.result_message", "turn_id": f"t{i}",
                             "data": {"stop_reason": s, "num_turns": 3, "duration_ms": 2000}})
                 for i, s in enumerate(stops)]
        (logs / f"{sid}.events.jsonl").write_text("\n".join(lines) + "\n")

    make("a1", "on", ["stop", "stop"])
    make("a2", "off", ["stop", "max_turns"], corr=True)
    make("a3", "on", ["stop"])
    # Crossed over: assigned on, then switched off by hand.
    (sessions / "a4.json").write_text(json.dumps({
        "session_id": "a4", "created_at": "2026-09-26", "inner_voice": False,
        "inner_voice_ab": {"experiment": "iv-test", "arm": "on"}}))
    rep = report(load_sessions(sessions, "iv-test"), logs)
    assert rep["crossed_over"] == 1
    assert rep["arms"]["on"]["turns"] == 3 and rep["arms"]["on"]["bad_stop_rate"] == 0
    assert rep["arms"]["off"]["bad_stop_rate"] == 0.5
    assert rep["arms"]["off"]["correction_rate"] == 1.0
    assert rep["arms"]["on"]["median_iterations"] == 3


# ---------------------------------------------------------------------------
# The outcome scorer, weekly, without the test suite's sessions
# ---------------------------------------------------------------------------


def test_the_scorer_leaves_out_the_six_test_sessions(tmp_path, capsys):
    from scripts import iv_outcome_score as sc

    db = tmp_path / "u.db"
    c = sqlite3.connect(db)
    c.execute("""CREATE TABLE inner_voice_observations (id INTEGER PRIMARY KEY,
        session_id TEXT, turn_id TEXT, sequence_in_turn INT, trigger TEXT, action TEXT,
        reason TEXT, content TEXT, related_tool TEXT, input_tokens INT, output_tokens INT,
        cache_read INT, latency_ms INT, model TEXT, error TEXT, created_at TEXT, safeguard TEXT)""")
    for sid in ("test_sess", "real_one"):
        c.execute("INSERT INTO inner_voice_observations (session_id, turn_id, "
                  "sequence_in_turn, trigger, action, created_at) VALUES (?,?,?,?,?,?)",
                  (sid, "t", 1, "assistant_message", "inject", "2026-09-24T10:00:00"))
    c.commit()
    c.close()
    sc.main(["--db", str(db), "--event-logs", str(tmp_path), "--json"])
    assert json.loads(capsys.readouterr().out)["window"]["observations"] == 1
    sc.main(["--db", str(db), "--event-logs", str(tmp_path), "--json",
             "--include-test-sessions"])
    assert json.loads(capsys.readouterr().out)["window"]["observations"] == 2


def _recorder():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "iv_metrics_record_r3", ROOT / "scripts" / "iv_metrics_record.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_outcome_score_is_due_weekly(tmp_path):
    rec = _recorder()
    series = tmp_path / "s.jsonl"
    now = dt.datetime(2026, 9, 30, tzinfo=dt.timezone.utc)
    assert rec.outcome_score_due(series, now=now)  # never run
    series.write_text(json.dumps({"recorded_at": "2026-09-27T00:00:00+00:00",
                                  "outcome_score": {"since": "x"}}) + "\n"
                      + json.dumps({"recorded_at": "2026-09-29T00:00:00+00:00"}) + "\n")
    assert not rec.outcome_score_due(series, now=now)
    assert rec.outcome_score_due(series, now=now + dt.timedelta(days=5))


# ---------------------------------------------------------------------------
# The tracked corpus
# ---------------------------------------------------------------------------


def test_the_seed_classifies_and_hand_labels(tmp_path):
    from scripts.iv_corpus import seed_rows

    day = tmp_path / "2026-09-05"
    day.mkdir()
    (day / "20260905_1_ivab.md").write_text(
        "user: find the chrome extension\n"
        "lloyd: It is in ~/lloyd/chrome-extension.\n"
        "user: [INNER VOICE] You found the extension but the user's actual question — how to load it\n"
        "lloyd: Open chrome://extensions and load it unpacked.\n"
        "user: [INNER VOICE] Stop: you have run the same call 3 times for x.\n"
        "lloyd: *(Inner Voice stopped this turn — looping)*\n")
    rows = seed_rows(tmp_path)
    kinds = [(r["kind"], r["label"]) for r in rows]
    assert ("model_inject", "helped") in kinds
    assert ("guard_repetition", None) in kinds and ("cancel", None) in kinds
    helped = next(r for r in rows if r["label"] == "helped")
    assert "chrome-extension" in helped["before"] and "unpacked" in helped["after"]


def test_the_seeded_corpus_is_in_the_tree_and_matches_the_review():
    rows = [json.loads(line) for line in
            (ROOT / "eval/iv/recovered-2026-08-22..09-21.jsonl").read_text().splitlines()]
    kinds = {}
    for r in rows:
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    assert kinds == {"guard_repetition": 242, "model_inject": 26, "cancel": 2}
    assert sum(r["label"] == "harmful" for r in rows) == 3


def test_export_appends_labelled_rows_once(tmp_path, monkeypatch):
    from scripts.iv_corpus import append_new, export_rows

    db = tmp_path / "usage.db"
    monkeypatch.setattr(usage_store, "DB_PATH", db)
    rid = _row(session_id="x1")
    _row(session_id="x1", sequence_in_turn=2)  # unlabelled, not exported
    usage_store.set_inner_voice_observation_verdict(rid, "down")
    out = tmp_path / "labelled.jsonl"
    assert append_new(out, export_rows(db)) == 1
    assert append_new(out, export_rows(db)) == 0
    usage_store.set_inner_voice_observation_verdict(rid, "up")
    assert append_new(out, export_rows(db)) == 1  # a relabel replaces
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["label"] == "up"


def test_the_observer_replay_scores_only_what_it_can(tmp_path):
    """R4's harness: a labelled row with no recorded terminal text replays as
    an empty stop, where an inject is always right — so it is not scored."""
    from scripts.iv_observer_model_eval import load_cases, review_prompt

    rows = [
        {"kind": "model_inject", "label": "helped", "request": "load it",
         "before": "The extension is in ~/lloyd.", "session_id": "a"},
        {"kind": "model_inject", "label": "harmful", "request": "x",
         "before": "", "session_id": "b"},                     # no text: skipped
        {"kind": "model_inject", "label": "obsolete", "before": "y",
         "session_id": "c"},                                    # not scored
        {"kind": "guard_repetition", "label": None, "before": "z", "session_id": "d"},
    ]
    (tmp_path / "c.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    cases = load_cases(tmp_path)
    assert [(c["session_id"], c["_want"]) for c in cases] == [("a", "inject")]
    p = review_prompt(cases[0])
    assert "load it" in p and "TERMINAL" in p and "noop, inject, or cancel" in p


# ---------------------------------------------------------------------------
# The iv-chat-1 reading recorded in architecture/inner-voice.md §3 (#2963)
# ---------------------------------------------------------------------------

#: The repo doc is the live one. `workers/sources/arch_review.py::doc_slugs`
#: globs top-level `architecture/*.md`, and the vault's copy of the same name
#: (mtime 2026-08-24) has no §3 at all, so a test that read that file would be
#: grading a stale fork while the doc the cadence reviews went unread.
DOC = ROOT / "architecture" / "inner-voice.md"
VAULT_DOC = Path.home() / "obsidian" / "architecture" / "inner-voice.md"
#: The fleet doc's §Measure paragraph on the same nightly row. It is in this test's read
#: set because it states the deadline the row's flag is judged against to whoever reads
#: about the job that writes the row — and it was the one shipped sentence #4673's round
#: was refused for correcting without reading.
JOBS = ROOT / "architecture" / "autonomy-jobs.md"
SECTION_HEADING = "## 3. The measurement loop"

#: The window `config.yaml` armed, exactly as `window_open` reads it: `start`
#: inclusive, `end` exclusive, both local dates.
WINDOW = "[2026-09-25, 2026-10-09)"
#: The day the reading was taken (`iv_ab_report.py --experiment iv-chat-1`).
READ_DATE = "2026-10-18"
OWED_SENTENCE = "whose reading by `iv_ab_report` is still owed"
_RATE_WORDS = ("bad-stop", "bad_stop", "tool-error", "tool_error", "correction")


def _flat(text: str) -> str:
    """One line per line, markup and wrapping gone.

    The doc is wrapped at ~80 columns and its load-bearing phrases are bolded,
    so a match written against the prose has to survive both, or the check fails
    on a re-wrap rather than on a changed fact.
    """
    return " ".join(text.replace("`", "").replace("*", "").split())


def _section_3(text: str) -> str:
    """§3 and nothing else: from its heading to the next `## ` heading.

    Scoped because every clause says §3 — a ruling parked in the Review log
    would satisfy a whole-file `in` test while being invisible to the reader who
    opens the doc for the measurement loop.
    """
    assert SECTION_HEADING in text, f"no {SECTION_HEADING!r} heading in {DOC.name}"
    rest = text.split(SECTION_HEADING, 1)[1]
    end = rest.find("\n## ")
    assert end != -1, "§3 runs to the end of the file, so its span is unbounded"
    body = rest[:end]
    assert len(body) > 500, f"§3 extracted only {len(body)} chars — vacuous"
    return body


def _py_function(name: str, rel: str = "app/sessions_io.py") -> str:
    """The source of one top-level function, for claims about what code calls."""
    import ast

    tree = ast.parse((ROOT / rel).read_text())
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.unparse(node)
    raise AssertionError(f"no top-level {name}() in {rel}")


def _cited_span(rel: str, start: int, end: int) -> str:
    """The lines a doc citation points at, 1-based and inclusive."""
    lines = (ROOT / rel).read_text().splitlines()
    assert 0 < start <= end <= len(lines), f"{rel}:{start}-{end} is past EOF ({len(lines)} lines)"
    return "\n".join(lines[start - 1:end])


def test_section_3_records_the_zero_population_without_inventing_a_rate():
    """Clause 1: the reading is recorded, and zero turns buys no rate.

    Both arms really are 0 sessions / 0 turns, so the honest record is the zero
    plus the fact that `iv_ab_report` prints `null` for every rate. A bad-stop,
    tool-error or correction figure quoted from this experiment would be a
    division by nothing wearing the clothes of a measurement.
    """
    s = _flat(_section_3(DOC.read_text()))

    assert "both arms: 0 sessions, 0 turns" in s, s[:400]
    assert WINDOW in s, "the reading is not tied to the window it was taken over"
    assert READ_DATE in s, "a reading without its date is a claim about no particular day"
    assert "null" in s, "the report's own nulls are the evidence that no rate exists"
    assert "no arm-level bad-stop, tool-error or correction rate exists for iv-chat-1" in s

    for word in _RATE_WORDS:
        for sentence in (p for p in s.split(". ") if word in p):
            assert "%" not in sentence, f"{word} carries a percentage: {sentence!r}"
            for banned in ("precision", "lift", "0.0", "0.1"):
                assert banned not in sentence, \
                    f"{word} sentence carries a rate figure ({banned!r}): {sentence!r}"


def test_section_3_records_that_the_reopen_condition_ran_and_closed():
    """Clause 2: #2149's condition was a promise about this day, and it fired.

    The condition is quoted rather than paraphrased: the whole point is that the
    ruling is no longer open, so the sentence that closed it has to survive in
    the doc that now carries the verdict.
    """
    s = _flat(_section_3(DOC.read_text()))

    assert "#2149" in s, "the ruling's provenance is not recorded"
    assert "after the inner_voice.ab window end 2026-10-09, if iv_ab_report still " \
           "reads 0/0 arms, record-only is permanent" in s
    assert "permanent" in s
    assert "record-only" in s
    assert "#833" in s, "the ruling the condition guards is #833's; name it"
    assert "no observer-prompt change" in s.lower(), "permanence must say what it forbids"


def test_section_3_names_the_wiring_gap_and_its_citations_resolve():
    """Clause 3: the empty arms are a wiring fact, and the pointers are live.

    Three things have to hold together: the doc names both writers, the line
    ranges it cites really are those functions, and the code really does call
    ab.assignment from one place only — because the one place is the branch a
    chat cannot reach, since create_session has already written the file.
    """
    s = _flat(_section_3(DOC.read_text()))

    assert "_save_session_meta" in s and "create_session" in s and "ab.assignment" in s
    assert "app/sessions_io.py:1448" in s and "app/sessions_io.py:398" in s

    cited_branch = _cited_span("app/sessions_io.py", 1448, 1456)
    assert "ab import assignment" in cited_branch and "_iv_ab(session_id)" in cited_branch
    assert "mission-control" in cited_branch
    assert _cited_span("app/sessions_io.py", 398, 398).startswith("def create_session(")

    create = _py_function("create_session")
    assert "assignment" not in create, "create_session stamps now, so the doc is stale"
    assert "assignment(" in _py_function("_save_session_meta") or \
           "ab import assignment" in _py_function("_save_session_meta")

    hits = [p.relative_to(ROOT) for p in (ROOT / "app").rglob("*.py")
            if "ab import assignment" in p.read_text()]
    assert [Path("app/sessions_io.py")] == hits, \
        f"ab.assignment is called from {hits}, not only from sessions_io"


def test_section_3_says_the_arms_are_unrecoverable_and_where_to_stamp():
    """Clause 4: ab.py promises a recompute the reading half does not perform.

    `iv_ab_report.py` selects sessions from the stored `inner_voice_ab` stamp and
    never recomputes from the session id, so an experiment that was never stamped
    reads 0/0 for the rest of its life — iv-chat-1 included. The doc has to carry
    that asymmetry, or the next window is armed the same way and fails the same way.
    """
    s = _flat(_section_3(DOC.read_text()))

    assert "inner_voice_ab" in s and "stamp" in s
    assert ":160" in s and ":237" in s, "the two lines that make the arms unrecoverable"
    assert "cannot be reconstructed after the fact" in s
    assert "future window must stamp at the single create writer (create_session)" in s

    report_src = (ROOT / "scripts" / "iv_ab_report.py").read_text()
    assert "assignment(" not in report_src, \
        "the report recomputes now, so the doc's unrecoverability claim is stale"
    assert "inner_voice_ab" in _py_function("load_sessions", "scripts/iv_ab_report.py")
    assert "inner_voice_ab" in _cited_span("scripts/iv_ab_report.py", 160, 160)
    assert "inner_voice_ab" in _cited_span("scripts/iv_ab_report.py", 237, 237)


def test_the_owed_sentence_is_gone_and_the_ruling_is_read_from_the_repo_doc():
    """Clause 5: the debt is paid in the file that owed it, and re-failing works.

    Two failure modes are pinned here. A rewrite that drops the ruling must go
    red — hence 0/0 and `permanent` are both required, not just the absence of
    the owed sentence. And a rewrite that points this check at
    ~/obsidian/architecture/inner-voice.md, the stale fork with no §3, must go
    red too — hence the section extractor is shown to fail on exactly that shape
    of text, written here rather than read from the vault so the proof does not
    depend on how long the fork stays stale.
    """
    text = DOC.read_text()

    assert OWED_SENTENCE not in text
    assert "still owed" not in text, "an owed-marker survived in the doc that just paid it"
    assert "#2963" in text, "the item that closed must be named by the text that closed it"

    s = _flat(_section_3(text))
    assert "0 sessions" in s and "permanent" in s and READ_DATE in s

    assert DOC == ROOT / "architecture" / "inner-voice.md"
    assert not str(DOC).startswith(str(VAULT_DOC.parent)), "grading the vault fork"
    fork_shape = "Intro prose only.\n\n## Some other section\n\nNothing here.\n"
    try:
        _section_3(fork_shape)
    except AssertionError as e:
        assert "heading" in str(e), f"failed for the wrong reason: {e}"
    else:
        raise AssertionError("_section_3 accepted a page with no §3: "
                             "pointing it at the vault copy would pass vacuously")


def test_the_grep_command_section_3_publishes_reproduces_the_call_site():
    """The command §3 tells an operator to run has to run.

    The first draft of this record published `git grep -n "ab.assignment" -- app/`,
    which returns nothing: the only call site is written
    `from app.inner_voice.ab import assignment`, so no pattern of that shape
    matches it. A verify command that exits 1 is worse than none — the reader
    concludes the call site is gone. So the command is extracted from the prose and
    executed, here rather than eyeballed, because the same mistake is one edit
    away for whoever rewrites this bullet.
    """
    import re as _re
    import subprocess

    commands = _re.findall(r"`(git grep [^`]+)`", _section_3(DOC.read_text()))
    assert len(commands) == 1, f"expected one published command in §3, got {commands}"

    proc = subprocess.run(commands[0], shell=True, cwd=ROOT,
                          capture_output=True, text=True)
    assert proc.returncode == 0, (
        f"the command §3 publishes exits {proc.returncode}: {proc.stderr.strip()!r}")
    hits = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(hits) == 1, f"§3 says one line, the command returned {len(hits)}: {hits}"
    assert hits[0].startswith("app/sessions_io.py:1451:"), \
        f"the one hit is not the stamping call site: {hits[0]!r}"
    assert "import assignment" in hits[0]


# ── #3220: the report must name its own enrollment gap ─────────────────────────
#
# `load_sessions` selects solely on the stored `inner_voice_ab` stamp, so a chat that
# was never enrolled is invisible to the report and an unreadable window reads as a
# clean 0/0: on 2026-10-18 the live `--experiment iv-chat-1` run printed both arms at
# sessions 0 / turns 0, every rate and z null, and exited 0 (landed 2f6bd2de). The
# window held 29 mission-control sessions and none carried a stamp, because the sole
# assignment call sits on `_save_session_meta`'s create branch
# (app/sessions_io.py:1451) while `create_session` (app/sessions_io.py:398) mints every
# chat the API creates and never reaches it. These nodes pin the diagnostic that makes
# that shape self-announcing, and pin that it announces without moving the verdict.

#: The window iv-chat-1 was armed over, straight from `config.yaml:248-249`.
_IV_WINDOW = ("2026-09-25", "2026-10-09")


def _report_mod():
    """The report script as a module. The file already imports it this way —
    `from scripts.iv_ab_report import load_sessions, report` — so the diagnostic under
    test is the same object the nightly invocation's `main()` runs."""
    from scripts import iv_ab_report
    return iv_ab_report


def _mc_session(tmp_path: Path, sid: str, *, created_at: str,
                platform: str = "mission-control", stamp: dict | None = None,
                with_message: bool = True, extra: dict | None = None) -> Path:
    """One session file as the store holds it, with the two keys only the create path
    writes (`id`, `created_at`) so it is a real candidate for enrolment."""
    p = tmp_path / f"{sid}.json"
    data: dict = {"id": sid, "platform": platform, "created_at": created_at,
                  "messages": ([{"role": "user", "content": "hello"}]
                               if with_message else [])}
    if stamp is not None:
        data["inner_voice_ab"] = stamp
    data.update(extra or {})
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def _mc_archive(tmp_path: Path, sid: str, *, created_at: str,
                platform: str = "mission-control", stamp: dict | None = None,
                extra: dict | None = None) -> Path:
    """The same session as `_mc_session`, left in the only form a session older than
    `SESSION_ARCHIVE_AGE_DAYS` (90d) has: `retention-sweep.py::sweep_sessions` gzips
    `<id>.json` to `<id>.json.gz` and unlinks the original, and the policy is gzip and
    never delete, so nothing else is coming back for it (#4214)."""
    src = _mc_session(tmp_path, sid, created_at=created_at, platform=platform,
                      stamp=stamp, extra=extra)
    dst = tmp_path / f"{sid}.json.gz"
    dst.write_bytes(gzip.compress(src.read_bytes()))
    src.unlink()
    return dst


def _turnlog(tmp_path: Path, sid: str, gzipped: bool) -> Path:
    """A turn-log sibling of `sid` in either form. Written as a session-SHAPED dict —
    platform and `created_at` and all — so a reader that fails to exclude it by NAME
    cannot hide behind "it did not parse" (#4214 clause 3)."""
    name = f"{sid}-turnlog.json" + (".gz" if gzipped else "")
    body = json.dumps({"id": sid, "platform": "mission-control",
                       "created_at": "2026-10-01T09:00:00.000000",
                       "turns": [{"turn_id": "t0"}]}).encode()
    path = tmp_path / name
    path.write_bytes(gzip.compress(body) if gzipped else body)
    return path


def _truncated_archive(tmp_path: Path, sid: str) -> Path:
    """An archive that died mid-write: a real gzip stream cut in half, which is the
    shape `gzip.open` answers with `EOFError` rather than with content."""
    whole = gzip.compress(json.dumps({"id": sid, "platform": "mission-control",
                                      "created_at": "2026-10-01T09:00:00.000000",
                                      "messages": []}).encode())
    (tmp_path / f"{sid}.json.gz").write_bytes(whole[: len(whole) // 2])
    return tmp_path / f"{sid}.json.gz"


def _not_gzip_archive(tmp_path: Path, sid: str) -> Path:
    """An archive whose bytes are not a gzip stream at all — the `.json.gz` name with
    no magic, which `gzip.open` answers with `BadGzipFile` (an `OSError`)."""
    (tmp_path / f"{sid}.json.gz").write_bytes(b"{\"id\": not really compressed")
    return tmp_path / f"{sid}.json.gz"


def _stamp(arm: str = "on", experiment: str = "iv-chat-1") -> dict:
    return {"experiment": experiment, "arm": arm, "fraction_on": 0.5}


def _window_cfg(start: str = _IV_WINDOW[0], end: str = _IV_WINDOW[1]) -> dict:
    return {"enabled": True, "name": "iv-chat-1", "start": start, "end": end,
            "fraction_on": 0.5}


def test_enrollment_gap_counts_the_population_load_sessions_globs(tmp_path, monkeypatch):
    """Clause 1: the count is over the same set `load_sessions` reads — every transcript
    in the store, live `*.json` or archived `*.json.gz`, turnlog siblings excluded — and
    only the window's platform sessions, split by whether the named experiment's stamp is
    on the file. "Named experiment" is load-bearing: a stamp naming a different
    experiment does not enrol this one. The fixture here is all-live, so its counts are
    the ones this node has always asserted; the archived half of that population is
    pinned by the four nodes below."""
    m = _report_mod()
    monkeypatch.setattr(ab, "ab_config", _window_cfg)
    in_w, out_w = "2026-10-01T09:00:00.000000", "2026-11-01T09:00:00.000000"
    _mc_session(tmp_path, "mc-in-1", created_at=in_w, stamp=_stamp("on"))
    _mc_session(tmp_path, "mc-in-2", created_at=in_w)
    _mc_session(tmp_path, "mc-in-3", created_at=in_w)
    _mc_session(tmp_path, "mc-out", created_at=out_w)              # window's far edge
    _mc_session(tmp_path, "mc-before", created_at="2026-09-01T09:00:00.000000")
    _mc_session(tmp_path, "other-platform", created_at=in_w, platform="autocode")
    _mc_session(tmp_path, "no-stamp-exp", created_at=in_w,
                stamp=_stamp("on", experiment="iv-chat-2"))
    (tmp_path / "mc-in-3-turnlog.json").write_text(
        json.dumps([{"session_id": "mc-in-3"}]), encoding="utf-8")   # sibling, not a session
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")

    gap = m.enrollment_gap(tmp_path, "iv-chat-1")

    # 4, not 3: `no-stamp-exp` is a mission-control session inside the window too, and
    # "enrolled" here means stamped FOR THE NAMED EXPERIMENT — a stamp naming
    # `iv-chat-2` enrols this window's chat in someone else's reading, so it belongs in
    # both the population and the gap. That rule is why the file is in this fixture at
    # all: drop it and the count silently becomes 3/1/2, which is also what a helper
    # that matched on the key alone rather than the experiment would report.
    assert gap["platform_sessions"] == 4, gap
    assert gap["stamped"] == 1, gap
    assert gap["unstamped"] == 3, gap
    assert gap["unreadable"] == 1, gap     # counted, and named as a caveat: a wipe reads as no gap
    assert gap["window_start"] == _IV_WINDOW[0] and gap["window_end"] == _IV_WINDOW[1], gap
    assert "config" in gap["window_source"], gap


def test_the_window_is_the_cli_range_when_given_else_the_config_block(tmp_path, monkeypatch):
    """Clause 1's window rule: `--since`/`--until` win, and the experiment's own
    `inner_voice.ab` start/end are the fallback — without it the clause-3 run, which
    passes no dates, would have no window to count against."""
    m = _report_mod()
    monkeypatch.setattr(ab, "ab_config", _window_cfg)
    _mc_session(tmp_path, "oct", created_at="2026-10-01T09:00:00.000000")
    _mc_session(tmp_path, "jun", created_at="2026-06-01T09:00:00.000000")

    cli = m.enrollment_gap(tmp_path, "iv-chat-1", "2026-06-01", "2026-07-01")
    assert cli["platform_sessions"] == 1, cli
    assert "argv" in cli["window_source"], cli

    cfg = m.enrollment_gap(tmp_path, "iv-chat-1")
    assert cfg["platform_sessions"] == 1, cfg      # the October one, via the config window
    assert cfg["window_start"] == _IV_WINDOW[0], cfg

    # An experiment with no config block at all is not an error: it has no window of
    # its own, so the count is over all time and the source says so.
    monkeypatch.setattr(ab, "ab_config", lambda: {})
    all_time = m.enrollment_gap(tmp_path, "iv-chat-1")
    assert all_time["platform_sessions"] == 2, all_time
    assert all_time["window_source"] == "all time (no window given)", all_time


def test_the_gap_line_names_the_counts_and_both_writers(tmp_path, monkeypatch):
    """Clause 2: the line is wiring, not only arithmetic. A reader who has never
    opened `architecture/inner-voice.md` has to learn from it where an arm would have
    to be written, so it names `create_session` (which does not stamp) and
    `_save_session_meta` (the sole stamping site) at their real line numbers."""
    m = _report_mod()
    monkeypatch.setattr(ab, "ab_config", _window_cfg)
    _mc_session(tmp_path, "a", created_at="2026-10-01T09:00:00.000000")
    _mc_session(tmp_path, "b", created_at="2026-10-02T09:00:00.000000")
    _mc_session(tmp_path, "c", created_at="2026-10-03T09:00:00.000000",
                stamp=_stamp("off"))

    line = m.gap_line(m.enrollment_gap(tmp_path, "iv-chat-1"))

    assert line.startswith("ENROLLMENT-GAP:"), line
    assert "create_session" in line and "app/sessions_io.py:398" in line, line
    assert "_save_session_meta" in line and "app/sessions_io.py:1451" in line, line
    # The three counts, in words a reader can act on.
    assert " 3 mission-control sessions" in line, line
    assert "1 stamped for iv-chat-1" in line, line
    assert "2 unstamped" in line, line


def test_the_gap_fires_on_a_partial_store_and_says_nothing_on_a_complete_one(tmp_path,
                                                                            monkeypatch,
                                                                            capsys):
    """Clause 3: one missing stamp is already a broken enrolment, and a window where
    every platform session was stamped has no gap to report — printing the line there
    would teach the reader to ignore the line."""
    m = _report_mod()
    monkeypatch.setattr(ab, "ab_config", _window_cfg)
    partial = tmp_path / "partial"
    partial.mkdir()
    _mc_session(partial, "s1", created_at="2026-10-01T09:00:00.000000", stamp=_stamp())
    _mc_session(partial, "u1", created_at="2026-10-02T09:00:00.000000")
    _mc_session(partial, "u2", created_at="2026-10-03T09:00:00.000000")

    gap = m.enrollment_gap(partial, "iv-chat-1")
    assert (gap["platform_sessions"], gap["stamped"], gap["unstamped"]) == (3, 1, 2), gap

    def _plain(store: Path) -> str:
        capsys.readouterr()
        rc = m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(store),
                     "--event-logs", str(tmp_path / "no-logs")])
        assert rc == 0, rc
        return capsys.readouterr().out

    out = _plain(partial)
    assert "ENROLLMENT-GAP:" in out and "2 unstamped" in out, out

    complete = tmp_path / "complete"
    complete.mkdir()
    for i, arm in enumerate(("on", "off", "on")):
        _mc_session(complete, f"ok{i}", created_at=f"2026-10-0{i + 1}T09:00:00.000000",
                    stamp=_stamp(arm))
    gap2 = m.enrollment_gap(complete, "iv-chat-1")
    assert gap2["unstamped"] == 0, gap2
    assert "ENROLLMENT-GAP" not in _plain(complete)


def test_the_diagnostic_announces_itself_without_moving_the_verdict(tmp_path, monkeypatch,
                                                                    capsys):
    """Clause 4: the whole reason this is a diagnostic and not an alarm. On the live
    unreadable shape — platform sessions in window, not one stamped — the run must say
    the gap out loud and change NOTHING it reports: exit 0, both arms 0/0, all three
    rates and all three z's null, no rate invented, nothing written."""
    m = _report_mod()
    monkeypatch.setattr(ab, "ab_config", _window_cfg)
    store = tmp_path / "store"
    store.mkdir()
    for i in range(2):
        _mc_session(store, f"unstamped{i}", created_at=f"2026-10-0{i + 1}T09:00:00.000000")
    logs = tmp_path / "no-logs"
    before = sorted(p.name for p in store.iterdir())

    rc = m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(store),
                 "--event-logs", str(logs)])
    out = capsys.readouterr().out
    assert rc == 0, rc
    assert "ENROLLMENT-GAP:" in out, out

    capsys.readouterr()
    assert m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(store),
                   "--event-logs", str(logs), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["arms"]["on"]["sessions"] == 0 and payload["arms"]["off"]["sessions"] == 0
    assert payload["arms"]["on"]["turns"] == 0 and payload["arms"]["off"]["turns"] == 0
    for arm in ("on", "off"):
        for key in ("bad_stop_rate", "tool_error_rate", "correction_rate"):
            assert payload["arms"][arm][key] is None, (arm, key, payload["arms"][arm])
    assert payload["z"] == {"bad_stop_rate": None, "tool_error_rate": None,
                            "correction_rate": None}, payload["z"]
    assert payload["enrollment_gap"]["unstamped"] == 2, payload["enrollment_gap"]
    assert "create_session" in payload["enrollment_gap_line"], payload["enrollment_gap_line"]
    # The two payload views agree with the plain run rather than restating it.
    assert payload["enrollment_gap_line"] in out, out

    # And a diagnostic that writes is a second instrument nobody asked for.
    assert sorted(p.name for p in store.iterdir()) == before, (before,
                                                               sorted(store.iterdir()))


# ---------------------------------------------------------------------------
# #4214: the store is 2/3 archive, and a window older than 90 days read its own
# erasure. `retention-sweep.py::sweep_sessions` gzips `<id>.json` to
# `<id>.json.gz` once `last_active` passes `SESSION_ARCHIVE_AGE_DAYS` (90) and
# unlinks the original, so past that horizon an archive is the ONLY copy a session
# ever has. Both readers here globbed `*.json`, which made the sweep erase the
# evidence: `enrollment_gap()` counted `platform_sessions: 0`, `main` suppressed the
# line (it prints only `if gap["unstamped"]`), and the run returned exactly the
# clean 0/0, all-rates-null, `enrollment_gap_line: null` reading #3220 exists to
# make impossible. Measured on 2026-11-17 with one identical unstamped
# mission-control window session: live, the run printed the gap line naming 1;
# archived, the same command printed `sessions 0 0` with `platform_sessions: 0` and
# `enrollment_gap_line: None`. These nodes pin the widening — one gzip-transparent
# population, the `app/uptake.py:622-674` precedent, read by BOTH readers.
# ---------------------------------------------------------------------------


def test_enrollment_gap_counts_an_archived_window_session(tmp_path, monkeypatch, capsys):
    """Clause 1: a window session stored only as `<id>.json.gz` is in the population.
    One live plus one archived unstamped window session is TWO sessions and two
    unstamped, in the plain line, in `--json`, and across the CLI process boundary."""
    m = _report_mod()
    monkeypatch.setattr(ab, "ab_config", _window_cfg)
    live = _mc_session(tmp_path, "mc-live", created_at="2026-10-02T09:00:00.000000")
    arch = _mc_archive(tmp_path, "mc-arch", created_at="2026-10-01T09:00:00.000000")
    # Archived AND outside the window: the widening must not turn the count into
    # "every archive in the store", or the window stops meaning anything.
    _mc_archive(tmp_path, "mc-after-window", created_at="2026-11-01T09:00:00.000000")
    assert (live.name, arch.name) == ("mc-live.json", "mc-arch.json.gz"), (live, arch)

    gap = m.enrollment_gap(tmp_path, "iv-chat-1")

    assert gap["platform_sessions"] == 2, gap
    assert (gap["stamped"], gap["unstamped"]) == (0, 2), gap
    line = m.gap_line(gap)
    assert " 2 mission-control sessions" in line, line
    assert "2 unstamped" in line, line

    # The `--json` surface, so the two views cannot disagree about an archived window.
    capsys.readouterr()
    assert m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(tmp_path),
                   "--event-logs", str(tmp_path / "no-logs"), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["enrollment_gap"]["platform_sessions"] == 2, payload["enrollment_gap"]
    assert payload["enrollment_gap_line"] and "2 unstamped" in payload["enrollment_gap_line"]

    # And across the real process boundary: the nightly invokes this file as a script
    # over the live store, so "importable and correct" is not the shipped shape.
    import subprocess
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "iv_ab_report.py"),
         "--experiment", "iv-chat-1", "--sessions-dir", str(tmp_path),
         "--event-logs", str(tmp_path / "no-logs")],
        capture_output=True, text=True, cwd=ROOT, timeout=180)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "ENROLLMENT-GAP: 2 mission-control sessions" in proc.stdout, proc.stdout
    assert "2 unstamped" in proc.stdout, proc.stdout


def test_load_sessions_counts_an_archived_stamped_session(tmp_path):
    """Clause 2: the arms themselves, not only the gap line. `load_sessions` selects on
    the stored stamp, so a stamped session that archived vanished from its arm and an
    aged window reported `0 vs 0, not enough data` — the erasure #2149's permanence
    ruling is read from. Three stamped sessions, one live and two archived, are three
    sessions with their turns, so an older-than-90d window still reports a population."""
    from scripts.iv_ab_report import load_sessions, report

    sessions, logs = tmp_path / "s", tmp_path / "e"
    sessions.mkdir()
    logs.mkdir()

    def make(sid: str, arm: str, stops: list[str], *, archived: bool):
        writer = _mc_archive if archived else _mc_session
        writer(sessions, sid, created_at="2026-10-01T09:00:00.000000",
               stamp={"experiment": "iv-chat-1", "arm": arm},
               extra={"session_id": sid, "inner_voice": arm == "on"})
        lines = [json.dumps({"event": "brain1.result_message", "turn_id": f"t{i}",
                             "data": {"stop_reason": s, "num_turns": 3,
                                      "duration_ms": 2000}})
                 for i, s in enumerate(stops)]
        (logs / f"{sid}.events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    make("live-on", "on", ["stop", "stop"], archived=False)
    make("aged-on", "on", ["stop"], archived=True)
    make("aged-off", "off", ["max_turns"], archived=True)

    loaded = load_sessions(sessions, "iv-chat-1")
    assert sorted(str(s.get("id")) for s in loaded) == ["aged-off", "aged-on",
                                                        "live-on"], loaded
    rep = report(loaded, logs)
    assert rep["arms"]["on"]["sessions"] == 2, rep["arms"]["on"]
    assert rep["arms"]["on"]["turns"] == 3, rep["arms"]["on"]
    assert rep["arms"]["off"]["sessions"] == 1, rep["arms"]["off"]
    assert rep["arms"]["off"]["turns"] == 1, rep["arms"]["off"]
    # The archived turn is the arm's only bad stop, so a rate exists at all only
    # because the archive was read: 1/1 on the off arm against 0/3 on.
    assert rep["arms"]["off"]["bad_stop_rate"] == 1.0, rep["arms"]["off"]
    assert rep["arms"]["on"]["bad_stop_rate"] == 0, rep["arms"]["on"]


def test_turn_logs_stay_excluded_from_the_archived_population(tmp_path, monkeypatch):
    """Clause 3: the widening must not re-admit what today's
    `name.endswith("-turnlog.json")` skip keeps out. Both fixtures are session-SHAPED
    dicts — `platform: mission-control`, `created_at` inside the window — so an
    exclusion that only knows the `.json` spelling cannot hide behind a parse failure:
    the gzipped one would simply count."""
    from scripts.iv_ab_report import load_sessions

    m = _report_mod()
    monkeypatch.setattr(ab, "ab_config", _window_cfg)
    _mc_session(tmp_path, "one", created_at="2026-10-01T09:00:00.000000")
    _turnlog(tmp_path, "one", gzipped=False)
    _turnlog(tmp_path, "two", gzipped=True)

    probe = json.loads(gzip.decompress((tmp_path / "two-turnlog.json.gz").read_bytes()))
    assert probe["platform"] == "mission-control", probe
    assert probe["created_at"].startswith("2026-10-01"), probe

    gap = m.enrollment_gap(tmp_path, "iv-chat-1")
    assert gap["platform_sessions"] == 1, gap        # `two-turnlog.json.gz` is not a session
    assert (gap["stamped"], gap["unstamped"]) == (0, 1), gap
    assert gap["unreadable"] == 0, gap               # and is skipped by name, not by failing
    assert load_sessions(tmp_path, "iv-chat-1") == []


def test_a_damaged_archive_is_counted_and_named(tmp_path, monkeypatch, capsys):
    """Clause 4: two archives that cannot be read — a stream cut in half (`EOFError`)
    and bytes that were never a gzip stream (`BadGzipFile`, an `OSError`) — are added to
    the figure the line already caveats, never dropped as though they were stamped or
    absent. A silent archive is how #4214 got here in the first place."""
    m = _report_mod()
    monkeypatch.setattr(ab, "ab_config", _window_cfg)
    _mc_archive(tmp_path, "whole", created_at="2026-10-01T09:00:00.000000")
    _truncated_archive(tmp_path, "rotten")
    _not_gzip_archive(tmp_path, "fake")

    gap = m.enrollment_gap(tmp_path, "iv-chat-1")
    assert gap["platform_sessions"] == 1, gap        # the broken two are not sessions
    assert (gap["stamped"], gap["unstamped"]) == (0, 1), gap
    assert gap["unreadable"] == 2, gap               # counted, not dropped
    assert "2 did not parse" in m.gap_line(gap), m.gap_line(gap)

    capsys.readouterr()
    assert m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(tmp_path),
                   "--event-logs", str(tmp_path / "no-logs")]) == 0
    out = capsys.readouterr().out
    assert "ENROLLMENT-GAP:" in out, out
    assert "2 did not parse" in out, out


def test_a_session_in_both_forms_counts_once_and_reads_as_the_live_file(tmp_path,
                                                                       monkeypatch):
    """The rule the shared iterator inherits from `app/uptake.py::_session_transcripts`:
    a session present in BOTH forms is the state a sweep interrupted between its
    `gzip.open()` and its `path.unlink()`, and it is ONE session — the live file, which
    is the current prose. Counting the pair as two would inflate the window's population,
    and letting the archive win would report text the session has since outgrown."""
    m = _report_mod()
    monkeypatch.setattr(ab, "ab_config", _window_cfg)
    # Archive first: `_mc_archive` writes the live file, gzips it and unlinks it, so the
    # unstamped live file below is the one that stands at the end.
    _mc_archive(tmp_path, "dup", created_at="2026-10-01T09:00:00.000000",
                stamp=_stamp("on"))
    _mc_session(tmp_path, "dup", created_at="2026-10-01T09:00:00.000000")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["dup.json", "dup.json.gz"]

    gap = m.enrollment_gap(tmp_path, "iv-chat-1")
    assert gap["platform_sessions"] == 1, gap        # one session, not two files
    assert (gap["stamped"], gap["unstamped"]) == (0, 1), gap   # the live file wins


def test_the_config_block_carries_the_precondition_as_comment_only():
    """Clause 5: whoever moves `end` forward has to read the precondition first, so it
    lives in the block — and the five keys stay exactly where they are, because the
    values are not this clause's to change."""
    lines = (ROOT / "config.yaml").read_text(encoding="utf-8").split("\n")
    # Located by its key, never by a row number. #3326's clause 4 REQUIRES a comment
    # edit to `djev.shadow.queue_max` above this block, and a comment edit moves
    # every row index below it while moving no value: at base 414868f5 the block
    # began at lines[244], and it begins at lines[254] now because that comment grew
    # by ten lines. A row index is not a value and was never this clause's to hold;
    # the five keys, their order and their contents are, and every one of them is
    # still asserted below, twice over — against `ab_config()` and against the
    # comment-stripped re-parse at the end of this node.
    at = [i for i, ln in enumerate(lines) if ln.rstrip() == "  ab:"]
    assert len(at) == 1, (
        f"`config.yaml` should hold exactly one two-space-indented `ab:` key and "
        f"holds {len(at)}, so the block can no longer be located by its key")
    start = at[0]
    assert lines[start].strip() == "ab:", lines[start]
    assert lines[start + 1].strip() == "enabled: true"
    assert lines[start + 2].strip() == "name: iv-chat-1"
    assert lines[start + 3].strip() == "start: '2026-09-25'"
    assert lines[start + 4].strip() == "end: '2026-10-09'"
    assert lines[start + 5].strip() == "fraction_on: 0.5"
    assert ab.ab_config() == {"enabled": True, "name": "iv-chat-1",
                                 "start": "2026-09-25", "end": "2026-10-09",
                                 "fraction_on": 0.5}

    block = "\n".join(lines[start:start + 24])
    for phrase in ("0/0", "2026-10-18", "2f6bd2de", "#2149", "create_session",
                   "app/sessions_io.py:398", "app/sessions_io.py:1451"):
        assert phrase in block, f"the ab block no longer says {phrase!r}:\n{block}"
    assert "record-only is permanent" in block.lower(), block

    # Comment text ONLY: strip every comment and the block must still parse to the
    # same five keys, which is the clause's own wording.
    stripped = "\n".join(ln for ln in lines if not ln.lstrip().startswith("#"))
    body = yaml.safe_load(stripped)["inner_voice"]["ab"]
    assert body == ab.ab_config(), body
    assert yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))["inner_voice"]["ab"] == body


# ---------------------------------------------------------------------------
# #4215 — a store that cannot be read is a VOID run, not a null result
# ---------------------------------------------------------------------------
#
# Run this script from any linked worktree and `app.paths` sends SESSIONS_DIR inside
# that tree, where `.lloyd-data` was never created. Until now it then printed both
# arms at 0 sessions / 0 turns, every rate and z null, `enrollment_gap_line: null`
# and exit 0 — over a store that holds ~10,000 sessions in production — which is a
# false claim about the world ("no sessions existed in that window at all") and
# reads as the clean no-gap result #3220 was built to make impossible. `app.paths`
# prints its worktree warning on import (#733), but that is advisory: the JSON view a
# later reader cites was still a clean reading. These nodes make the run itself
# refuse, and pin that the exit code is driven by the SESSIONS STORE ALONE — the
# event-log root is named, never fatal, because #3220's clause 4
# (`test_the_diagnostic_announces_itself_without_moving_the_verdict`) runs a
# populated store against `tmp_path / "no-logs"` and must keep returning 0.


def test_a_missing_sessions_dir_exits_non_zero_in_the_plain_run(tmp_path, capsys):
    """Clause 1: `--sessions-dir` naming a directory that does not exist is void.

    Today this returns 0 with a printed table. The fixture is the worktree shape:
    a path that is simply not there, over the same experiment the nightly reads.
    """
    m = _report_mod()
    missing = tmp_path / "no-store"

    rc = m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(missing),
                 "--event-logs", str(tmp_path / "no-logs")])
    out = capsys.readouterr().out

    assert rc != 0, f"a void run returned {rc}, the #4215 defect"
    assert rc == m.VOID_EXIT, rc
    assert "VOID" in out, out


def test_json_of_a_missing_sessions_dir_exits_non_zero_instead_of_reporting(tmp_path,
                                                                           capsys):
    """Clause 2: `--json` is the surface a doc or later run cites, so it voids too.

    The pre-fix payload for this exact call was a full report — both arms
    `{"sessions": 0, "turns": 0}`, all three rates null, all three z's null,
    `enrollment_gap` all zeros, `enrollment_gap_line: null` — and exit 0. The JSON
    branch is a separate `return` from the plain one (`iv_ab_report.py:401` and
    `:440`), so a guard that only reached the table would leave the cited surface
    clean: hence a node of its own for each mode.
    """
    m = _report_mod()
    missing = tmp_path / "no-store"

    capsys.readouterr()
    rc = m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(missing),
                 "--event-logs", str(tmp_path / "no-logs"), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert rc != 0, f"a void --json run returned {rc}, the #4215 defect"
    assert rc == m.VOID_EXIT, rc
    assert payload["void"] is True, payload


def test_a_store_with_no_parseable_session_record_is_void_in_both_modes(tmp_path,
                                                                       capsys):
    """Clause 3: an empty or unreadable store is the same void, in both modes.

    Three shapes, one verdict, because the defect is "the run measured nothing"
    and not "the path was absent":
      * an existing directory holding nothing at all;
      * a directory holding only a `.json` that does not parse (`{not json`);
      * a directory holding only a `.json.gz` whose bytes are not a gzip stream —
        the `.json.gz` name with no magic, which `gzip.open` answers `BadGzipFile`.
    Every one printed 0/0 and exit 0 before the fix. A store where ONE record
    parses is a different case and stays exit 0, which the last block pins: with
    one good transcript and two broken ones the run is a measurement, and the
    unreadable files are counted by `enrollment_gap`, not silenced.
    """
    m = _report_mod()

    empty = tmp_path / "empty"
    empty.mkdir()
    bad_json = tmp_path / "bad-json"
    bad_json.mkdir()
    (bad_json / "broken.json").write_text("{not json", encoding="utf-8")
    bad_gz = tmp_path / "bad-gz"
    bad_gz.mkdir()
    _not_gzip_archive(bad_gz, "fake")

    for store in (empty, bad_json, bad_gz):
        capsys.readouterr()
        rc_plain = m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(store),
                           "--event-logs", str(tmp_path / "no-logs")])
        assert rc_plain != 0, f"{store.name}: plain returned {rc_plain}"
        assert "VOID" in capsys.readouterr().out, store.name

        capsys.readouterr()
        rc_json = m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(store),
                          "--event-logs", str(tmp_path / "no-logs"), "--json"])
        payload = json.loads(capsys.readouterr().out)
        assert rc_json != 0, f"{store.name}: --json returned {rc_json}"
        assert payload["void"] is True, payload

    # The other edge: one transcript that parses is a store, even among broken ones.
    live = tmp_path / "one-good"
    live.mkdir()
    _mc_session(live, "ok", created_at="2026-10-01T09:00:00.000000")
    (live / "broken.json").write_text("{not json", encoding="utf-8")
    _not_gzip_archive(live, "fake")

    capsys.readouterr()
    assert m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(live),
                   "--event-logs", str(tmp_path / "no-logs")]) == 0
    out = capsys.readouterr().out
    assert "VOID" not in out, out
    assert "ENROLLMENT-GAP:" in out and "2 did not parse" in out, out


def test_a_void_run_names_the_resolved_store_and_the_tree_it_resolved_in(tmp_path,
                                                                        monkeypatch,
                                                                        capsys):
    """Clause 4: the void report says WHICH directory and in WHICH kind of tree.

    `app.paths.describe_tree()` is the string #733 added for exactly this — it
    carries `tree=worktree` when the checkout is a linked git worktree, which is
    the only way a reader can tell an absent worktree store from an empty real one.
    `IS_WORKTREE` is patched rather than assumed so the assertion is deterministic
    from whichever tree the suite runs in; the function reads the global at call
    time, so the patched value is what ships in the line.

    Both carriers are pinned: the plain line and the `--json` field, because the
    second is what survives into an artifact and the first is what a human sees.
    """
    from app import paths

    m = _report_mod()
    monkeypatch.setattr(paths, "IS_WORKTREE", True)
    missing = tmp_path / "no-store"

    capsys.readouterr()
    rc = m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(missing),
                 "--event-logs", str(tmp_path / "no-logs")])
    out = capsys.readouterr().out
    assert rc != 0, rc
    assert str(missing) in out, out
    assert "tree=worktree" in out, out
    assert paths.describe_tree() in out, out

    capsys.readouterr()
    assert m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(missing),
                   "--event-logs", str(tmp_path / "no-logs"), "--json"]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["sessions_dir"] == str(missing), payload
    assert payload["tree"] == paths.describe_tree(), payload
    assert "tree=worktree" in payload["tree"], payload


def test_a_void_run_never_emits_the_clean_shape(tmp_path, capsys):
    """Clause 5: the void payload cannot be mistaken for a measurement of nothing.

    The shape #4215 is about is `enrollment_gap_line: null` beside all-zero counts
    at exit 0. So the void run carries an explicit `void: true` marker AND does not
    emit that shape at all: no `arms`, no `z`, no `enrollment_gap`, no
    `enrollment_gap_line` — a void run produced no measurement to cite. Both halves
    are needed: a marker a consumer can branch on, and the absence of the fields
    whose nulls a doc would otherwise quote.

    The control at the end is the reading that must NOT change: the same script over
    a store with unstamped sessions exits 0 and prints the ENROLLMENT-GAP line.
    That is the live iv-chat-1 reading (29 platform sessions, 0 stamped, 29
    unstamped) in miniature, and it is why void is keyed on the store rather than on
    the arms being empty — an experiment that enrolled nobody is a finding, an
    absent store is not a finding at all.
    """
    m = _report_mod()
    missing = tmp_path / "no-store"

    capsys.readouterr()
    rc = m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(missing),
                 "--event-logs", str(tmp_path / "no-logs"), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert rc != 0, rc
    assert payload["void"] is True, payload
    assert payload["void_reason"], payload
    for key in ("arms", "z", "enrollment_gap", "enrollment_gap_line"):
        assert key not in payload, f"{key} survived into a void payload: {payload}"

    store = tmp_path / "store"
    store.mkdir()
    _mc_session(store, "unstamped", created_at="2026-10-01T09:00:00.000000")
    capsys.readouterr()
    assert m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(store),
                   "--event-logs", str(tmp_path / "no-logs")]) == 0
    out = capsys.readouterr().out
    assert "ENROLLMENT-GAP:" in out and "1 unstamped" in out, out
    assert "VOID" not in out, out


def test_an_absent_event_log_root_is_named_but_never_voids_the_run(tmp_path, capsys,
                                                                  monkeypatch):
    """The event-log half of the acceptance: named, not fatal.

    `report()` walks the event-log root independently of the sessions store, so an
    absent root is the same class of nothing — but making it void would contradict
    #3220's clause 4, which runs a populated store against `tmp_path / "no-logs"`
    and asserts exit 0 with the verdict unchanged. So the root travels in the
    report as `event_logs` / `event_logs_exist` and a plain line, and the exit code
    stays driven by the sessions store alone.
    """
    m = _report_mod()
    monkeypatch.setattr(ab, "ab_config", _window_cfg)
    store = tmp_path / "store"
    store.mkdir()
    _mc_session(store, "u1", created_at="2026-10-01T09:00:00.000000")
    logs = tmp_path / "no-logs"

    capsys.readouterr()
    assert m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(store),
                   "--event-logs", str(logs)]) == 0
    out = capsys.readouterr().out
    assert "VOID" not in out, out
    assert str(logs) in out, out

    capsys.readouterr()
    assert m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(store),
                   "--event-logs", str(logs), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["event_logs"] == str(logs), payload
    assert payload["event_logs_exist"] is False, payload
    assert payload["void"] is False, payload

    real = tmp_path / "logs"
    real.mkdir()
    capsys.readouterr()
    assert m.main(["--experiment", "iv-chat-1", "--sessions-dir", str(store),
                   "--event-logs", str(real), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["event_logs_exist"] is True


# ---------------------------------------------------------------------------
# #4673 — what the doc, the grader and config.yaml say about the synchronous bound
# ---------------------------------------------------------------------------


def test_the_deadline_prose_names_the_key_the_observer_actually_reads():
    """Clause 4: no shipped sentence may state 8,000 ms as the operative synchronous
    bound while `thinking` is on, and the shipped config is what decides that.

    Four surfaces, read against the tracked `config.yaml` rather than a fixture copy of
    it, in the same way the iv-chat-1 reading above is graded against the window
    `config.yaml` armed:

      * `architecture/inner-voice.md`'s bound paragraph must name the key the observer
        takes while `inner_voice.observer.thinking` is true, and must give the blended
        p90 (15,106 ms) and the sync-path p90 (9,290 ms) as two separate figures. The
        sentence it replaced — that the barge-in question "turns on 15,106 ms against
        8,000 ms" — compared a blended population with a deadline no call was applying.
      * `architecture/autonomy-jobs.md`'s §Measure paragraph on this same nightly row,
        which until #4673 stated the flag's bound as "(`sync_deadline_ms` 8,000 from
        `inner_voice.observer.timeout_seconds`, measured 2026-11-26)" and named neither
        `thinking` nor the population. This is the read set the round was refused for
        missing: the review graded that sentence `partial` because no changed test
        opened the file it sits in.
      * `scripts/iv_grade.py` must not keep the bare "The sync deadline sits BELOW p90
        today" sentence, which named neither key nor population.
      * `config.yaml`'s #458 comment must call `timeout_seconds` the non-thinking
        fallback, because the block ships `thinking: true` below the value.

    The assertion that makes this a shipped-state check and not a prose style rule is the
    first one: it reads `thinking` and `thinking_timeout_seconds` out of `config.yaml` and
    requires the doc to name the key those two values make operative. Flip `thinking` to
    false in the tracked config and the doc would have to change with it — which is the
    point, not an inconvenience.
    """
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    obs = cfg["inner_voice"]["observer"]
    assert obs.get("thinking", True) is True, (
        "thinking is off in the tracked config, so `timeout_seconds` IS the operative "
        "bound again and this test's premise — the one #4673 was filed on — has to be "
        "re-read before the prose is called wrong")
    seconds = obs["thinking_timeout_seconds"]
    operative = "inner_voice.observer.thinking_timeout_seconds"

    doc = DOC.read_text(encoding="utf-8")
    start = doc.index("**The bound the percentiles are read against")
    para = doc[start:doc.index("## Review log", start)]
    assert operative in para, para[:400]
    # The millisecond form of the operative key, spelled out beside the key's name: the
    # doc is read by a human deciding whether to wait behind a barge-in, and a bare key
    # path is not a number to decide on. Derived from the tracked config, so the doc
    # cannot drift from the value it is quoting without this going red.
    assert f"{int(seconds) * 1000:,} ms" in para, para[:400]
    # The two populations, stated as two figures, plus the cause and the stakes.
    assert "blended" in para and "15,106 ms" in para and "9,290 ms" in para, para[:400]
    assert "8,000 ms" in para and "fallback" in para, (
        "the paragraph must still say what 8,000 ms is, or the next reader retunes the "
        "wrong key believing it is the bound")
    assert "app/routers/voice.py" in para, (
        "the sentence must say what is at stake in milliseconds — the worker's barge-in")
    assert "turns on 15,106 ms against 8,000 ms" not in doc, (
        "the replaced sentence is back: it ruled a barge-in verdict on a blended p90 over "
        "a non-thinking fallback")

    # The fleet doc, which describes this exact nightly row to whoever is reading about
    # the job that writes it. Read as a whole file for the one claim that was wrong.
    jobs_text = JOBS.read_text(encoding="utf-8")
    assert "`sync_deadline_ms` 8,000" not in jobs_text, (
        "autonomy-jobs.md is stating the non-thinking fallback as the bound "
        "latency_p90_over_sync_deadline is judged against — the sentence #4673 exists to "
        "retire, and the reason a red series read as a barge-in problem for five weeks")
    j_start = jobs_text.index("Since #4345 the same row also carries")
    j_end_marker = "deliberately not copied here."
    jobs = jobs_text[j_start:jobs_text.index(j_end_marker, j_start) + len(j_end_marker)]
    assert operative in jobs, jobs[:400]
    assert f"{int(seconds) * 1000:,} ms" in jobs, (
        "the paragraph must state the operative deadline in milliseconds as well as by "
        f"key, and derived from config.yaml — it says {seconds}s there")
    # The population, named twice: as the key the flag is ruled on, and in words.
    assert "sync_latency_ms_per_call_p90" in jobs and "LAST LLM call of each turn" in jobs, (
        "naming the bound is only half of it: the fleet doc must say the flag is ruled on "
        "the terminal review, not on the blended window")
    assert "blended" in jobs and "13,022 ms" in jobs and "9,290 ms" in jobs, jobs[:400]
    assert "fallback" in jobs, (
        "the paragraph must still say what 8,000 ms is, or the next reader retunes the "
        "wrong key believing it is the bound")
    assert "async_timeout_seconds" in jobs and "13,763 ms" in jobs, (
        "a reader of a false flag must be told the async path is where the live breach "
        "sits, or they conclude nothing is over any deadline")
    assert not re.search(r"[\w/\-.]+\.(?:py|md|yaml|jsonl|json):\d+", jobs), (
        "a bare `path:NNN` citation was added to autonomy-jobs.md. The fleet doc's "
        "accuracy pass must reword prose, not grow the citation corpus the guard in "
        "tests/test_architecture_coverage_doc_claims.py counts.")

    grader = (ROOT / "scripts" / "iv_grade.py").read_text(encoding="utf-8")
    assert "The sync deadline sits BELOW p90 today" not in grader, grader[:200]
    assert "thinking_timeout_seconds" in grader and "LLM call of each turn" in grader, (
        "the grader's own comment must name the key AND the population it divides, which "
        "is the half #4673 found missing from 'the sync deadline sits BELOW p90 today'")

    config_text = (ROOT / "config.yaml").read_text(encoding="utf-8")
    above = config_text[:config_text.index("timeout_seconds: 8")]
    comment = above[above.rindex("# The"):]
    assert "NON-THINKING" in comment and "thinking_timeout_seconds" in comment, comment
    assert "2026-09-05" in comment or "09-05..09-14" in comment, (
        "the p95 figures in this comment are pre-thinking measurements and must stay "
        "dated, or they read as a current measurement of the shipped path again")


# ---------------------------------------------------------------------------
# #5288: what the doc may claim about the worker rail's reader, and about the
# 09-12 checklist when it is run against errand and watch
# ---------------------------------------------------------------------------
#
# Three sentences in the 09-12 section described the shipped reader claim as
# universal while `afdf1612` had already put it behind a per-source set, and left
# #5274 phrased as a question after the item closed with a ruling. A doc pass
# fixes the words; these four pins are what keep the words and the code from
# parting again, because every one of them reads the claim out of the tree or the
# live stores rather than comparing the doc to itself.

#: The reader-source list as the harm table must spell it: the constant, and
#: immediately behind it in one parenthetical, the source names it holds.
_READER_SET_RX = re.compile(r"HUMAN_READABLE_WORKER_SOURCES`?\s*\(([^)]*)\)")

#: Anything that reads as "#5274 has not been decided yet". A ruling may report
#: that a question used to stand; nothing may leave the question standing.
_OPEN_QUESTION_RX = re.compile(
    r"open\s+question|remains\s+open|still\s+unresolved|whether\s+the\s+two\s+belong",
    re.I)

# #5297: §0's population is 28 `runs` rows of `workers.db`, and `workers.db` is a
# queue — `WORKER_RUN_MAX_AGE_DAYS` = 30 prunes `runs` on `completed_at`
# (`scripts/groundskeeper/retention-sweep.py:886`), so the rows §0 was measured on
# are on their way out of it while the queue keeps accruing new ones. #5295 cut a
# tracked extract of those rows for exactly this reason; the three constants below
# name it, the window inside it that is §0's population, and the date the store
# stops holding any of them.

#: The committed carrier, vault-relative. `~/obsidian/` is the only spelling that
#: means the same thing on every machine: a bare `backlog/data/…` resolves against
#: whatever directory the reader is standing in, and a literal `/home/<user>/…`
#: commits a username into a doc.
EXTRACT_REL = "backlog/data/2026-12-17.5295-lloyd-data-workers.db"
VAULT_PREFIX = "~/obsidian/"

#: §0's window, per the artifact's own `witness_meta`: the newest live `watch` row
#: at capture. Filtering the extract's rows to it selects the 27 `watch` + 1
#: `errand` = 28 rows §0 counted, so the population stays selectable even if the
#: artifact is ever cut again at the same name with fresher rows beside it.
SECTION_0_ANCHOR = "2026-12-17T14:36:01Z"

#: The first sweep date that takes every one of the 28 out of `workers.db`: a
#: sweep 30 days back lands on 2026-12-18, past the newest row's 2026-12-17. A
#: sweep dated 2027-01-16 still spares whichever 2026-12-17 rows fall after its
#: own hour, which is why the doc and this constant name 2027-01-17.
SECTION_0_SWEEP_CUTOFF = "2027-01-17"

#: The §0 sentence this module exists to keep honest, as the page now opens it.
#: Everything from here to the end of the block is the guard's own claim about
#: where its population comes from, so it is graded as one unit.
SECTION_0_CLOSING = "`tests/test_iv_measurement.py` re-derives"


def _vault_root() -> Path:
    """`LLOYD_OBSIDIAN_VAULT` if set, else `~/obsidian` — the route the
    board-presence helper uses, duplicated rather than imported so this module has
    one less reason to care what else is in `tests/`."""
    raw = os.environ.get("LLOYD_OBSIDIAN_VAULT")
    return Path(raw).expanduser() if raw else Path.home() / "obsidian"


def _section_0_carrier() -> dict[str, tuple[str, str]]:
    """§0's population out of the tracked extract: session id -> (source, stop_reason).

    Opened read-only by URI and never otherwise: a writable handle in the vault can
    leave a `-wal` beside a tracked artifact, which is the sibling #2960 says must
    never appear there.

    The skip lives HERE, and only here, because clause 3 says so: a checkout with no
    vault has no bytes to read, but the provenance §0 publishes is a sentence in THIS
    repo and stays gradable with the artifact gone. A node that skipped the doc pin
    along with the read is the exact shape that left the sentence ungraded — green,
    watching nothing.
    """
    path = _vault_root() / EXTRACT_REL
    if not path.is_file():
        pytest.skip(f"no §0 extract at {path}; it is a vault artifact, so its absence "
                    "is a fact about this checkout and not about the doc")
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as ec:
        rows = ec.execute(
            "select json_extract(meta_json, '$.session_id'), source, "
            "json_extract(meta_json, '$.stop_reason') from runs "
            "where source in ('watch', 'errand') and completed_at <= ?",
            (SECTION_0_ANCHOR,)).fetchall()
    return {sid: (source, str(stop)) for sid, source, stop in rows if sid}


def _section_0(text: str) -> str:
    """The §0 verdict block, heading to the next `##` section.

    Asserts the heading exists: a green here must never come from a scan that
    found no section to read, which is how the vault fork's missing §3 once read
    as a pass.
    """
    start = text.find("### §0")
    assert start >= 0, "the §0 verdict block is not in the repo doc"
    end = text.find("\n## ", start)
    assert end > start, "the §0 block runs to the end of the file: not a section"
    return text[start:end]


def _block_at(text: str, i: int) -> str:
    """The paragraph or list item holding offset `i`, both ends bounded."""
    start = max(text.rfind("\n\n", 0, i), text.rfind("\n- ", 0, i))
    ends = [x for x in (text.find("\n\n", i), text.find("\n- ", i), text.find("\n#", i),
                        text.find("\n|", i)) if x != -1]
    return text[start:min(ends)] if ends else text[start:]


def test_the_harm_table_scopes_the_reader_claim_to_the_sources_that_define_it():
    """Clause 1: the doc's reader claim is chosen per source, off the one set.

    The comparison is against `guards`, imported: widen or rename
    `HUMAN_READABLE_WORKER_SOURCES` and the sentence in the 09-12 table goes red
    with it, which is the point of extracting the list rather than eyeballing it.
    """
    from app.inner_voice import guards

    text = DOC.read_text(encoding="utf-8")
    rows = [ln for ln in text.splitlines()
            if ln.startswith('| "deliver the final report" on a worker |')]
    assert len(rows) == 1, f"expected one harm-table row, found {len(rows)}"
    row = rows[0]

    m = _READER_SET_RX.search(row)
    assert m, (
        "the row must name the reader set as one parenthetical directly behind the "
        "constant, so this check cannot silently stop reading the list it grades")
    named = {tok.strip().strip("`").strip() for tok in m.group(1).split(",") if tok.strip()}
    assert named == set(guards.HUMAN_READABLE_WORKER_SOURCES), (
        f"the harm table names {sorted(named)} as the sources a human may read, but "
        f"app/inner_voice/guards.py defines {sorted(guards.HUMAN_READABLE_WORKER_SOURCES)}")

    # The phrase survives only inside that scoped sentence, never as a universal.
    assert "no human reader" in row, "the scoped sentence must still name the wording"
    assert "in every worker review: PLATFORM, no human reader" not in text, (
        "the universal claim is back: it asserts to every future reader a property "
        "`guards` says may not hold")

    # The shipped predicate agrees with the list the doc now publishes.
    assert guards.session_is_human_readable("errand")
    assert guards.session_is_human_readable("watch")
    assert not guards.session_is_human_readable("autocode"), (
        "autocode is human-readable now, so the doc's split is wrong in the other "
        "direction and the table row must say so")

    # The equality is not inert: one added member, or the old sentence, fails it.
    assert named | {"board-steward"} != set(guards.HUMAN_READABLE_WORKER_SOURCES)
    retired = ('| "deliver the final report" on a worker | `observer._worker_note` → '
               '`observer_prompt.build_worker_note` in every worker review: PLATFORM, '
               'no human reader, the finalizer collects the outcome |')
    assert not _READER_SET_RX.search(retired), (
        "the extraction matches a row that names no set at all, so clause 1 is ungraded")


def test_5274_is_recorded_as_a_closed_ruling_wherever_it_appears():
    """Clause 2: no site still asks the question #5274 answered.

    Two sites called it an open question — the §2 paragraph and the changelog
    entry describing the pass that added them — so the guard runs over every
    occurrence and each occurrence's own block, not over one hand-picked line.
    """
    text = DOC.read_text(encoding="utf-8")
    hits = [i for i in range(len(text)) if text.startswith("#5274", i)]
    assert len(hits) >= 2, (
        f"#5274 appears {len(hits)} time(s); both the §2 paragraph and the changelog "
        "entry that called it a question must carry the ruling, not just one of them")
    for i in hits:
        block = _block_at(text, i)
        bad = _OPEN_QUESTION_RX.search(block)
        assert not bad, (
            f"a block naming #5274 still reads as undecided ({bad.group(0)!r}): "
            f"{block.strip()[:180]!r}")

    assert "stay on this worker rail" in text, "the §2 ruling must say the sources stay"
    assert "stay on the worker rail" in text, "the changelog must carry the same ruling"
    assert "KEEP" in text, "the ruling is named by the word #5274 recorded it as"

    assert _OPEN_QUESTION_RX.search(
        "#5274 is the open question on whether the two belong on this rail"), (
        "the guard stopped catching the wording this pass retired")


#: What a node about the page must never reach for. Built by concatenation because
#: the node reads its own source: a marker written literally IS the thing it bans,
#: and the check would fail on its own text — the same reason the pairing-extract
#: module builds its marker list that way.
DOC_TEXT_ONLY_MARKERS = ("_section_0_carrier" + "(",
                         "sqlite3." + "connect(",
                         "pytest." + "skip")


def test_the_section_0_publishes_the_extract_that_carries_its_population():
    """Clause 1 + 3: §0 names the carrier of its own population, and the date the
    queue stops being it.

    Every figure in §0 was computed over 28 `watch`/`errand` session ids read out of
    `workers.db`, and `workers.db` is a queue that forgets: the retention sweep
    prunes `runs` on `completed_at` at 30 days, so from a sweep dated 2027-01-17 or
    later it holds none of those 28 while still holding rows accrued since. A page
    that says only "from the live stores" therefore points at nothing on the day it
    stops being checkable by hand, and that is the sentence this node keeps.

    Deliberately independent of `_section_0_carrier`, which skips when the vault has
    no extract: this node's subject is a paragraph committed in THIS checkout, and
    the period in which the extract is the only carrier is exactly the period in
    which its sentence matters most. A skipped node is the shape that lets a
    sentence like that rot green.
    """
    own = inspect.getsource(
        test_the_section_0_publishes_the_extract_that_carries_its_population)
    for marker in DOC_TEXT_ONLY_MARKERS:
        assert marker not in own, (
            f"this node now reaches for {marker!r}, which would have it skip or open a "
            "database instead of reading the page it is about")
    # And the markers must be capable of firing at all: the artifact reader is the
    # code that DOES reach for them, on purpose, so if a rename ever broke the
    # concatenation the absence above would read as satisfied having detected nothing.
    reaching = [m for m in DOC_TEXT_ONLY_MARKERS
                if m in inspect.getsource(_section_0_carrier)]
    assert reaching, (
        "none of the markers occurs in this module's own artifact reader, so the absence "
        "above is asserting something its pattern could never have detected")

    block = _section_0(DOC.read_text(encoding="utf-8"))
    # Wrapping collapsed, backticks KEPT: the code span is what clause 1 requires, so
    # this cannot borrow the module's `_flat`, which strips them.
    flat = " ".join(block.split())

    span = f"`{VAULT_PREFIX}{EXTRACT_REL}`"
    assert span in flat, (
        "§0 no longer cites the extract as a code span carrying the `~/obsidian/` "
        "prefix, so a reader of the figures above has nothing to check them against and "
        "no idea the bytes exist")

    # What the carrier is cited FOR, stated separately because each half can go stale
    # alone: a re-cut artifact moves the count, a retention change moves the date.
    assert "the 28 `watch` and `errand` session ids" in flat, (
        "§0 must say what the extract holds — its own session ids, counted as it counted "
        "them — or the citation names a file without saying what it witnesses")
    assert "`WORKER_RUN_MAX_AGE_DAYS`" in flat and "`completed_at`" in flat, (
        "§0 must name the prune and the column it prunes on, or the date below reads as "
        "a guessed shelf-life rather than a policy anyone can re-derive")
    assert re.search(rf"first retention sweep dated on or after "
                     rf"{re.escape(SECTION_0_SWEEP_CUTOFF)}", flat), (
        f"§0 must name the first sweep dated on or after {SECTION_0_SWEEP_CUTOFF} as the "
        "one that takes all 28: an earlier date is false, because a sweep dated "
        "2027-01-16 still spares the rows whose completed_at falls after its own hour")
    assert "that file, not `workers.db`" in flat, (
        "§0 must say the extract and not the queue is the source once the rows are gone; "
        "publishing the carrier without saying which one wins is the same ambiguity the "
        "closing sentence used to carry")

    # The closing sentence is the one place the page says what re-derives its claims,
    # so it is graded as a unit from its own opening to the end of the block.
    assert SECTION_0_CLOSING in flat, (
        "§0's closing sentence — the one naming this module as the guard — has been "
        "rewritten past recognition, so nothing here is grading it any more")
    tail = flat[flat.index(SECTION_0_CLOSING):]
    assert span in tail, (
        "the closing sentence names this module but not the extract, which leaves a "
        "reader to conclude the figures come straight out of `workers.db` — the store "
        "that will not have them")
    assert "union" in tail, (
        "the closing sentence must say the guard reads the extract AND whatever the "
        "queue still holds, or it promises a check the store alone cannot deliver")
    assert "live store" not in tail, (
        "'from the live stores' is back: the claims are re-derived over the carrier "
        "union now, and the old wording pointed at rows the sweep has already eaten")

    # One spelling only: a bare `backlog/data/…` resolves against the reader's own
    # directory and a literal `/home/…` bakes this machine's username into a doc.
    basename = Path(EXTRACT_REL).name
    strays = [flat[max(0, i - 24):i + len(basename)]
              for i in (m.start() for m in re.finditer(re.escape(basename), flat))
              if not flat[:i].endswith(f"{VAULT_PREFIX}backlog/data/")]
    assert not strays, (
        f"§0 mentions the extract in a spelling that does not name the vault: {strays}")

    # The pins above are capable of firing. This is the retired sentence verbatim —
    # it attributes the re-derivation to the stores and cites no carrier — run
    # through them rather than described.
    retired = ("`tests/test_iv_measurement.py` re-derives the two absence claims from "
               "the live stores over every watch and errand session")
    assert ("live store" in retired and span not in retired and "union" not in retired
            and f"{VAULT_PREFIX}{EXTRACT_REL}" not in retired.replace("`", " ")), (
        "the retired sentence now satisfies the pins above, so the pins have gone soft")


def test_the_section_0_absence_claims_hold_over_every_watch_and_errand_session():
    """Clause 2: §0's two absence claims, re-derived over the carrier union.

    The prose says no watch or errand review ever asked for prose, and that the
    empty-turn guard never fired on them. Both are claims about rows the retention
    sweep is eating: `watch` accrues 3 rows a day while
    `WORKER_RUN_MAX_AGE_DAYS` = 30 prunes the ones §0 read, so a node that builds
    its population from `workers.db` alone keeps passing over a substituted set —
    nonempty, disjoint, and nothing to do with the 28 sessions the doc counted —
    from the first sweep dated on or after 2027-01-17. So the population here is
    the union of the tracked extract's ids and the live ones, and a carrier session
    that ends up ungraded is a failure rather than a silently smaller sample.

    The rows are still read through `guards.asks_for_report`, the same predicate the
    rewrite rail applies, so an observation that grows a report ask turns this red
    instead of quietly making the doc wrong.
    """
    from app import paths
    from app.inner_voice import guards

    block = _section_0(DOC.read_text(encoding="utf-8"))
    assert "asks_for_report" in block, (
        "§0 must name the predicate that judged the three injects, or its 'none of "
        "them is a report ask' is unfalsifiable")
    assert "`empty_turn`" in block, "§0 must name the safeguard whose absence it claims"

    carrier = _section_0_carrier()
    assert len(carrier) == 28, (
        f"the extract answers {len(carrier)} sessions for the §0 window "
        f"(completed_at <= {SECTION_0_ANCHOR}) and §0 measures 28, so either the "
        "artifact or this window predicate has moved and the population below is not "
        "the one the figures were computed over")

    workers_db = paths.PRODUCTION_DATA_ROOT / "workers.db"
    usage_db = paths.PRODUCTION_DATA_ROOT / "usage.db"
    if not (workers_db.is_file() and usage_db.is_file()):
        pytest.skip(f"no live workers.db / usage.db under {paths.PRODUCTION_DATA_ROOT}")

    # The union, carrier first: an id the queue still holds keeps the values §0 was
    # measured on, and the queue's own rows go on top for sessions accrued since.
    sessions: dict[str, str] = {sid: source for sid, (source, _) in carrier.items()}
    stop_reasons: dict[str, object] = {sid: stop for sid, (_, stop) in carrier.items()}
    with sqlite3.connect(f"file:{workers_db}?mode=ro", uri=True) as wc:
        for source, meta in wc.execute(
                "select source, meta_json from runs "
                "where source in ('watch', 'errand')"):
            meta = json.loads(meta or "{}")
            sid = meta.get("session_id")
            if sid:
                sessions.setdefault(sid, source)
                stop_reasons.setdefault(sid, meta.get("stop_reason"))

    queried = list(sessions)
    marks = ",".join("?" * len(queried))
    assert set(carrier) <= set(queried), (
        f"{sorted(set(carrier) - set(queried))[:3]} of §0's carrier sessions are not in "
        "the id list this node queries, so the doc's claims would be checked against a "
        "population that is not the one §0 measured")
    with sqlite3.connect(f"file:{usage_db}?mode=ro", uri=True) as uc:
        rows = uc.execute(
            "select session_id, action, content, safeguard from inner_voice_observations "
            f"where session_id in ({marks})", queried).fetchall()
    assert rows, (
        f"§0 counts reviews over {len(queried)} sessions and usage.db returns none: "
        "the reading is orphaned from the store it cites")

    graded = {sid for sid, _, _, _ in rows}
    ungraded = sorted(set(carrier) - graded)
    assert not ungraded, (
        f"{len(ungraded)} of §0's 28 carrier sessions returned no observation row, so "
        f"their absence claims went ungraded (first: {ungraded[0]}): the sample this node "
        "checked is not the sample the doc published, which is exactly what a pruned "
        "queue plus a store-only population used to hide")
    # The guard above has a firing condition: drop one carrier session out of the
    # graded set, which is what the store does to §0 after the sweep, and the set
    # difference is the failure it reports.
    one_dropped = graded - {sorted(carrier)[0]}
    assert set(carrier) - one_dropped, (
        "the graded-set guard cannot fire: every carrier session survived its own "
        "population being reduced")

    for sid, action, content, safeguard in rows:
        if action == "inject":
            assert not guards.asks_for_report(content or ""), (
                f"a watch/errand review now asks the primary for prose ({(content or '')[:120]!r}); "
                "§0 says the empty-claim rail is clean on these two sources")
        assert safeguard != "empty_turn", (
            "the empty-turn guard has now fired on a watch or errand session; §0 says "
            "no row carries that safeguard")
    assert not [s for s, reason in stop_reasons.items()
                if str(reason) in {"empty", "empty_turn", "thinking_only"}], (
        "a watch or errand run ended empty after all, which is the harm §0 reports "
        "as never happening on these sources")


def test_the_section_0_marks_the_dead_guard_and_states_its_arithmetic():
    """Clause 4: §0 is honest about the zero it cannot claim, and shows its division.

    The two halves are one test because the doc's sin here was making them read
    alike: a guard that is switched off and a guard that never had cause to fire
    both print a zero. So the test reads the switches out of `config.yaml` — flip
    `verify_before_finish` on and this goes red and demands the sentence be
    re-written — and then re-does every division the paragraph states, so a
    numerator that moved daily cannot leave the quotient standing.
    """
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    guards_cfg = cfg["inner_voice"]["turn_guards"]
    assert guards_cfg["verify_before_finish"] is False, (
        "verify_before_finish is ON, so §0's 'it could not have fired anyway' is stale: "
        "re-read the is_code_path zero before treating the doc as wrong")
    assert guards_cfg["empty_turn"] is True, (
        "empty_turn is OFF, so the empty-claim zero is no longer a measurement over a "
        "live guard either, and the contrast §0 draws between its two bullets is gone")

    block = _section_0(DOC.read_text(encoding="utf-8"))
    assert "is_code_path" in block and "verify_before_finish" in block, (
        "§0 must name the guard and the switch, not just wave at a zero")
    assert "coverage gap" in block and "exposure" in block, (
        "§0 must say what its 0 Edit/Write is — exposure, not proof the scope read holds")
    assert "could not have fired" in block, (
        "§0 must say plainly that the guard was off, or the zero reads as a pass")
    assert "per watch session" in block, (
        "the cost figure must name its denominator; an unscored 14.9k cannot be re-derived")

    eqs = re.findall(r"([\d,]{3,})\s*/\s*([\d,]{2,})\s*=\s*([\d,]{3,})", block)
    assert len(eqs) >= 3, f"§0 must show its arithmetic; found {len(eqs)} equations"
    for num, den, quo in eqs:
        n, d, q = (int(x.replace(",", "")) for x in (num, den, quo))
        assert abs(n / d - q) <= 1, (
            f"§0 states {num} / {den} = {quo}, which is {n / d:.1f} — the tokens or the "
            "sessions moved and the published quotient did not")

    n, d, q = (int(x) for x in (401800, 27, 15022))
    assert abs(n / d - q) > 1, (
        "the loop above would accept a stale quotient, so a moved figure could ship")
