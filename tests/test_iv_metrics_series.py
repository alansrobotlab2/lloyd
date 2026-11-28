"""The Inner Voice metrics series (backlog #460): the grader's numbers, persisted.

`scripts/iv_grade.py` could always compute intervention rate, landed rate, miss rate
and the dropped-verdict count. What it could not do is leave them anywhere: as of
2026-09-14 `grep -rln "iv_grade" ~/obsidian/autonomy ~/obsidian/skills` returned
nothing, `~/lloyd/_pipeline/reflection/iv-metrics.jsonl` did not exist, and a live run
for 09-01..09-12 — 847 turns, 9,027 LLM calls, 353 dropped verdicts — evaporated with
the terminal that printed it. So the metric existed and the trend did not, which is why
#458 was written off one hand-run, why the observer's `model: primary` pin has been
"pending a re-run" since the secondary changed on 09-06, and why verdicts that hit
their async deadline and were filed as a silent `noop` have told nobody for a fortnight.

Every test here drives the real thing: a fixture `usage.db`, real copies of
`scripts/iv_grade.py` and `scripts/iv_metrics_record.py`, joined by a real shell pipe,
under a `HOME` aimed at the fixture. Nothing monkeypatches the seam, because the seam
*is* the change — a job whose documented command and executed command are two different
strings is exactly how a scheduled task ends up measuring nothing.

Run:
  .venvs/lloyd/bin/python -m pytest tests/test_iv_metrics_series.py -q
"""

from __future__ import annotations

import ast
import datetime
import hashlib
import importlib.util
import inspect
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

from tests._live_data import require_live_data
from tests.fixture_checkout import copy_app_import_chain  # noqa: E402
from app.paths import production_data_root  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
GRADER = SCRIPTS / "iv_grade.py"
RECORDER = SCRIPTS / "iv_metrics_record.py"
#: The one fan-out a breach announcement goes through (#1145 clause 2). Copied into the
#: fixture repo below, because the recorder resolves it relative to its own `__file__`
#: and a test that cannot reach it would silently test the no-notify fallback.
GUARDIAN = ROOT / "agent-services" / "guardian"
AUTONOMY_DIR = Path.home() / "obsidian" / "autonomy"
#: The loaded skill that tells the nightly how to READ a row. #2654 clause 4 is a claim
#: about this file's prose, and prose that only lives in the vault drifts from the code it
#: describes the moment either side moves — so the sentences are pinned here, the way the
#: task file's 0.05 bound already is.
IV_SKILL = Path.home() / "obsidian" / "skills" / "iv-metrics-series" / "SKILL.md"
#: The task file clause 1 requires. Globbed, not hardcoded, so renaming it does not
#: silently un-pin every test below.
TASK_GLOB = "86-*iv*metrics*.md"

#: The two commands the LIVE guardian fan-out shells out to for the channels someone in the
#: room can experience: `_journal` runs `systemd-cat`, `_desktop` runs `notify-send`
#: (`agent-services/guardian/notify.py:203-217`). One tuple because "no test reaches the
#: machine" is ONE property of this suite. It was not treated as one on 2026-09-20: the
#: clause-5 guard checked only the mutes in the #1145 fixture's own environment, while
#: `_make_repo` — the fixture every *other* test uses — copied the live `notify.py`, and the
#: breaching fixture rows fanned out for real (20 lines into the host journal from 32 PIDs).
#: See `test_the_announcement_tests_reach_neither_systemd_cat_nor_notify_send`.
LIVE_CHANNEL_BINARIES = ("systemd-cat", "notify-send")

#: The variables `_channel_on` (`notify.py:47-65`) reads as the master mute for those two
#: channels. Named once so every fixture environment and the guard test agree on what
#: "closing the door" means.
ROOM_MUTE_VARS = ("LLOYD_JOURNAL_ALERTS", "LLOYD_DESKTOP_ALERTS")


def _room_mutes() -> dict:
    """The variables that keep a fixture's fan-out out of the room.

    `ROOM_MUTE_VARS` are `_channel_on`'s master mutes, read at dispatch time; an empty
    `DBUS_SESSION_BUS_ADDRESS` makes `_desktop` decline at its own pre-flight
    (`notify.py:214`) before it can look for `notify-send`. Every environment this suite
    hands a subprocess includes them, generic `_env` included — the clause-5 guard test
    proves against the LIVE fan-out that these are the variables that close it, and that
    with them unset it is open.
    """
    mutes = {name: "0" for name in ROOM_MUTE_VARS}
    mutes["DBUS_SESSION_BUS_ADDRESS"] = ""
    return mutes


#: The receipt the substituted fan-out appends to. One line per call, so a count of
#: announcements is a count of calls across the process boundary, at the one boundary the
#: recorder uses.
RECEIPT = "IV_TEST_FANOUT_RECEIPT"

#: Written to `agent-services/guardian/notify.py` of EVERY fixture repo this suite builds:
#: `_make_repo` is the only writer and `_fanout_check` builds on it, so the suite has one
#: fan-out and one file that could reach the room. Same constructor keywords and the same
#: `announce(title, body, level=...)` as the real class — pinned against the real signature
#: by `test_the_substitute_fan_out_is_the_real_ones_shape` — except that it records each call
#: to the file named by `$IV_TEST_FANOUT_RECEIPT` instead of putting anything in the room.
#:
#: It is deliberately NOT a copy of `notify.py`. The real `Notifier.announce` writes no file
#: at all — its two room channels ARE `systemd-cat` and `notify-send` — so there is nothing
#: to count, and a fixture that copied the live file was a fixture that alerted the machine
#: about a breach that never happened. `notify.py:56-62` records that accident reaching a gate
#: run on 2026-09-07; this suite repeated it on 2026-09-20 through `_make_repo`.
RECORDING_FANOUT = '''"""Substitute guardian fan-out: records, never notifies."""
import json
import os


class Notifier:
    def __init__(self, *, ledger, state_dir, vault_root, backend_url=None,
                 external=True, voice=True, voice_window=3600.0):
        self.ledger, self.state_dir, self.vault_root = ledger, state_dir, vault_root
        self.backend_url, self.external, self.voice = backend_url, external, voice
        self.voice_window = voice_window

    def announce(self, title, body="", level="info"):
        path = os.environ.get("%s")
        if path:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"title": title, "body": body, "level": level}) + "\\n")
        return {"journal": True, "desktop": True, "voice": False}

    def alert(self, level, title, body="", **kwargs):
        raise AssertionError("a bound breach must never route through alert(): "
                             + title)
''' % RECEIPT

# Loaded by path rather than by putting `scripts/` on sys.path: that directory holds
# 40+ modules, several of which shadow stdlib names, and a shadowed `json` or `re`
# would break unrelated tests at random.
_spec = importlib.util.spec_from_file_location("iv_metrics_record", RECORDER)
iv_metrics_record = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(iv_metrics_record)  # type: ignore[attr-defined]

#: The pipeline exactly as the task file documents it, ending at its last flag.
#: Extracted from the prompt rather than hardcoded here, because what is under test is
#: that the string the runner hands the model is itself runnable.
PIPELINE_RE = re.compile(r"(cd ~/lloyd && python3 scripts/iv_grade\.py .*?--hours \d+)")

# Fixture rows sit on a fixed instant so the window test asserts "1 row, not 2" rather
# than "whatever the clock said when pytest ran". Local-naive, because `created_at` is
# written local-naive (#835) — this is the clock the grader filters on.
NOW_LOCAL = datetime.datetime(2026, 9, 14, 3, 0, 0)
#: How far UTC runs *ahead* of this box's wall clock on the fixture date. The whole of
#: #835 is this number, so it is measured from the fixture instant and the system's own
#: timezone rather than written down: the previous constant said `8 # PDT`, which was
#: wrong twice over — PDT is UTC−7, and a hardcoded value does not move when the
#: fixture does. A naive `datetime` read as local gives the offset in force on that
#: date, so a fixture that crosses a DST change moves with it.
LOCAL_UTC_AHEAD_HOURS = -(
    NOW_LOCAL.astimezone().utcoffset().total_seconds()) / 3600.0

_OBS_COLUMNS = """id, session_id, turn_id, sequence_in_turn, trigger, action,
                  reason, content, related_tool, input_tokens, output_tokens,
                  cache_read, cache_create, latency_ms, model, error, created_at"""


def _iso(moment: datetime.datetime) -> str:
    """The DATABASE column's shape: ISO with a `T`, no offset, sub-second (#835).

    Local-naive, because `inner_voice_observations.created_at` is written local-naive and
    `iv_grade.py`'s `WINDOW_CLAUSE` filters that column as text. Fixture rows are authored
    in this shape and stay in it after #2654 — so does the `--since` bound the nightly
    hands the grader, which is the bound `autonomy/86-*.md` mandates as `date -d` wall
    clock. The *row's* shape is `_zoned` below: since #2654 the recorder stamps a zone into
    every timestamp it appends, so the two shapes are no longer the same thing, and one
    helper named for "the stored shape" was how they got conflated.
    """
    return moment.isoformat(timespec="microseconds")


def _zoned(moment: datetime.datetime) -> str:
    """The ROW's shape since #2654: the same instant, naming this box's own offset."""
    return moment.astimezone().isoformat(timespec="microseconds")


def _local_instant(naive_text: str) -> datetime.datetime:
    """The instant a naive local bound denotes — tagged, never converted.

    `.astimezone()` on a naive parse is the rule #2654's recorder now applies: Python reads
    a naive instance as local time, so the offset is appended and the instant does not
    move. Appending `+00:00` instead is the wrong fix this helper exists to distinguish
    from: it would shift every window by this box's offset and re-create #835.
    """
    return datetime.datetime.fromisoformat(naive_text).astimezone()


def _make_repo(tmp_path: Path) -> Path:
    """A throwaway repo root: copies of both scripts and its own `usage.db`.

    Copied, not symlinked — `iv_grade.py` anchors the database at
    `Path(__file__).resolve().parents[1]`, and a symlink resolves back to the real
    checkout. That would leave clause 4's byte-comparison checking a file the run
    never opened.
    """
    repo = tmp_path / "lloyd"
    (repo / "scripts").mkdir(parents=True)
    for name in ("iv_grade.py", "iv_metrics_record.py"):
        shutil.copy2(SCRIPTS / name, repo / "scripts" / name)
    _copy_app_paths(repo)
    # The announcement reaches the guardian through a path computed from the recorder's
    # own `__file__`, so a fixture repo with no `agent-services/guardian/notify.py` takes
    # the "no notify.py" fallback and every announcement test would pass while proving
    # nothing. The file is therefore there — but it is `RECORDING_FANOUT`, never a copy of
    # the live one. This is the seam that leaked: the generic fixture is used by tests that
    # breach the bound with no announce-specific environment, and the live fan-out is on by
    # default, so a copied `notify.py` alerted the machine for a condition that never
    # happened. `gstate.py` and `policy.py` stay the real files: `announce_breach` reads
    # `policy.AUTOMOD_STATE`, `policy.GUARDIAN_STATE` and `policy.VAULT_ROOT` by name to
    # build the Notifier, and a fixture without them fails the import, which is how a broken
    # fan-out gets reported rather than read as a quiet night.
    guardian = repo / "agent-services" / "guardian"
    guardian.mkdir(parents=True)
    (guardian / "notify.py").write_text(RECORDING_FANOUT, encoding="utf-8")
    for name in ("gstate.py", "policy.py"):
        shutil.copy2(GUARDIAN / name, guardian / name)
    return repo


@pytest.fixture(autouse=True)
def _fixture_repo_owns_its_data(monkeypatch):
    """The copied scripts must resolve their data inside the fixture repo, so the
    suite's own `LLOYD_DATA` is not handed to the children they run as."""
    monkeypatch.delenv("LLOYD_DATA", raising=False)


def _copy_app_paths(repo: Path) -> None:
    """Both scripts resolve their data through `app.paths`; a fixture repo that is
    not the live checkout keeps its data under `<repo>/.lloyd-data` (rule 3)."""
    (repo / "app").mkdir(parents=True, exist_ok=True)
    (repo / "app" / "__init__.py").write_text("")
    # The `app` modules the grader reaches at import time are listed once, in
    # `tests/fixture_checkout.py`, rather than per fixture file — see there for
    # why (#1415, #1656).
    copy_app_import_chain(ROOT, repo)
    # The same failure mode one import later (#1656): `iv_grade.py` reads a
    # session's messages through `app.inner_voice.session_input`, which withholds
    # a session that recorded a fabricated reasoning trace, and that verdict
    # comes from `app.thinking_fidelity`. Both are stdlib-only, so the synthetic
    # checkout can carry the whole chain — and a missing file here is a loud
    # ImportError in every test that pipes the grader, which is the one property
    # that keeps a hand-listed copy set honest.
    (repo / "app" / "inner_voice").mkdir(parents=True, exist_ok=True)
    for rel in ("app/inner_voice/__init__.py",
                "app/inner_voice/session_input.py",
                "app/thinking_fidelity.py"):
        shutil.copy2(ROOT / rel, repo / rel)


def _make_db(repo: Path, rows: list[dict]) -> Path:
    """A fixture `usage.db` carrying the live `inner_voice_observations` schema."""
    db = repo / ".lloyd-data" / "usage.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.execute("""CREATE TABLE inner_voice_observations (
        id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
        turn_id TEXT NOT NULL, sequence_in_turn INTEGER NOT NULL,
        trigger TEXT NOT NULL, action TEXT NOT NULL, reason TEXT, content TEXT,
        related_tool TEXT, input_tokens INTEGER, output_tokens INTEGER,
        cache_read INTEGER, cache_create INTEGER, latency_ms INTEGER,
        model TEXT, error TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
    for i, row in enumerate(rows, start=1):
        conn.execute(
            f"INSERT INTO inner_voice_observations ({_OBS_COLUMNS}) VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (i, row.get("session_id", "s1"), row.get("turn_id", f"t{i}"),
             row.get("sequence_in_turn", i),
             row.get("trigger", "assistant_message"),
             row.get("action", "noop"), row.get("reason", ""), None, None,
             row.get("input_tokens", 1000), row.get("output_tokens", 5),
             row.get("cache_read", 0), 0, row.get("latency_ms", 400),
             row.get("model", "primary"), row.get("error"),
             _iso(row["created_at"])))
    conn.commit()
    conn.close()
    return db


def _env(home: Path) -> dict:
    """A subprocess environment that cannot reach the machine.

    `HOME` alone would be enough for the state paths, which all resolve under it, but the
    room mutes are named explicitly too: #1145 made this the first suite here that runs
    code writing OUTSIDE the repo, and a breaching fixture row is a breach nobody observed.
    `_room_mutes` is the same set the #1145 announcing runs use — one definition, so a
    generic test can't be the one that leaks (that is exactly what happened on 2026-09-20).
    `IV_METRICS_ANNOUNCE` is deliberately NOT set here: the recorder's own mute, and a test
    that carried it would satisfy "the recorder announces" by sending nothing.
    """
    return {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "LLOYD_GUARDIAN_STATE": str(home / ".local/state/lloyd-guardian"),
        "LLOYD_AUTOMOD_STATE": str(home / ".local/state/lloyd-automod"),
        **_room_mutes(),
    }


def _call(*, since: str, repo: Path, out: Path,
          extra: list[str] | None = None,
          env: dict | None = None) -> subprocess.CompletedProcess:
    """Run the documented pipeline: `iv_grade.py --json --since X | iv_metrics_record.py`.

    Two real processes and a real pipe, launched by bash with `HOME` set to the fixture
    root so `cd ~/lloyd` resolves inside the fixture. The deliverable *is* a shell
    pipeline a model will paste, so the test pastes it too.
    """
    script = (f"cd ~/lloyd && python3 scripts/iv_grade.py --json --since '{since}'"
              f" | python3 scripts/iv_metrics_record.py --out '{out}'"
              + "".join(f" {e}" for e in (extra or [])))
    # `env` replaces the fixture environment wholesale. The #1145 tests pass their own
    # because which variables are present IS the clause under test there — see
    # `_announcing_env` against `_env`.
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          check=False, cwd=str(repo.parent),
                          env=env if env is not None else _env(repo.parent))


def _rows_of(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_the_default_out_is_the_path_the_nightly_writes(tmp_path):
    """The recorder with no `--out` lands in `<data root>/_pipeline/reflection/iv-metrics.jsonl`.

    The task file's Step 1 command passes no `--out`, so the default *is* the nightly's
    destination and the item's acceptance names that exact path. `REPO_ROOT` derives
    from the script's own file, not the cwd, so the fixture is a copy of the script in
    a fake repo — which is what pins the derivation rather than re-reading the constant.
    Run without touching the live tree: nothing here writes to `$HOME/lloyd`.
    """
    fake = tmp_path / "repo"
    (fake / "scripts").mkdir(parents=True)
    shutil.copy(RECORDER, fake / "scripts" / "iv_metrics_record.py")
    _copy_app_paths(fake)
    report = json.dumps({"meta": {}, "scope": {"since": "2026-09-12T00:00:00",
                                               "until": "2026-09-13T00:00:00",
                                               "first": None, "last": None},
                         "coverage": {"observations": 1, "turns": 1},
                         "cost": {"llm_calls": 10, "observations_per_llm_call": 0.1,
                                  "tokens": {"in": 1, "out": 1, "total": 2},
                                  "by_trigger": {}, "errors": {}},
                         "prompt_following": {"landed_rate": 1.0, "miss_rate": 0.0}})

    result = subprocess.run(["bash", "-c",
                             f"echo {shlex.quote(report)} | python3 scripts/iv_metrics_record.py"],
                            capture_output=True, text=True, check=False, cwd=str(fake))

    assert result.returncode == 0, (result.returncode, result.stderr)
    written = fake / ".lloyd-data" / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    assert written.exists(), (
        "no --out was passed and the default wrote nowhere near "
        f"{written}; stdout={result.stdout[:160]!r}")
    assert len(_rows_of(written)) == 1


def test_the_alert_reaches_the_autonomy_runner(tmp_path):
    """The seam the round exists on: a breach makes the RUN get flagged, not just exit 2.

    The nightly reaches the recorder through an agent's Bash tool, so the process's
    exit status is a tool result and the task's own exit code is the agent's turn — 0
    whether or not anything was wrong. The one automated consumer that exists is
    `autonomy._detect_silent_failures`, applied to the run's terminal block
    (`app/autonomy.py:2268-2270`), whose patterns include `exit code [1-9]`. So this runs the
    real pipeline three ways — breach / one-night-flagged / healthy — feeds each run's
    actual stdout to that production detector, and requires that only the breach trips
    it. A breach that only moved an exit code nobody reads would pass every other test
    in this file and leave the item's own "something reads it against a bound" false,
    which is why it is asserted here rather than documented.
    """
    sys.path.insert(0, str(ROOT))
    from app.autonomy import _detect_silent_failures

    since = _iso(NOW_LOCAL - datetime.timedelta(hours=26))
    # 10 observations each, one of them carrying an `error`, so dropped/llm_calls is
    # 1/10 = 0.1, over the 0.05 default bound; the breach case adds three prior rows
    # at 0.20 so the median of the window is over it too. `healthy` has no error row.
    scenarios = {
        "breach": ({"error": "timeout after 5.0s"}, [0.20, 0.20, 0.20]),
        "flagged": ({"error": "timeout after 5.0s"}, []),
        "healthy": ({}, []),
    }
    lines = {}
    for label, (error_row, prior_rates) in scenarios.items():
        repo = _make_repo(tmp_path / label)
        rows = [{"created_at": NOW_LOCAL - datetime.timedelta(hours=2), **error_row}]
        rows += [{"created_at": NOW_LOCAL - datetime.timedelta(hours=3)}] * 9
        _make_db(repo, rows)
        out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"
        out.parent.mkdir(parents=True)
        for i, rate in enumerate(prior_rates):
            out.open("a").write(json.dumps({"since": f"p-{i}",
                                            "dropped_rate": rate}) + "\n")

        result = _call(since=since, repo=repo, out=out, extra=["--hours 26"])
        row = _rows_of(out)[-1]
        assert iv_metrics_record.over_bound(row) is bool(row["flagged"]), (
            label, row)
        lines[label] = result.stdout
        if label == "breach":
            assert result.returncode == 2 and row["breach"] is True, result.stdout
        else:
            assert result.returncode == 0, (label, result.stdout, result.stderr)
            assert row["breach"] is False

    assert "exit code 2" in lines["breach"], (
        "the BREACH verdict line must name its own exit code — that literal is the "
        f"only token the runner's prose regex can match; got {lines['breach'][:200]!r}")
    assert _detect_silent_failures(lines["breach"]), (
        "the autonomy runner's own detector does not trip on a BREACH verdict line, "
        "so the alert has no automated surface at all")

    for label in ("flagged", "healthy"):
        assert "exit code" not in lines[label], (label, lines[label][:200])
        assert _detect_silent_failures(lines[label]) == [], (
            f"a {label} night must not trip the failure detector — a nightly that "
            f"cries wolf is how alerts get muted: {lines[label][:160]!r}")
def _numeric(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _zone_bearing(text: str) -> datetime.datetime:
    """Parse `text` and insist it names its own zone (#2654 clause 1).

    `datetime.fromisoformat` parses BOTH shapes without complaint, so "it parses" is not
    the property — a naive value is precisely the row that forces the reader to guess. The
    assert is on `tzinfo`/`utcoffset`, which is what "ends in an offset" means once parsed.
    """
    parsed = datetime.datetime.fromisoformat(text)
    assert parsed.tzinfo is not None and parsed.utcoffset() is not None, (
        f"{text!r} carries no UTC offset: a naive value in a machine-facing payload is "
        f"read as UTC by every later reader, which is the #2654 defect")
    return parsed


def _near_local_now(text: str) -> bool:
    """Is `text` within five minutes of the local wall clock (not the UTC one)?

    #2654 made the row's stamps offset-bearing, so this compares the WALL-CLOCK READING
    the text spells — `replace(tzinfo=None)` after parsing — against this box's naive
    `now()`. Deliberately not an aware subtraction: two aware datetimes subtract by
    *instant*, and the instants agree whether the text says `-07:00` or `+00:00`, so the
    only way to tell "local reading" apart from "the same instant written in UTC" is to
    read the digits. That difference is #835, and it is what this helper's name promises.
    """
    then = _zone_bearing(text)
    drift = abs((datetime.datetime.now() - then.replace(tzinfo=None)).total_seconds())
    return drift < 300


def _task_file() -> Path:
    matches = sorted(AUTONOMY_DIR.glob(TASK_GLOB))
    assert matches, (
        f"clause 1: no IV-metrics task file matching {TASK_GLOB} under "
        "~/obsidian/autonomy/ — the scheduled half of #460 is what makes the "
        "recorder run at all")
    return matches[0]


# ── clause 2: the documented command appends exactly one parsing row ──────────


def test_documented_pipeline_appends_exactly_one_json_object(tmp_path):
    """One run appends exactly one line, and that line parses as a JSON object.

    Acceptance clause 2, verified "by a one-shot manual run against a fixed
    `--since`" — automated: one matching fixture row in, one line out. Two lines
    would double every delta; a pretty-printed object would not parse as JSONL.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [{"created_at": NOW_LOCAL - datetime.timedelta(hours=2)}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"

    result = _call(since=_iso(NOW_LOCAL - datetime.timedelta(hours=26)),
                   repo=repo, out=out, extra=["--hours 26"])

    assert result.returncode == 0, result.stderr
    assert out.exists(), "the series file was not created"
    rows = _rows_of(out)
    assert len(rows) == 1, f"expected exactly 1 appended row, got {len(rows)}"
    # `_rows_of` already json.loads each line, so "is a dict" is a fact about the
    # helper, not the row. What clause 2's one-shot run actually has to produce is a
    # row carrying the grader's numbers — a `{"written": true}` stub would satisfy a
    # type check and leave nothing to trend.
    row = rows[0]
    assert row["llm_calls"] == 1, row
    # The bound the job HANDED in is naive local (`_iso`), and the bound the ROW stores
    # names its zone (#2654) — same text up to the marker, same instant.
    assert row["since"] == _zoned(NOW_LOCAL - datetime.timedelta(hours=26))
    assert _numeric(row["dropped_verdicts"]) and _numeric(row["turns"])


def test_second_run_appends_one_more_row(tmp_path):
    """Two runs leave two rows — the file is appended, never rewritten.

    Clause 2 says each run appends exactly one line. A recorder that rewrote the
    file would leave a plausible single row and destroy the trend, which is the
    only thing #460 exists to create.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [{"created_at": NOW_LOCAL - datetime.timedelta(hours=2)}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    since = _iso(NOW_LOCAL - datetime.timedelta(hours=26))

    first = _call(since=since, repo=repo, out=out, extra=["--hours 26"])
    rows_after_first = _rows_of(out)
    second = _call(since=since, repo=repo, out=out, extra=["--hours 26"])
    rows = _rows_of(out)

    assert first.returncode == 0 and second.returncode == 0, second.stderr
    assert len(rows_after_first) == 1
    assert len(rows) == 2, f"two runs must leave two rows, got {len(rows)}"
    assert [r["llm_calls"] for r in rows] == [1, 1]


# ── clause 3: the fields a delta needs, as numbers ────────────────────────────


def test_row_exposes_the_delta_fields_as_numbers(tmp_path):
    """turns, llm_calls, dropped verdicts, window bounds — end to end.

    Clause 3's list, against a fixture of known content: 2 turns, 2 LLM-call rows,
    one of them dropped at the 12.0 s deadline. The dropped count is *derived from
    `cost.errors`* — the grader buckets it as `error.split(':')[0]`, so the key is
    `timeout after 12.0s` — which is the point: nothing in `app/` reads the error
    column, so this row is the only place the drops ever get counted.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [
        {"created_at": NOW_LOCAL - datetime.timedelta(hours=3),
         "turn_id": "tA", "error": "timeout after 12.0s"},
        {"created_at": NOW_LOCAL - datetime.timedelta(hours=2),
         "turn_id": "tB", "trigger": "result", "action": "noop"},
    ])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"

    result = _call(since=_iso(NOW_LOCAL - datetime.timedelta(hours=26)),
                   repo=repo, out=out, extra=["--hours 26"])

    assert result.returncode == 0, result.stderr
    row = _rows_of(out)[0]
    for key in ("turns", "llm_calls", "dropped_verdicts", "error_total",
                "observations", "window_hours"):
        assert _numeric(row[key]), f"{key} is not numeric: {row[key]!r}"
    assert row["turns"] == 2, row["turns"]
    assert row["llm_calls"] == 2, row["llm_calls"]
    assert row["dropped_verdicts"] == 1, row["dropped_verdicts"]
    assert row["error_total"] == 1, "rows with no error must not count as errors"
    assert row["dropped_rate"] == pytest.approx(0.5)
    assert row["timeout_by_deadline"] == {"timeout after 12.0s": 1}
    # Same bound, zone-named (#2654): the row's `since` is what a later reader parses,
    # and a naive parse is read as UTC.
    assert row["since"] == _zoned(NOW_LOCAL - datetime.timedelta(hours=26))
    assert row["landed_rate"] is None, "no inject in the fixture to score"
    assert row["miss_rate"] is None, "no session transcript to compare"
    assert row["models"] == ["primary"], "model names come from cost['models']"


def test_until_is_stamped_from_the_local_clock():
    """`until` bounds the rows, so it must be on the clock the rows are stored on —
    and since #2654 it must also SAY which clock that is.

    Clause 3 of #460 names the window bounds and clause 6 forbids the UTC skew from
    silently moving them. `datetime.utcnow()` in the recorder would put `until` the whole
    offset ahead of the newest row it claims to bound — invisible in the row, and exactly
    what #835 is. Asserted against the live clock rather than a pinned one, because the
    defect is which clock, not what time.

    #2654 rewrote the two asserts instead of deleting them, because the naive comparison
    they made no longer exists: subtracting an offset-bearing `until` from a naive
    `datetime.now()` raises TypeError, and subtracting it from an aware one yields ~0 for
    ANY correct-instant stamp, so an aware-vs-aware drift cannot tell a local reading from
    a UTC one. The three asserts below therefore pin the three things that are now
    separately checkable, and each one fails on a different wrong fix:

      * `_zone_bearing` — no marker at all (the #2654 defect) fails here;
      * `_near_local_now` — the wall-clock DIGITS are local. A stamp converted to UTC has
        the right instant and the wrong digits, and fails by the offset;
      * `utcoffset() == the local offset` — local digits tagged `+00:00`, the other wrong
        fix, has the right digits and the wrong instant, and fails here;
      * the instant drift — the same `+00:00` mistake, seen from the other side: the
        stamped instant would sit the offset away from the run's own instant.

    The expected digit gap is measured from the live clock rather than from
    `LOCAL_UTC_AHEAD_HOURS`, which is the OFFSET ON THE FIXTURE DATE (2026-09-14): the two
    differ across a DST boundary, and `until` is a stamp of today, so this property belongs
    to whichever zone this box is in right now.
    """
    until = iv_metrics_record._local_now_text()
    stamp = _zone_bearing(until)
    local_offset = datetime.datetime.now().astimezone().utcoffset()
    assert stamp.utcoffset() == local_offset, (
        f"until={until} names a zone other than this box's local one ({local_offset}) — "
        f"#835 keeps `until` on the clock `created_at` is written on, so #2654 only added "
        f"the marker; converting to UTC or stamping `+00:00` moves the bound the row "
        f"claims to state")
    assert _near_local_now(until), f"until={until} is not local wall clock"
    # The local clock runs this many seconds AHEAD of the UTC reading of the same instant
    # — negative behind it, the same sign convention as `LOCAL_UTC_AHEAD_HOURS` above, but
    # measured from the live offset rather than the fixture's.
    local_ahead_s = -local_offset.total_seconds()
    digits_gap = (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
                  - stamp.replace(tzinfo=None)).total_seconds()
    assert abs(digits_gap - local_ahead_s) < 300, (
        f"until={until} reads {digits_gap/3600:.2f} h from the UTC digits; this box's "
        f"clock is {local_ahead_s/3600:.2f} h from them, so the digits say a stamp in the "
        f"wrong clock — a `utcnow()` `until` sits the offset ahead of the newest row it "
        f"bounds, which is #835")
    instant_drift = abs((datetime.datetime.now(datetime.timezone.utc)
                         - stamp).total_seconds())
    assert instant_drift < 300, (
        f"until={until} denotes an instant {instant_drift:.0f} s from the run's own — "
        f"a local wall-clock reading tagged `+00:00` parses to exactly this, and the "
        f"marker must name the zone the digits are already in")


# ── #2654: every timestamp in the row names its own zone ─────────────────────


def test_every_row_timestamp_names_its_own_zone(tmp_path):
    """#2654 clause 1, across the real pipe: naive bounds in, zone-bearing row out.

    The fixture hands the grader a naive local `--since` (`_iso`, the shape the nightly's
    `date -d '26 hours ago'` produces) and the database's `created_at` is naive local too,
    so `scope.since`, `first` and `last` all reach the recorder naive and `until` is
    stamped by the recorder itself. All five fields then have to come back out of the
    appended line parsing through `datetime.fromisoformat` to an AWARE datetime.

    The assert is on awareness, not on parsability: `fromisoformat` parses both shapes
    without complaint, and `recorded_at` already passed a parsability check before the
    fix, which is exactly how the row could state `08:00:38+00:00` and `01:00:38` for one
    instant and still look well-formed to every reader that had been written.

    Driving the documented pipeline rather than `_row` is deliberate: the line on disk is
    what every later reader parses, and `json.dumps`/`json.loads` is the one transformation
    a `datetime` object never survives — the recorder stores text, so text is what has to
    carry the zone.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [{"created_at": NOW_LOCAL - datetime.timedelta(hours=2)}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"

    result = _call(since=_iso(NOW_LOCAL - datetime.timedelta(hours=26)),
                   repo=repo, out=out, extra=["--hours 26", "--no-outcome-score"])

    assert result.returncode == 0, result.stderr
    row = _rows_of(out)[0]
    for field in ("recorded_at", "since", "until", "first", "last"):
        value = row[field]
        assert isinstance(value, str), f"{field}={value!r} is not timestamp text"
        parsed = datetime.datetime.fromisoformat(value)
        assert parsed.tzinfo is not None and parsed.utcoffset() is not None, (
            f"{field}={value!r} parses naive: the row states an instant in a clock only "
            f"the writer knows, and every later reader guesses (#2654)")


def test_naming_the_zone_never_moves_the_instant(tmp_path):
    """#2654 clause 2: the marker is the only thing that changed.

    Three readings of the same row, none of which the old pins could express:

      * `since` denotes the same instant as the naive bound that was handed in, and its
        TEXT is that bound plus a suffix — so the window the job asked for is the window
        the row records, to the second;
      * `first`/`last` are still the data's own ends (the fixture row's `created_at`,
        tagged), not ends re-derived in another clock;
      * `until` is simultaneously the local wall clock (its digits) and the run's real
        instant (its offset), which is the pair #835 and #2654 disagree about in
        opposite directions.

    A `+00:00` stamp on the local digits passes the old "is it local?" test and fails the
    instant assert here; a wholesale UTC conversion passes the instant check and fails the
    digits check. Neither wrong fix survives both.
    """
    repo = _make_repo(tmp_path)
    created = NOW_LOCAL - datetime.timedelta(hours=2)
    _make_db(repo, [{"created_at": created}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    bound = _iso(NOW_LOCAL - datetime.timedelta(hours=26))

    result = _call(since=bound, repo=repo, out=out,
                   extra=["--hours 26", "--no-outcome-score"])
    assert result.returncode == 0, result.stderr
    row = _rows_of(out)[0]

    assert row["since"].startswith(bound), (
        f"the bound {bound!r} came back as {row['since']!r}: only an offset may be "
        f"appended, or the window in the row stops being the window that was asked for")
    assert datetime.datetime.fromisoformat(row["since"]) == _local_instant(bound), (
        f"since={row['since']!r} is not the instant {bound} denotes on this box")
    for field, naive in (("first", _iso(created)), ("last", _iso(created))):
        assert datetime.datetime.fromisoformat(row[field]) == _local_instant(naive), (
            f"{field}={row[field]!r} is not {naive} on this box's local clock — "
            f"`created_at` is local-naive, so tagging it `+00:00` would move every "
            f"window in the series by the offset and re-break #835")

    until = _zone_bearing(row["until"])
    local_offset = datetime.datetime.now().astimezone().utcoffset()
    assert until.utcoffset() == local_offset, row["until"]
    assert abs((datetime.datetime.now()
                - until.replace(tzinfo=None)).total_seconds()) < 300, (
        f"until={row['until']!r} does not read as this box's wall clock: the digits are "
        f"the local half of #835 and converting them moved the bound 7 hours off the "
        f"newest row it claims to bound")
    assert abs((datetime.datetime.now(datetime.timezone.utc)
                - until).total_seconds()) < 300, (
        f"until={row['until']!r} denotes an instant away from the run's own — that is "
        f"what stamping local digits `+00:00` does")


def test_name_the_zone_only_ever_appends():
    """The helper's whole contract, pinned directly (#2654 clause 2).

    `_name_the_zone` is called on values the recorder does not control: the `--since`
    string a model typed, `created_at` text from the database, and a `None` for a window
    that matched no rows. Each has to come back as data rather than as a traceback, and
    the only legal change to a parseable naive value is a suffix.
    """
    naive_local = "2026-09-29T01:00:00"
    tagged = iv_metrics_record._name_the_zone(naive_local)
    assert tagged.startswith(naive_local), (
        f"{naive_local!r} came back {tagged!r} — the digits moved, so the window moved")
    assert _zone_bearing(tagged) == _local_instant(naive_local), tagged

    micro = "2026-10-13T01:00:38.615062"
    assert iv_metrics_record._name_the_zone(micro).startswith(micro), (
        "sub-second precision must survive the tag, or `until` loses the digits it had")

    # Four pass-throughs: a window with no rows has no `first`/`last`; an
    # already-offset-bearing value is already zone-bearing, and re-stamping it would be a
    # conversion of an instant the recorder was not asked to move; a value fromisoformat
    # cannot read is stored verbatim exactly as it was pre-#2654, so an unexpected grader
    # shape still lands as data instead of killing the nightly; and a bare date has no time
    # of day for an offset to describe.
    assert iv_metrics_record._name_the_zone(None) is None
    already = "2026-09-29T01:00:00+02:00"
    assert iv_metrics_record._name_the_zone(already) == already
    assert iv_metrics_record._name_the_zone("yesterday") == "yesterday"
    # The bare date is the case the review rung caught on 2026-10-13, and it is not a
    # harmless miss: tagging it produces `2026-09-29-07:00`, which Python 3.11+
    # `fromisoformat` reads back as NAIVE 07:00 — the marker invents an hour, and the result
    # is not even zone-bearing, so clause 1 would be satisfied by a value that is a lie.
    # Measured in this tree: `fromisoformat("2026-09-29" + "-07:00")` is
    # `datetime(2026, 9, 29, 7, 0)` with `tzinfo=None`.
    for date_only in ("2026-09-29", "20260929"):
        assert iv_metrics_record._name_the_zone(date_only) == date_only, (
            f"{date_only!r} has no time of day, so naming a zone on it fabricates one")
        reparse = datetime.datetime.fromisoformat(
            iv_metrics_record._name_the_zone(date_only))
        assert reparse == datetime.datetime.fromisoformat(date_only), (
            f"tagging {date_only!r} changed what it means: {reparse!r}")


#: Stand-in for `iv_outcome_score.py`, written into a fixture repo by the test below and
#: never shipped. It echoes its own argv because that is the only way a test can see the
#: bound the CHILD was handed: the real scorer filters `created_at >= ?` as TEXT against the
#: local-naive column, so the child's bound must stay naive while the row's copy is stamped.
_STUB_SCORER = '''"""Stub of iv_outcome_score.py: records its argv, answers with an empty week."""
import json
import pathlib
import sys

pathlib.Path(__file__).with_name("child-argv.txt").write_text(
    "\\x00".join(sys.argv[1:]), encoding="utf-8")
print(json.dumps({"label": "stub-week", "verdict": "ok", "windows": {}}))
'''


def _recorder_from(repo: Path, tag: str):
    """Load a *copy* of the recorder so `__file__`-relative paths are the fixture's."""
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy(RECORDER, repo / "scripts" / "iv_metrics_record.py")
    _copy_app_paths(repo)
    spec = importlib.util.spec_from_file_location(
        f"iv_metrics_record_{tag}", repo / "scripts" / "iv_metrics_record.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_stored_outcome_score_bound_names_its_zone_too(tmp_path):
    """The weekly bound echoed into the row is a timestamp in the row (#2654's acceptance).

    `weekly_outcome_score` hands its CHILD the naive local bound and stores a copy of it.
    Both halves are pinned, because they owe different things and only one of them fails
    loudly:

    * the stored copy is what a later reader parses, so it carries the marker;
    * the child's `--since` must stay naive, because `iv_outcome_score.py` filters
      `created_at >= ?` as TEXT on a local-naive column — pass it `2026-10-06T03:00:00-07:00`
      and every `created_at` sorts *below* that string, the window comes back empty, and the
      week reads as "nothing to score" instead of as an error. That is the silent direction,
      so the argv is asserted, not just the field.

    The success branch is the nightly's normal path; the error branch (no scorer beside a
    copied recorder) is asserted too, because a failed week is recorded rather than invented
    and must be recorded in the same shape as a real one.
    """
    scored = _recorder_from(tmp_path / "with-scorer", "with_scorer")
    scored_dir = Path(scored.__file__).resolve().parent
    (scored_dir / "iv_outcome_score.py").write_text(_STUB_SCORER, encoding="utf-8")

    week = scored.weekly_outcome_score()

    assert week.get("label") == "stub-week", (
        f"the stub scorer should have answered; a failure here means the child was never "
        f"run and the success branch is unpinned: {week}")
    stored = _zone_bearing(week["since"])
    argv = Path(scored.__file__).with_name("child-argv.txt").read_text(
        encoding="utf-8").split("\x00")
    handed = argv[argv.index("--since") + 1]
    assert ":" in handed and datetime.datetime.fromisoformat(handed).tzinfo is None, (
        f"the child scorer was handed {handed!r}: it filters created_at as TEXT, so a "
        f"marker on THAT bound silently empties the scored week instead of erroring")
    assert stored == _local_instant(handed), (
        f"the row says {week['since']!r} but the child was handed {handed!r} — same bound, "
        f"same instant, only the row names its zone")

    bare = _recorder_from(tmp_path / "no-scorer", "no_scorer")
    bare_week = bare.weekly_outcome_score()
    assert "error" in bare_week, (
        "the fixture repo has no iv_outcome_score.py, so this must be the recorded "
        f"failure branch the nightly actually takes: {bare_week}")
    _zone_bearing(bare_week["since"])


@pytest.mark.parametrize("bound", [None, "all time", "", "   "],
                         ids=["null", "all-time-text", "empty", "blank"])
def test_a_windowless_report_is_refused_before_any_zone_reformatting(tmp_path, bound):
    """#2654 clause 3: adding zone parsing must not disturb the refusal that came first.

    The recorder has always refused a report with no window bound — an all-time row would
    sit in the series beside nightly rows and make every delta meaningless — and #2654
    added a parsing pass over exactly the fields that bound lives in. The hazard is the
    refactor that moves the parsing up, or replaces `str(since or "")` with
    `_name_the_zone(since)` and then `fromisoformat(...)`: on `None` that is a TypeError,
    so the nightly would report exit 1 with a traceback where it used to report exit 3 with
    a sentence, and a future reader of the run record cannot tell "the job forgot
    `--since`" from "the recorder is broken".

    Every fixture report here also carries unparseable `first`/`last` text, so a pass that
    reformatted before refusing would have to notice the junk first; the legal outcomes are
    exit 3, no line written, and a stderr sentence naming the missing bound.
    """
    fake = tmp_path / "repo"
    (fake / "scripts").mkdir(parents=True)
    shutil.copy(RECORDER, fake / "scripts" / "iv_metrics_record.py")
    _copy_app_paths(fake)
    out = tmp_path / "series.jsonl"
    report = {"scope": {"session": "all", "since": bound,
                        "first": "not a timestamp", "last": "also not one"},
              "cost": {"observations": 4, "turns": 2, "llm_calls": 4, "errors": {}}}

    result = subprocess.run(
        ["bash", "-c", f"echo {shlex.quote(json.dumps(report))}"
                       f" | python3 scripts/iv_metrics_record.py --out '{out}'"],
        capture_output=True, text=True, check=False, cwd=str(fake))

    assert result.returncode == iv_metrics_record.EXIT_NO_INPUT, (
        f"since={bound!r} → exit {result.returncode}, stderr={result.stderr[:200]!r}: "
        f"a missing bound must still be the recorder's own refusal (exit "
        f"{iv_metrics_record.EXIT_NO_INPUT}), not a crash")
    assert "Traceback" not in result.stderr, result.stderr[:400]
    assert "no window bound" in result.stderr, result.stderr[:200]
    assert not out.exists(), (
        f"a windowless report appended a row to {out}: the row's rate would sit in the "
        f"series with no window to attribute it to")


def test_the_skill_describes_every_row_timestamp_as_zone_bearing():
    """#2654 clause 4: the loaded skill stated the mixed shape as the contract.

    `skills/iv-metrics-series/SKILL.md` is what the nightly reads to know how to interpret
    a row, and until #2654 it told the runner the window fields were "`T`-separated ISO
    with no offset" and that `recorded_at` was "the one UTC timestamp in the row". A
    code-only fix would have left that paragraph false in the one place the job is
    instructed to obey, and a false clock rule in a skill is worse than none: the runner
    follows it and gets the #1656 comparison wrong.

    Pinned four ways, because clause 4 is a claim about prose and prose pins on sentences:
    the two false sentences are gone, the zone-bearing rule and its worked offset are
    present, the recipe still parses rather than string-sorts, `date -u` and SQLite
    `datetime('now')` are still banned for `--since`, the field the #1656 bound is compared
    against is still named as `since` and not `recorded_at` (#1771's landed substance, which
    #2654 does not touch), and the stated shape is checked against the row `_row` actually
    builds — so this node reddens if either side of the mixed surface moves alone, which is
    the failure mode of a contract kept in two trees.

    Reading a vault file from a test is deliberate, not an oversight of this repo's
    boundary: it is how the 26-hour bound is already pinned in this very file
    (`test_the_recorder_states_the_26_hour_bound_the_task_file_prints_it` asserts on
    `~/obsidian/autonomy/`'s task text for the same reason), because the skill is a *loaded*
    instruction — the half of the surface that lives outside git has no other witness. The
    paragraph itself is landed through `automod_vault_land`, which validates it against the
    real skill loader and commits a revertable sha on the vault's main.
    """
    assert IV_SKILL.is_file(), f"{IV_SKILL} is missing — the nightly's own instructions"
    text = IV_SKILL.read_text(encoding="utf-8")

    for gone in ("with no offset", "the one UTC timestamp in the row"):
        assert gone not in text, (
            f"the skill still says {gone!r}, which is the #2654 defect written down as an "
            f"instruction")

    assert "Every timestamp in the row names its own zone" in text, (
        "the skill never states the new shape")
    assert "-07:00" in text, "the worked pair that makes the rule checkable is missing"
    assert "fromisoformat" in text, (
        "the #1656 recipe must parse the two shapes it now compares, not string-sort them")
    assert "date -u" in text and "datetime('now')" in text, (
        "#2654 keeps the window bound local, so the ban on authoring it in UTC has to "
        "stay in the skill that the nightly reads")
    assert "Compare the field named `since`, not `recorded_at`" in text, (
        "clause 4 requires the skill to keep naming `since` as the compared field")
    assert re.search(r"""get\(["']since["']\)""", text), (
        "the skill's own snippet must still read the `since` field")

    # The prose and the code have to be the same claim. `_row` builds a row from a report
    # whose window stamps arrive naive local, exactly as `iv_grade.py` emits them; every
    # timestamp that row carries must be the shape the paragraph above describes. So a
    # vault-only edit that re-softened the sentence cannot pass quietly, and neither can a
    # code-only revert of the tag while the skill still promises a marker.
    row = _row_1874(_REPORT_1874)
    for field in ("recorded_at", "since", "until", "first", "last"):
        _zone_bearing(row[field])
    assert "Every timestamp in the row names its own zone" in text, (
        "the skill's stated shape and the recorder's emitted shape are checked together; "
        "if this fires, one half of the mixed surface moved alone")


def test_row_carries_rates_as_numbers_when_the_grader_scored_something():
    """`landed_rate` and `miss_rate` reach the row as numbers, not prose.

    The end-to-end fixtures above leave both null (nothing to score), which is the
    honest value — but a field that is only ever null in tests is not a field
    anyone can take a delta of. This drives `_row` with a report shaped as
    `iv_grade.py:289-300` emits it (`_cost` at `:221-260`): `cost.errors` holds two
    deadline buckets plus one `http_error` and no `no reason` key, because the
    counter at `:257-259` only buckets rows whose `error` is truthy. The fixture
    matches that, and the asserts below spell out what each field must then be:
    `dropped_verdicts` and `error_total` are both 353 — every key in the map is a
    dropped call — while `timeout_by_deadline` keeps only the two `timeout` keys,
    excluding `http_error`.
    """
    report = {
        "scope": {"session": "all", "since": "2026-09-13T01:00:00",
                  "first": "2026-09-13T01:04:11", "last": "2026-09-14T02:59:02"},
        "cost": {"observations": 7000, "turns": 847, "llm_calls": 9027,
                 "input_tokens_per_turn": 81000, "observer_ms_per_turn": 412,
                 "models": {"primary": 9027},
                 "errors": {"timeout after 12.0s": 234,
                            "timeout after 5.0s": 118, "http_error": 1}},
        "precision_proxy": {"landed_rate": 0.955, "stranded": 3},
        "recall_proxy": {"miss_rate": 0.0,
                         "terminal_noops_with_a_following_user_message": 6400},
    }

    # `RULED_BOUND`, not a retired number: 353/9027 is the measured baseline, and the
    # assert on `flagged` below only means something while the baseline is compared
    # against the bound that is actually in force.
    row = iv_metrics_record._row(report, window_hours=26.0, threshold=RULED_BOUND,
                                threshold_source="default", window_rows=7)

    assert row["landed_rate"] == pytest.approx(0.955)
    assert row["miss_rate"] == pytest.approx(0.0)
    assert row["llm_calls"] == 9027
    assert row["dropped_verdicts"] == 353, row["dropped_verdicts"]
    assert row["error_total"] == 353
    assert row["dropped_rate"] == pytest.approx(0.0391, abs=1e-4)
    assert row["timeout_by_deadline"] == {"timeout after 12.0s": 234,
                                          "timeout after 5.0s": 118}
    assert row["flagged"] is False
    assert row["window_hours"] == 26.0
    assert row["models"] == ["primary"]


def test_window_hours_is_recorded_so_a_wrong_flag_is_visible(tmp_path):
    """`window_hours` is metadata; a wrong one cannot masquerade as a real change.

    The recorder cannot re-derive the span from the grader's output — the grader
    reports the bound it was handed, not the hours it covered. Storing the requested
    span beside `since`/`until` is what lets a reader notice a row gathered with the
    wrong flag instead of reading it as a regression.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [{"created_at": NOW_LOCAL - datetime.timedelta(hours=2)}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    since = _iso(NOW_LOCAL - datetime.timedelta(hours=26))

    assert _call(since=since, repo=repo, out=out,
                 extra=["--hours 13"]).returncode == 0
    assert _call(since=since, repo=repo, out=out,
                 extra=["--hours 26"]).returncode == 0
    rows = _rows_of(out)
    assert [r["window_hours"] for r in rows] == [13.0, 26.0]
    assert rows[0]["llm_calls"] == rows[1]["llm_calls"] == 1


# ── clause 4: usage.db is untouched ──────────────────────────────────────────


def test_run_leaves_usage_db_byte_untouched(tmp_path):
    """Same bytes, same mtime, same `sqlite_master` — the read-only contract holds.

    Clause 4. `scripts/iv_grade.py:1-6` documents that nothing in the chat path may
    depend on it and opens it `mode=ro`; the reason the series is a JSONL file and
    not a new column is that a scheduled job with nobody watching must not be able
    to write the table the live observer is writing. This checks the three things a
    writer would change: content, mtime, and schema.
    """
    repo = _make_repo(tmp_path)
    db = _make_db(repo, [{"created_at": NOW_LOCAL - datetime.timedelta(hours=2)}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"

    def _schema_fingerprint() -> str:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return hashlib.sha256("".join(
                str(r) for r in conn.execute(
                    "SELECT type,name,sql FROM sqlite_master ORDER BY name")
                .fetchall()).encode()).hexdigest()
        finally:
            conn.close()

    before_bytes = hashlib.sha256(db.read_bytes()).hexdigest()
    before_mtime = db.stat().st_mtime_ns
    before_schema = _schema_fingerprint()

    assert _call(since=_iso(NOW_LOCAL - datetime.timedelta(hours=26)),
                 repo=repo, out=out, extra=["--hours 26"]).returncode == 0

    assert hashlib.sha256(db.read_bytes()).hexdigest() == before_bytes
    assert db.stat().st_mtime_ns == before_mtime
    assert _schema_fingerprint() == before_schema
    assert not (db.parent / "usage.db-wal").exists(), "a WAL sidecar means a write happened"
    assert not (db.parent / "usage.db-shm").exists()


def test_the_recorder_itself_opens_no_database():
    """The append half has no sqlite in it, and its output path is a flag.

    Clause 4 says the job writes nothing to `usage.db`. The grader is allowed to read
    it; the recorder is the half that runs nightly unattended, so it is held to the
    stricter rule — no sqlite import, no database path anywhere in its code.
    """
    code = re.sub(r'"""[\s\S]*?"""|#[^\n]*', "", RECORDER.read_text())
    assert "import sqlite3" not in code
    assert "usage.db" not in code, "the recorder must not name the database at all"
    # Against the stripped `code`, not the raw file: the docstring above discusses
    # `--out` in prose, so a raw read would still pass with the flag deleted.
    assert '"--out"' in code, (
        "the destination must be a flag with a default, not a hardcoded write path")
    assert "add_argument(\"--out\"" in code or "add_argument('--out'" in code, (
        "--out must be the argparse destination flag")


# ── clause 5: a stated threshold, compared over fields ────────────────────────


def test_breach_exits_2_when_the_recent_median_is_over_the_bound(tmp_path):
    """A sustained breach is an exit code, computed from JSONL fields.

    Clause 5: "flag the row when the last N rows exceed it, with the comparison
    expressed over JSONL fields rather than prose". Four prior rows at 0.20 plus
    this run's 1.0: median 0.20 > the 0.05 bound, so exit 2. Exit status rather than a
    sentence because the autonomy runner consumes exit codes reliably —
    `scripts/skill_verdicts.py:633` and `validate_handoff.main`'s usage branch (its
    `return 2` before any file is opened) use 2 for a
    refusal for the same reason, and `_detect_silent_failures` (`app/autonomy.py:27-33`) only catches
    prose it has been told to look for.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [{"created_at": NOW_LOCAL - datetime.timedelta(hours=2),
                     "error": "timeout after 12.0s"}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    out.parent.mkdir(parents=True)
    for i in range(4):
        out.open("a").write(json.dumps({"since": f"prior-{i}",
                                        "dropped_rate": 0.20}) + "\n")

    result = _call(since=_iso(NOW_LOCAL - datetime.timedelta(hours=26)),
                   repo=repo, out=out, extra=["--hours 26"])

    assert result.returncode == 2, (result.returncode, result.stdout, result.stderr)
    row = _rows_of(out)[-1]
    assert row["dropped_rate"] == pytest.approx(1.0)
    assert row["flagged"] is True and row["breach"] is True
    assert row["threshold"] == pytest.approx(iv_metrics_record.DEFAULT_THRESHOLD)
    assert "BREACH" in result.stderr


def test_a_lone_spike_does_not_breach_and_a_healthy_row_stops_one(tmp_path):
    """Both directions of the median, since the median is the whole design choice.

    One spiked row among six healthy ones must not breach (a nightly report on
    single-night noise is a report nobody reads), and a healthy row must be able to
    stop an ongoing breach — under "every row over the bound" it never could, and the
    alert would fire forever after one bad night.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [{"created_at": NOW_LOCAL - datetime.timedelta(hours=2),
                     "error": "timeout after 5.0s"}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    out.parent.mkdir(parents=True)
    since = _iso(NOW_LOCAL - datetime.timedelta(hours=26))

    # This run breaches (1.0 of 1 calls). Priors: one at 0.2 and four healthy, so
    # the median over [0.0,0.0,0.0,0.0,0.2] + [1.0] is 0.0 and the healthy majority
    # clears it — impossible under "every row over the bound".
    out.open("a").write(json.dumps({"since": "b", "dropped_rate": 0.2}) + "\n")
    for _ in range(4):
        out.open("a").write(json.dumps({"since": "h", "dropped_rate": 0.0}) + "\n")
    stopped = _call(since=since, repo=repo, out=out,
                    extra=["--hours 26", "--window-rows 5"])
    assert stopped.returncode == 0, (stopped.stdout, stopped.stderr)
    last = _rows_of(out)[-1]
    assert last["flagged"] is True and last["breach"] is False

    # The lone spike: six healthy priors, this run breaches, window 7 -> median 0.
    out.unlink()
    for _ in range(6):
        out.open("a").write(json.dumps({"since": "h", "dropped_rate": 0.0}) + "\n")
    spike = _call(since=since, repo=repo, out=out,
                  extra=["--hours 26", "--window-rows 7"])
    assert spike.returncode == 0, (spike.stdout, spike.stderr)
    assert _rows_of(out)[-1]["breach"] is False


def test_malformed_prior_rows_are_counted_not_read_as_healthy(tmp_path):
    """A truncated tail is reported, not mistaken for an absence of problems.

    The file is appended by a job that can be killed mid-write. If a non-parsing line
    simply vanished from the denominator, a series quietly rotting would report "no
    breach" — the same shape as this repo's other guards that read a missing input
    and still hand back a verdict.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [{"created_at": NOW_LOCAL - datetime.timedelta(hours=2)}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    out.parent.mkdir(parents=True)
    out.write_text('{"dropped_rate": 0.02}\n{"dropped_rate": 0.02}\n{"dropped_ra\n')

    result = _call(since=_iso(NOW_LOCAL - datetime.timedelta(hours=26)),
                   repo=repo, out=out, extra=["--hours 26"])

    assert result.returncode == 0, result.stderr
    assert json.loads(out.read_text().splitlines()[-1])["malformed_prior_rows"] == 1
    assert "WARNING 1 unreadable prior row" in result.stdout
    assert "BREACH" not in result.stderr


def test_recorder_refuses_a_report_with_no_window_bound(tmp_path):
    """A windowless run is refused rather than stored as a comparable row.

    `iv_grade.py --json` with no `--since` reports scope "all time", whose
    `dropped_rate` would sit in the series beside nightly rows and make every delta
    meaningless. Exit 3 and no append: the failure has to be louder than a healthy
    row would be.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [{"created_at": NOW_LOCAL - datetime.timedelta(hours=2)}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    grader = subprocess.run(
        [sys.executable, str(repo / "scripts" / "iv_grade.py"), "--json"],
        cwd=str(repo), capture_output=True, text=True, check=False)
    assert grader.returncode == 0, grader.stderr

    result = subprocess.run(
        [sys.executable, str(repo / "scripts" / "iv_metrics_record.py"),
         "--out", str(out)],
        input=grader.stdout, cwd=str(repo), capture_output=True, text=True,
        check=False)

    assert result.returncode == 3, (result.stdout, result.stderr)
    assert not out.exists(), "a windowless report must not create a series row"


# ── clause 6: the window bound cannot drop the newest hours (#835) ────────────


def test_local_naive_bound_keeps_the_newest_row_and_drops_the_old_one(tmp_path):
    """A 26-hour local bound selects by time: the 20-hour row is in, the 30's out.

    Clause 6 asks for a fixed window's `llm_calls` "computed both ways within the
    offset"; this is the honest way and the sibling below is the dishonest one. Both
    fixture rows cost an LLM call and are otherwise identical, so `llm_calls == 1`
    can only be true if the boundary was compared correctly — a bound that let
    everything through reads 2, and one that silently dropped part of the window
    reads 0.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [
        {"created_at": NOW_LOCAL - datetime.timedelta(hours=20), "turn_id": "new"},
        {"created_at": NOW_LOCAL - datetime.timedelta(hours=30), "turn_id": "old"},
    ])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"

    assert _call(since=_iso(NOW_LOCAL - datetime.timedelta(hours=26)),
                 repo=repo, out=out, extra=["--hours 26"]).returncode == 0

    row = _rows_of(out)[0]
    assert row["llm_calls"] == 1, (
        "a 26-hour window over local-naive rows must select only the 20-hour-old "
        f"row; got llm_calls={row['llm_calls']}")
    assert row["turns"] == 1


def test_a_utc_authored_bound_on_the_same_rows_would_have_measured_nothing(tmp_path):
    """The #835 defect reproduced on the same fixture, as the counterfactual.

    A bound authored in UTC is `utcnow - 26h` written as a naive string. Since UTC
    runs `LOCAL_UTC_AHEAD_HOURS` ahead of this box, that string reads
    `NOW_LOCAL - (26 - offset)` hours in local terms — *later* than the honest bound
    by the whole offset. Here it lands past both stored rows, so the honest count is
    0 and the run must fail loudly rather than record a clean-looking night.

    Pinned so nobody "simplifies" the task file's bound to `date -u` and quietly
    empties the series: the recorder stores whatever bound it is handed, so the bound
    the job passes is the only defence that exists.

    The offset is measured, not asserted as 7 or 8 — the first version hardcoded 8 and
    was wrong about this box (UTC−7), and the test still passed because the counterfactual
    survives at either value. What makes that a real pin is the precondition below: the
    geometry only discriminates while the dishonest bound lands *after* the newest stored
    row, so rather than pass vacuously on a box with a small offset, the test says so.
    """
    # Newest fixture row is NOW_LOCAL-20h; the dishonest bound is NOW_LOCAL-(26-offset)h,
    # which passes it only once 26-offset > 20, i.e. offset > 6 h. At or below 6 the two
    # bounds select the same rows and this test can no longer tell them apart — a fixture
    # or timezone move into that regime must fail here rather than quietly go green.
    assert LOCAL_UTC_AHEAD_HOURS > 6, (
        f"this box is only {LOCAL_UTC_AHEAD_HOURS} h behind UTC, so a `date -u` bound "
        "and the honest bound select the same rows and this test can't distinguish "
        "them — widen the fixture window past `26 + offset` hours rather than deleting "
        "the test")

    repo = _make_repo(tmp_path)
    _make_db(repo, [
        {"created_at": NOW_LOCAL - datetime.timedelta(hours=20), "turn_id": "new"},
        {"created_at": NOW_LOCAL - datetime.timedelta(hours=30), "turn_id": "old"},
    ])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    honest = NOW_LOCAL - datetime.timedelta(hours=26)
    utc_authored = (NOW_LOCAL + datetime.timedelta(hours=LOCAL_UTC_AHEAD_HOURS)
                    - datetime.timedelta(hours=26))
    assert utc_authored > honest, "the counterfactual bound must be the later one"

    result = _call(since=_iso(utc_authored), repo=repo, out=out,
                   extra=["--hours 26"])

    assert result.returncode == 3, (
        "a UTC-authored bound selected no rows, so the grader printed 'no "
        f"observations matched'; the run must fail loudly, not append zeros "
        f"(rc={result.returncode}, stdout={result.stdout[:120]!r})")
    assert not out.exists()


def test_the_documented_bound_is_local_wall_clock():
    """The task file's bound is `date -d`, and it says in words why not `date -u`.

    Clause 6's other half: the window must be *written* so the skew cannot drop
    hours. `date -u` in the pipeline would produce the empty-series case above on
    real data, so the exact string is pinned — with the reasoning, which is what
    stops the next editor from "fixing" it back.
    """
    body = _task_file().read_text()

    assert "date -d '26 hours ago' +%Y-%m-%dT%H:%M:%S" in body
    assert "date -u" in body, "the file must say not to use date -u"
    assert "#835" in body, "the bound's reasoning has to live in the file"


# ── clauses 1 and 2 across the scheduler seam ────────────────────────────────


def test_task_file_frontmatter_parses_and_is_schedulable():
    """Clause 1: frontmatter parses as YAML, house style, and can actually dispatch.

    Same style as `60-knowledge-health-report.md`. `status: up_next` and a
    resolvable `skill_name` are checked because `app/autonomy.py:1145-1157` skips a task with no
    `skill_name` forever, and `RUNNABLE_STATUSES` (`app/autonomy.py:542`) never dispatches a status
    outside up_next/in_progress/failed — a task file that parses but never
    dispatches would satisfy the clause's grep and still measure nothing.
    """
    fm = yaml.safe_load(_task_file().read_text().split("---\n", 2)[1])

    assert fm["frequency"] == "daily" and fm["runs_per_day"] == 1
    assert fm["status"] == "up_next"
    assert fm["skill_name"] and (
        Path.home() / "obsidian" / "skills" / fm["skill_name"] / "SKILL.md"
    ).exists(), f"skill {fm['skill_name']!r} does not resolve"
    assert int(fm["id"]) == int(re.match(r"(\d+)-", _task_file().name).group(1))
    assert fm["preferred_hours"], "nightly work needs a window in the schedule"

    # The `model:` value has to name a configured model. The first version said
    # `eco`, which is no key under `config.models` and no alias — 30 of the other 33
    # task files say `primary`. `autonomy.run_task` hands an unmatched name to
    # `_get_model_env`, which returns `{}` rather than failing, so the run boots with
    # no `ANTHROPIC_BASE_URL` override and inherits whatever the parent had. A
    # nightly that silently runs on the wrong engine is worse than one that fails:
    # its numbers still look like measurements. Asserted against config.yaml so a
    # future `eco` tier is a green test, not a guess.
    models = (yaml.safe_load((ROOT / "config.yaml").read_text())
              .get("models") or {})
    names = {*(models.keys()), *(m.get("alias") for m in models.values())}
    assert fm["model"] in names, (
        f"model {fm['model']!r} is not a config.models name or alias {sorted(n for n in names if n)}")

    # And the inverse of "the task file exists": an ARMED task dispatches nightly,
    # so the script its body names has to exist in the live tree by then. The
    # previous round hit this exactly — the reviewer ran the documented command
    # against ~/lloyd and got `can't open file .../iv_metrics_record.py`, which is
    # why the task shipped `status: draft`. Arming and landing are one change; if
    # this ever fails, the fix is to land the script or disarm the task, never to
    # leave both halves half-done.
    assert fm["status"] != "up_next" or (ROOT / "scripts" / "iv_metrics_record.py").exists(), (
        "task is armed but scripts/iv_metrics_record.py is not in the live checkout — "
        "the nightly would dispatch into a FileNotFoundError")


def test_task_body_invokes_the_grader_with_an_explicit_window():
    """Clause 1's own pin: the body invokes `python3 scripts/iv_grade.py --json`.

    `grep -l "iv_grade" ~/obsidian/autonomy/*.md` is the clause's check; this adds the
    parts that make the grep mean something — `--json` (the machine-readable path,
    `scripts/iv_grade.py:267`), an explicit `--since` (`:266`), and the recorder at the other
    end of the pipe writing the named series file.
    """
    body = _task_file().read_text()

    assert "python3 scripts/iv_grade.py --json" in body
    assert "--since" in body
    assert "iv_metrics_record.py" in body
    assert "_pipeline/reflection/iv-metrics.jsonl" in body


def test_prompt_the_scheduler_builds_contains_a_runnable_command(tmp_path):
    """The command the *runner* sees is the command that works — executed end to end.

    This is the seam #460 would otherwise miss. `app/autonomy.py:1333-1353` builds a run's
    prompt from the frontmatter `description` plus the skill file: the markdown
    **body is not in it**. A task whose procedure lives only in the body passes
    clause 1's grep and then leaves the model to improvise, which is how a scheduled
    job ends up not running the thing it documents. So: build the real prompt with the
    real loader, take the pipeline out of it, run it under a HOME aimed at a fixture
    repo, and require a row.
    """
    from app import autonomy

    task = autonomy._parse_task_file(_task_file())
    assert task and not task.get("_yaml_broken"), "task file must parse cleanly"
    skill_content = autonomy._load_skill_content(task["skill_name"])
    assert skill_content, f"skill {task['skill_name']!r} did not load"
    prompt = autonomy._build_task_prompt(task, skill_content)

    match = PIPELINE_RE.search(prompt)
    assert match, (
        "the scheduler-built prompt carries no runnable iv_grade pipeline — the "
        "procedure has to live in the frontmatter description (which is injected), "
        "not only in the markdown body (which is not)")
    command = match.group(1)

    repo = _make_repo(tmp_path)
    _make_db(repo, [{"created_at": datetime.datetime.now()
                     - datetime.timedelta(hours=2)}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    run = subprocess.run(
        ["bash", "-c", command.replace("--hours 26", f"--out '{out}' --hours 26")],
        capture_output=True, text=True, check=False, cwd=str(tmp_path),
        env=_env(tmp_path))

    assert run.returncode in (0, 2), (run.stdout, run.stderr)
    assert out.exists(), (
        "the command as written in the prompt produced no row:\n"
        f"{run.stdout}\n{run.stderr}")
    rows = _rows_of(out)
    assert len(rows) == 1 and rows[0]["llm_calls"] == 1, rows


def test_task_file_threshold_matches_the_code_default():
    """The bound stated in prose equals the bound in code.

    Clause 5 requires a *stated* threshold. A number in a prompt and a different
    number in the script is worse than no number: the run report quotes the prose
    while the exit code follows the code. That is exactly what happened on
    2026-09-20: vault `1eb0735e` put 0.05 into the task file and the constant stayed
    0.10, so the nightly read one number and enforced another. The measured baseline
    (0.039) is also required, because that is what makes the bound legible as a
    margin over what is actually measured rather than an arbitrary number.

    This node pins the two copies *agreeing*; it cannot pin the magnitude — moving
    both together stays green here, which is why `test_the_code_default_is_the_ruled_bound`
    asserts the value itself. The channel a breach reaches is still an open
    person-decision (#1145).
    """
    text = _task_file().read_text()
    frontmatter, body = text.split("---\n", 2)[1], text.split("---\n", 2)[2]
    desc = str(yaml.safe_load(frontmatter).get("description", ""))

    # The bound is the number named *by the word "bound"*, in both halves: finding it
    # separately means neither the frontmatter the runner sees nor the body a human
    # reads can silently drift from the code.
    #
    # `body` is the markdown after the closing fence, not the whole file. Passed the
    # whole file, `re.search` returns the *frontmatter* match again — the first
    # iteration of this test did exactly that, so both iterations graded the same
    # string and the body's own bound line was never located. Anchored on the
    # word `Bound:` at the start of a line so a stray "bound" in prose can't stand in.
    for label, chunk in (("description", desc), ("body", body)):
        stated = (re.search(r"[Bb]ound\D{0,24}?(\d\.\d+)", chunk) if label == "description"
                  else re.search(r"Bound:\s*(\d\.\d+)", chunk))
        assert stated, (f'the {label} must state the bound, e.g. "Bound: '
                        f'{iv_metrics_record.DEFAULT_THRESHOLD}" — '
                        f"searched {len(chunk)} chars of the {label}")
        assert float(stated.group(1)) == pytest.approx(
            iv_metrics_record.DEFAULT_THRESHOLD), (
            f"{label} says {stated.group(1)}, DEFAULT_THRESHOLD is "
            f"{iv_metrics_record.DEFAULT_THRESHOLD}")
        assert float(stated.group(1)) == pytest.approx(0.05), (
            f"the {label} states {stated.group(1)}; the bound Alan ruled for #1145 is "
            "0.05 — 0.10 is the provisional value that never fired on the degraded "
            "09-05..09-11 median of ~0.053")
    assert iv_metrics_record.DEFAULT_THRESHOLD == pytest.approx(0.05), (
        "DEFAULT_THRESHOLD must be the ruled bound, 0.05")
    assert "0.039" in text, "the measured baseline belongs next to the bound"


#: The bound Alan ruled on #460. Named here rather than inlined so a failure names
#: the ruling that moved, not a number.
RULED_BOUND = 0.05
#: Per-local-day dropped-verdict rates measured off `usage.db` (2026-09-20), as the
#: ruling saw them: the healthy weeks sit at the first, the degraded week's 7-day
#: median at the second. 0.05 between them is what makes it an alert and not a
#: re-statement of the weather.
HEALTHY_WEEK_RATE = 0.014
DEGRADED_STRETCH_MEDIAN = 0.0526


def _constant_comment(name: str) -> str:
    """The `#:` block directly above a module-level constant, read off the source.

    The reason a bound was chosen lives in that comment and nowhere else — not in a
    docstring `--help` prints, not in the task file the agent reads — so a reader
    editing the number meets the reason or meets nothing. Returning the empty string
    when there is no block is deliberate: callers assert on it, so a constant that
    loses its comment is a failure and not a silent pass.
    """
    lines = RECORDER.read_text(encoding="utf-8").splitlines()
    anchor = next((i for i, ln in enumerate(lines)
                   if ln.startswith(f"{name} =")), None)
    assert anchor is not None, f"{name} is no longer a module-level constant"
    start = anchor
    while start > 0 and lines[start - 1].lstrip().startswith("#:"):
        start -= 1
    return "\n".join(lines[start:anchor])


def test_the_code_default_is_the_ruled_bound():
    """The magnitude is pinned, and so is the reason written beside it.

    `test_task_file_threshold_matches_the_code_default` can only say the prose and the
    code agree; move both to 0.20 and it stays green, which lets an un-ruling arrive
    dressed as a retune. So this asserts the ruled value itself — 0.05 — and then
    asserts the constant's own comment still carries what justifies it: Alan's ruling
    (#460), the measured baseline 0.039 over 2026-09-01..09-12, the degraded
    2026-09-05..09-11 stretch whose 7-day median (0.0526) sat under the retired 0.10
    and never alerted, and the healthy-week rate the bound must stay above.

    The arithmetic of the ruling is asserted too, because it is the whole reason the
    value is 0.05: healthy below it, the degraded median above it. A retune that
    breaks that ordering is a different guard, not a retuned one.
    """
    assert iv_metrics_record.DEFAULT_THRESHOLD == pytest.approx(RULED_BOUND), (
        f"DEFAULT_THRESHOLD is {iv_metrics_record.DEFAULT_THRESHOLD}, not the "
        f"{RULED_BOUND} Alan ruled on #460 — re-tuning it is a person-decision, and "
        "the task file in ~/obsidian/autonomy has to move in the same change")
    assert HEALTHY_WEEK_RATE < RULED_BOUND < DEGRADED_STRETCH_MEDIAN, (
        "the bound only means 'fires on a run of bad nights, quiet otherwise' while "
        "it sits between the healthy-week rate and the degraded stretch's median")

    comment = _constant_comment("DEFAULT_THRESHOLD")
    assert comment, "the constant lost its comment; the reason for a bound has to " \
                    "travel with the number"
    for token, why in (
            ("#460", "whose ruling it is"),
            ("0.039", "the measured baseline the bound is a margin over"),
            ("2026-09-01..09-12", "the window that baseline was measured over"),
            ("2026-09-05..09-11", "the degraded stretch the bound exists to catch"),
            ("0.0526", "that stretch's 7-row median, which 0.10 let pass"),
            ("0.10", "the retired bound, so the next reader knows it was retired")):
        assert token in comment, f"the comment beside the constant must state {why}"
    # The retired number must not come back as a live claim about today's traffic:
    # at 0.05 the "about 2.5x what we measure now" sentence is false (0.05 is ~1.3x
    # the 0.039 baseline), and a reader who believes it under-alarms.
    assert "2.5x" not in comment, (
        "the comment still scales the bound off the retired 0.10; 0.05 is ~1.3x the "
        "0.039 baseline, so the multiplier has to go or be re-measured")


def test_the_live_series_has_two_dated_rows_and_a_computable_delta():
    """The item's own verification command, as an assertion rather than a skip.

    #460's acceptance: "the JSONL must exist with ≥2 dated rows" so a delta is
    computable. The previous version of this test bailed out with `pytest.skip` when
    there was no `usage.db` next to it, which in practice meant every gate run — the
    ladder tests a worktree, which has no database and no `_pipeline/`, so the clause
    was pinned by a test that never executed. Skips are not a way to keep a clause
    pinned.

    So the path is the *live checkout's*, resolved from `HOME` rather than from this
    file's own tree: the artifact is data, not source, and the round wrote its two
    seed rows into the same file the nightly job will append to. Same instant, same
    command the reviewer ran (`wc -l ~/lloyd/_pipeline/reflection/iv-metrics.jsonl`).

    *Two consecutive scheduled nights* is the item's own person-decision and is not
    claimed here; what this pins is that the file exists, every row is dated, and the
    delta is a field read.
    """
    series = production_data_root() / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    require_live_data(series, "the inner-voice metrics series", kind="file")

    rows = _rows_of(series)
    assert len(rows) >= 2, (
        f"clause 2 needs ≥2 dated rows so a delta exists; {series} has {len(rows)}")
    for row in rows:
        for field in ("since", "until", "recorded_at"):
            assert datetime.datetime.fromisoformat(row[field]), (
                f"{field}={row.get(field)!r} is not an ISO timestamp")
        assert _numeric(row["llm_calls"]) and _numeric(row["threshold"])
        assert _numeric(row["dropped_rate"]) or row["llm_calls"] == 0, (
            "a null dropped_rate is only honest for a night with no calls")

    # The delta itself — the thing #460 exists to make possible — computed the way
    # the task file documents Step 3, from fields, over the last two rows.
    delta = rows[-1]["dropped_rate"] - rows[-2]["dropped_rate"]
    assert _numeric(delta), delta
    assert rows[-1]["since"] != rows[-2]["since"], (
        "two rows with the same window bound are one measurement written twice, not a "
        "trend; the seed rows differ in `since` on purpose")


def test_a_consumer_compares_the_timeout_count_against_the_bound():
    """Clause 5's other half: something can read the count against the bound.

    The item says the timeout count has to sit in the row "so a threshold on it is a
    one-line check over the last N rows rather than a parse of prose". The previous
    version of this test computed that check and then asserted `isinstance(over,
    list)`, which cannot fail for any input — it asserted the type of a list
    comprehension, not that the comparison discriminates.

    So: hand `over_bound` four rows whose answers are known independently of the
    code — over the bound, under it, exactly on it, and one with no calls — and
    require exact membership. Then check the live rows agree with their own stored
    `flagged` field, so the shipped nightly decision and the consumer are the same
    function rather than two readings of the same number.
    """
    # Every row below is 1,000 LLM calls, so the counts are the rates times a
    # thousand and each one is a real night rather than an arbitrary number: the
    # degraded 2026-09-05..09-11 median (0.0526 -> 53 calls), a healthy week
    # (0.014 -> 14), and the bound itself (0.05 -> 50). Against RULED_BOUND the bound
    # on 1,000 calls is 50 calls, so 53 is over and 50 is exactly on it — the three
    # answers a reader can compute without running anything. Retuning the bound moves
    # RULED_BOUND and these rows together; leaving the bound at 0.05 and editing a
    # `flagged` expectation here is the failure mode this file exists to catch.
    rows = [
        # the degraded stretch's median: 53 of 1000 -> 53 > 50
        {"llm_calls": 1000, "threshold": RULED_BOUND,
         "dropped_verdicts": round(DEGRADED_STRETCH_MEDIAN * 1000), "flagged": True},
        # a healthy week: 14 of 1000 -> 14 < 50
        {"llm_calls": 1000, "threshold": RULED_BOUND,
         "dropped_verdicts": round(HEALTHY_WEEK_RATE * 1000), "flagged": False},
        # exactly on the bound: 50 of 1000 -> 50 > 50 is False
        {"llm_calls": 1000, "threshold": RULED_BOUND,
         "dropped_verdicts": round(RULED_BOUND * 1000), "flagged": False},
        # no traffic: no rate, so nothing to breach
        {"llm_calls": 0, "threshold": RULED_BOUND,
         "dropped_verdicts": 0, "flagged": False},
    ]
    for row in rows:
        assert iv_metrics_record.over_bound(row) is row["flagged"], row

    over = [r for r in rows if iv_metrics_record.over_bound(r)]
    assert [r["dropped_verdicts"] for r in over] == [53], (
        f"exactly one of the four rows is over the bound, got {over}")

    # The four constructed rows above are the check that discriminates. This half
    # asks whether the *real* rows agree with the `flagged` they stored at write
    # time, which is only meaningful where the file is. It cannot silently be a
    # no-op: the assert below is satisfied by an empty file only when the file
    # genuinely isn't there, and its message says which happened.
    series = production_data_root() / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    if not series.exists():
        # This used to infer "a recorder ran against a live db and wrote no row"
        # from usage.db being present while the series is not. That inference is
        # sound only where the series was never written; on 2026-09-22 the tree was
        # deleted and _pipeline went with it while usage.db (tracked-adjacent, at
        # the repo root) stayed, so the premise holds and the conclusion is false.
        # The four constructed rows above already ran and are the discriminating
        # half; the live half is unanswerable, by name rather than by silence.
        require_live_data(series, "the inner-voice metrics series", kind="file")
    for row in _rows_of(series) if series.exists() else []:
        assert iv_metrics_record.over_bound(row) is bool(row["flagged"]), (
            f"row since={row['since']} stored flagged={row['flagged']} but the "
            f"consumer says otherwise — the nightly verdict and the reader would "
            "disagree about the same row")

# ─────────────────────────────────────────────────────────────────────────────
# #1145 — the bound is 0.05, and a breach announces itself from CODE.
#
# Clauses 2, 3 and 4 are about a process boundary: the recorder process sends the
# message, a human with a toast and a journal line reads it. So every test below drives
# the recorder as a real subprocess of the documented pipeline, and the ONE thing
# substituted is the fan-out module the recorder imports by path — `RECORDING_FANOUT`,
# which every fixture repo in this file gets from `_make_repo`.
#
# Why a substitute and not the live `Notifier`: `Notifier.announce` writes no file. Its
# journal channel shells out to `systemd-cat` (`notify.py:203-208`) and `_desktop` needs a
# session bus (`:210-217`), so there is no artifact to count — and a test that ran the real
# one would be posting to the machine's journal for a condition that never happened. The
# 2026-09-07 note at `notify.py:56-62` records exactly that accident on a gate run, in the
# live journal, labelled critical; this suite repeated it on 2026-09-20 because the generic
# fixture copied the live `notify.py` and its breaching rows alerted for real. So the
# substitute writes a receipt file, and
# `test_the_substitute_fan_out_is_the_real_ones_shape` pins it against the real signature
# so the substitution cannot drift. `IV_METRICS_ANNOUNCE` stays UNSET in the clause-2 and
# clause-3 tests: a mute cannot prove an alert fires by proving nothing was sent.
#
# The bound (clause 1) is coupled to the vault by the vault-reading
# `test_task_file_threshold_matches_the_code_default`
# above, which reads `~/obsidian/autonomy/86-*.md` and pins the front-matter copy, the body
# copy and `DEFAULT_THRESHOLD` as ONE value. Code-only or vault-only turns that test red —
# it is what killed round SM_20260916_093433, whose vault commit alone took the live suite
# from green to red. Both halves are in this round.
# ─────────────────────────────────────────────────────────────────────────────

#: `_announced` reads what that recording wrote. `RECORDING_FANOUT` and `RECEIPT` — the
#: substitute and the variable naming its receipt — are defined with the other fixture
#: constants at the top of the file, because `_make_repo` writes them for every test here,
#: not only for the ones below.


def _announced(out_dir) -> list[dict]:
    """The substituted fan-out's receipt: one dict per announce() CALL.

    Reads the process's receipt file, so it counts calls that crossed the process boundary
    and nothing else. Absent file means zero calls, which is the honest reading of an empty
    result in every test here: the pipeline's own exit code is asserted alongside, so a
    receipt-less run is either a quiet night or a stated failure, never an invisible one.
    """
    receipt = Path(out_dir) / "fanout.jsonl"
    if not receipt.exists():
        return []
    return [json.loads(line) for line in receipt.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _fanout_check(tmp_path: Path, *, raising: bool = False) -> Path:
    """A fixture checkout built by `_make_repo`, optionally with a fan-out that raises.

    It has to be `_make_repo` and not a parallel builder: the announcement resolves the
    fan-out as `<the recorder's own repo>/agent-services/guardian`, so whoever writes that
    file decides whether a test reaches the room — which is why the substitute is installed
    there rather than here, so no fixture can opt out of it. Building a second fixture for
    the announcing tests anyway is how two answers to that question existed at once on
    2026-09-20, the #1145 one recording and the generic one posting, and the generic one won:
    23 breach lines from 23 distinct PIDs landed in the host journal between 03:17 and 04:48
    (`journalctl --no-pager --since 2026-09-19 | grep -c dropped-verdict`), each one a
    warning toast about a breach that had not happened.

    `raising=True` injects a failing fan-out: `announce` raises on entry, which is clause 4's
    fault. Injected as text rather than by wrapping, so the recorder still imports a module
    named `notify` with the same class and signature — the only thing that changes is that
    the call blows up, as a dead session bus or an unreadable state dir would.
    """
    repo = _make_repo(tmp_path)
    notify = repo / "agent-services" / "guardian" / "notify.py"
    if raising:
        notify.write_text(RECORDING_FANOUT.replace(
            "    def announce(self, title, body=\"\", level=\"info\"):\n",
            "    def announce(self, title, body=\"\", level=\"info\"):\n"
            "        raise RuntimeError('session bus unreachable')\n"),
            encoding="utf-8")
    return repo


def _announcing_env(home: Path, repo: Path) -> dict:
    """Environment for an announcing run: everything off, and the receipt named.

    Set by construction, never inherited, because which variables exist IS clauses 3 and 5:
    - `IV_METRICS_ANNOUNCE` is absent. The recorder's own mute is production-dead, and a
      test that set it would satisfy "the recorder announces" by sending nothing.
    - Clause 5's mutes, from `_room_mutes()`: `LLOYD_JOURNAL_ALERTS`/`LLOYD_DESKTOP_ALERTS`
      are `0` and `DBUS_SESSION_BUS_ADDRESS` is empty. A real defence, not decoration: the
      substitute never constructs a real `Notifier`, so if the module substitution ever
      stopped working these are the variables standing between the suite and the machine's
      journal — and `test_the_mutes_close_the_live_fan_out_and_every_fixture_sets_them`
      proves they close it by running the REAL fan-out twice over decoy channel binaries,
      rather than merely being set.
    - Both state dirs point inside the fixture. `policy.py:166-171` reads each with
      `environ.get(name, default)` and no `or` fallback, so the empty string resolves to
      `Path("")` — the current working directory — and a real `Notifier` built on it would
      append `ledger.jsonl` and `ALERT.md` wherever it happened to be standing.
    - `HOME` points at the fixture, so the pipeline's own `cd ~/lloyd` lands in the fixture
      checkout and grades the fixture's `usage.db`, never the live one.
    """
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "PYTHONPATH": str(repo),
        "PYTHONDONTWRITEBYTECODE": "1",
        RECEIPT: str(home / "fanout.jsonl"),
        **_room_mutes(),
        "LLOYD_AUTOMOD_STATE": str(home / ".local/state/lloyd-automod"),
        "LLOYD_GUARDIAN_STATE": str(home / ".local/state/lloyd-guardian"),
    }


def _stamp_the_night(out: Path, night: str) -> None:
    """Re-stamp the series' newest row with the UTC `night` the scenario says it is.

    A fixture editing the file it is supposed to be letting the recorder write is not
    decoration, so the boundary is stated exactly: **only `recorded_at`, only the last
    line, only after that line's own run finished.** Every other byte of every row is the
    recorder's output, `dropped_rate` and `breach` included, so the chain's verdicts stay
    evidence rather than input — what the fixture supplies is the date the run cannot
    travel to, because `recorded_at` comes from `datetime.now(timezone.utc)` inside a
    subprocess (`iv_metrics_record.py:_row`) and this suite has no clock to freeze and no
    flag to hand one to. Without it `#4623`'s key would make every chain test below assert
    about a single night, which is the failure mode the eight nodes had on the first run of
    the changed recorder — and `_night_stamps_are_distinct_and_never_tonight` is the guard
    that keeps this helper from silently becoming a way to forge a night into the window.

    Rewriting happens in place over the file's own lines, and the count must not move: a
    helper that dropped or duplicated a line would turn a weighting test into a data-loss
    test.
    """
    lines = out.read_text(encoding="utf-8").splitlines(keepends=True)
    assert lines, "no row to re-stamp: the nightly appended nothing"
    row = json.loads(lines[-1])
    assert isinstance(row, dict), f"the newest series line is not an object: {lines[-1][:80]!r}"
    before = len(lines)
    row["recorded_at"] = f"{night}T00:00:00+00:00"
    lines[-1] = json.dumps(row, sort_keys=True) + "\n"
    out.write_text("".join(lines), encoding="utf-8")
    assert len(out.read_text(encoding="utf-8").splitlines()) == before, (
        f"re-stamping changed the file from {before} rows to something else")


def _night(home: Path, *, rate: float, since: str, out: Path, repo: Path,
           extra: list[str] | None = None,
           env_extra: dict | None = None,
           night: str | None = None) -> subprocess.CompletedProcess:
    """One nightly through the documented pipeline, for a day whose rate is `rate`.

    `rate` is applied as whole percentage points of 100 observer calls, so no assertion here
    is ever within a rounding tolerance of being wrong. `_call` runs `cd ~/lloyd &&
    iv_grade.py | iv_metrics_record.py` under `HOME=home`, which is the checkout the
    fixture built.

    `night` is the UTC date (`YYYY-MM-DD`) this nightly is supposed to BE, and it exists
    because #4623 made the night the unit of the median window — see `_stamp_the_night`.
    Left unset the row keeps the recorder's own stamp, which is every test that never
    claims to be a different day.
    """
    n_dropped = round(rate * 100)
    stamp = datetime.datetime.fromisoformat(since)
    blank = {"action": "noop", "created_at": stamp}
    dropped = dict(blank, error="observer refused")
    rows = [dict(dropped)] * n_dropped + [dict(blank)] * (100 - n_dropped)
    (repo / ".lloyd-data" / "usage.db").unlink(missing_ok=True)   # one night's db, never a growing one
    _make_db(repo, rows)
    env = _announcing_env(home, repo)
    env.update(env_extra or {})
    result = _call(since=since, repo=repo, out=out, extra=extra, env=env)
    if night is not None and result.returncode in (0, 2):
        _stamp_the_night(out, night)
    return result


def _nights(home: Path, *, rates: list, out: Path, repo: Path,
            extra: list[str] | None = None, env_extra: dict | None = None):
    """Several nightlies in sequence; returns (per-night counts, exit codes, rows, last run).

    The series file is never seeded. Each night's `dropped_rate` and `breach` come from the
    recorder's own previous output, so the file is evidence rather than an input and the
    assertion below is reading a chain, not a fixture.

    Each night's UTC date is taken from the `since` bound that night already carries — one
    source for "which day is this night", never a second list that could disagree with the
    timestamps the rows are graded on. They are needed because #4623 made the UTC date the
    unit of the median window: a chain of six nightlies run inside one test session is six
    nights in this fiction and ONE date on disk, and the window would then hold one rate
    while the node below asserts six. `_stamp_the_night` applies it, and every date is a
    2026-09-1x/2x day, so no simulated night can ever equal the real tonight and be excluded
    from its own basis by the reader's `own_night`.
    """
    per_night, codes, stored = [], [], []
    for index, rate in enumerate(rates):
        before = len(_announced(home))
        since = f"2026-09-{15 + index:02d}T03:00:00"
        result = _night(home, rate=rate, since=since, night=since[:10],
                        out=out, repo=repo, extra=extra, env_extra=env_extra)
        assert result.returncode in (0, 2), (
            f"night {index + 1} exited {result.returncode}, not 0 or 2 — the pipeline "
            f"itself failed and every assertion downstream would be reading a run that "
            f"never recorded anything\nstdout: {result.stdout!r}\n"
            f"stderr: {result.stderr!r}")
        per_night.append(len(_announced(home)) - before)
        codes.append(result.returncode)
        stored = _rows_of(out)
        last_run = result
    # The last run is returned because "the failure is legible in the run record" is a claim
    # about the run the chain just made, and a test that manufactured a seventh night to read
    # a line off would be asserting about a night the scenario never had.
    return per_night, codes, stored, last_run


def _real_notify_module():
    """Import the live guardian fan-out by the same path route the recorder uses.

    `announce_breach` loads `agent-services/guardian/notify.py` by file location because the
    guardian sits outside the package and is not importable by name. Two tests need the real
    module — one to pin this section's substitute against it, one to prove `announce` has no
    recording channel — and both must reach it the way production does rather than by a bare
    `import notify` that would silently pick up anything else on the path. `sys.path` is
    restored so the guardian's own module names (`policy`, `gstate`) stay unshadowed for the
    rest of the suite.
    """
    import importlib
    import sys as _sys

    gdir = str(ROOT / "agent-services" / "guardian")
    added = gdir not in _sys.path
    if added:
        _sys.path.insert(0, gdir)
    try:
        return importlib.import_module("notify")
    finally:
        if added:
            _sys.path.remove(gdir)


def test_the_default_bound_is_005_and_the_recorder_uses_it():
    """Clause 1: the constant, and why a bare number is not enough.

    `test_task_file_threshold_matches_the_code_default` above already reads
    `~/obsidian/autonomy/86-*.md` and fails if either copy of the bound disagrees with
    `DEFAULT_THRESHOLD`, so this test does not re-parse the markdown. It pins what that test
    cannot see: the provenance beside the constant. The number without the measurement is a
    constant nobody can re-litigate, and this file's own history is the argument — #460
    shipped 0.10 as a first guess and it never fired on a single recorded night, including
    the week the observer was measurably degraded.
    """
    assert iv_metrics_record.DEFAULT_THRESHOLD == 0.05
    assert iv_metrics_record.DEFAULT_WINDOW_ROWS == 7
    assert iv_metrics_record.MIN_BREACH_ROWS == 3, (
        "the floor is what makes the tighter bound safe; if it moved, the ruling this item "
        "records (median of 7, floor 3) would no longer describe the code")
    body = (ROOT / "scripts" / "iv_metrics_record.py").read_text(encoding="utf-8")
    assert "0.039" in body, (
        "the measured baseline the bound was set against has to live next to the constant")
    assert "0.0526" in body, (
        "so does the 7-row median of the degraded stretch the bound was set AT — the exact "
        "figure, the same one `test_the_code_default_is_the_ruled_bound` requires of that "
        "comment, or a reader cannot tell 0.05 from a second guess")


def test_six_nights_of_one_incident_announce_exactly_once_end_to_end(tmp_path):
    """Clauses 2 and 3, as one unbroken chain of real runs from an empty series file.

    Every other test here declares the previous night's verdict and shows the recorder
    honouring it. That is a real boundary only if the declaration the recorder reads is the
    one IT wrote the night before, so this chain seeds nothing: six nights of
    0.06/0.06/0.06/0.00/0.00/0.00 run through the real shell pipeline, and the series file
    grows only from the recorder's own output. The measured count is (0, 0, 1, 0, 0, 0).

    Each position rules something out alone. Nights 1-2 are the floor — a breach needs three
    numeric rows and there are one and two. Night 3 is the message. Nights 4-5 are
    one-per-breach: the median is still 0.06 and each row is still a breach, so a recorder
    that announces every breaching night answers (0,0,1,1,1,0) here. Night 6 is the rule the
    other way: the median of [0.06,0.06,0.0,0.0,0.0] is 0.0, the breach ENDS, and a recorder
    that latched "already announced" in a state file would stay silent through the next
    incident too. The stored verdicts read (False,False,True,True,True,False) — the
    announcement count and the file disagree in exactly one place, the nights a breach
    continues — and the exit codes (0,0,2,2,2,0) follow the median, not the announcement.
    """
    home = tmp_path
    repo = _fanout_check(tmp_path)
    out = home / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    per_night, codes, stored, last_run = _nights(home, rates=[0.06] * 3 + [0.0] * 3, out=out,
                                       repo=repo)
    assert per_night == [0, 0, 1, 0, 0, 0], (
        f"announcements per night were {per_night}, expected [0, 0, 1, 0, 0, 0] — one "
        "message for six nights of one incident, on the night it starts")
    assert codes == [0, 0, 2, 2, 2, 0], (
        f"exit codes were {codes}, expected [0, 0, 2, 2, 2, 0] — the exit code tracks the "
        "median and must not move with the announcement")
    assert [bool(r.get("breach")) for r in stored] == [
        False, False, True, True, True, False], (
        f"stored verdicts were {[r.get('breach') for r in stored]}")
    assert len(_announced(home)) == 1
    assert _announced(home)[0]["level"] == "warning", (
        "level=warning is the ruling; 'info' would be indistinguishable from the promotion "
        "notice and 'error' is the road to alert()")


def test_the_announcement_quotes_the_basis_the_verdict_medianed(tmp_path):
    """One decision, one row count: the toast and the verdict line report the same basis.

    A short series is the normal state, not an edge case — the live file held 6 rows when
    the bound tightened to 0.05 — and it is the only place the two texts can disagree,
    because `window_rows` records what was *asked for* (7) while `breach_basis_rows` records
    what was *medianed* (3). The toast printed the former beside a verdict line printing the
    latter, which is two copies of one number wearing a sentence: someone reading "median of
    7 rows" joins the alert to a decision the recorder never made. Asserted off one real
    run's two outputs rather than off a hand-built row, so `_verdict` and the message cannot
    drift apart without this going red.
    """
    home = tmp_path
    repo = _fanout_check(tmp_path)
    out = home / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    per_night, codes, stored, last_run = _nights(home, rates=[0.06] * 3, out=out, repo=repo)
    assert per_night == [0, 0, 1] and codes == [0, 0, 2], (per_night, codes)
    row = stored[-1]
    assert row["window_rows"] == 7 and row["breach_basis_rows"] == 3, (
        "this scenario only tests anything while the requested window and the medianed "
        f"basis differ; got window {row['window_rows']}, basis {row['breach_basis_rows']}")

    announced = _announced(home)
    assert len(announced) == 1, announced
    counts = re.findall(r"median of (\d+) row", last_run.stdout + announced[0]["body"])
    assert counts == ["3", "3"], (
        f"the verdict line and the toast reported bases {counts}, expected both '3' — the "
        f"verdict said {last_run.stdout.strip().splitlines()[-1]!r} and the toast said "
        f"{announced[0]['body']!r}")


def test_a_starting_breach_announces_once_and_a_continuing_one_stays_quiet(tmp_path):
    """Clause 2 read two ways at once: the file's own verdict, and the fan-out's count.

    The chain in the test above already proves the sequence end to end. This one checks the
    other half — that the STORED row and the announced message are the same decision, made
    the same night — because clause 2's "exactly one" is a statement about a row, and a
    reader of `_pipeline/reflection/iv-metrics.jsonl` must be able to reconstruct it. So the
    row that started the breach carries the verdict the fan-out was called with, and the row
    that merely continued it carries the verdict the fan-out never heard about.

    The rates are one spike (0.11) on three clean nights — the shape the tighter bound must
    NOT alert on — then four nights at 0.06. The spike row is `flagged` and is not a
    `breach`: one bad night is a report, a run of them is a fault. And the arithmetic is the
    point of the test, because the median of seven is slow to turn: with
    [0, 0, 0, 0.11, 0.06, 0.06] on the table the median is 0.03, still under the bound, so
    the breach starts on the SEVENTH night, not the fifth.
    """
    home = tmp_path
    repo = _fanout_check(tmp_path)
    out = home / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    per_night, codes, stored, last_run = _nights(
        home, rates=[0.0, 0.0, 0.0, 0.11, 0.06, 0.06, 0.06], out=out, repo=repo)
    assert per_night == [0, 0, 0, 0, 0, 0, 1], (
        f"announcements were {per_night}, expected the spike and the two first worsening "
        "nights to be silent and the message to land on the seventh run")
    flagged = [bool(r.get("flagged")) for r in stored]
    breach = [bool(r.get("breach")) for r in stored]
    assert flagged == [False, False, False, True, True, True, True], (
        f"per-row `flagged` was {flagged}; each bad night is flagged on its own rate")
    assert breach == [False, False, False, False, False, False, True], (
        f"`breach` was {breach}: the median of [0,0,0,0.11,0.06,0.06] is 0.03, under the "
        "bound, so the breach starts on the SEVENTH run where the window holds three 0.06s "
        "— and the announcement count has to agree with the file, not with a reader's guess")
    assert codes == [0, 0, 0, 0, 0, 0, 2], f"exit codes were {codes}"


def test_the_announcement_comes_from_the_recorder_with_no_model_in_the_loop(tmp_path):
    """Clause 3: no model, no prose, no `_detect_silent_failures` — and a person is told.

    The pre-existing half of this suite is `test_the_alert_reaches_the_autonomy_runner`,
    which feeds the recorder's verdict lines to `autonomy._detect_silent_failures` and
    proves the regex finds "exit code 2" in them. That is the channel this item exists to
    replace: the regex runs over the run's terminal block, so a model that
    paraphrases the Bash result loses the breach, and its only effect is a section in the
    run record. Here there is no model to paraphrase anything — one subprocess, stdin from
    a pipe, stdout to a file — and the fan-out still receives the message.

    Also asserted: the same verdict text that the regex looks for is still printed, so the
    new channel is additive and the run record is unchanged.
    """
    home = tmp_path
    repo = _fanout_check(tmp_path)
    out = home / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    per_night, codes, stored, last_run = _nights(home, rates=[0.06, 0.06, 0.06], out=out, repo=repo)
    assert codes == [0, 0, 2], f"exit codes were {codes}"
    assert per_night == [0, 0, 1], f"announcements were {per_night}"
    calls = _announced(home)
    assert len(calls) == 1, f"the fan-out saw {len(calls)} calls, expected exactly 1"
    assert stored[-1]["breach"] is True, (
        "the row itself carries the verdict, so a reader of the file can reconstruct the "
        "night without the run's prose")


def test_a_failing_fan_out_costs_neither_the_row_nor_the_exit_code(tmp_path):
    """Clause 4: the bell breaking must not become the reason nobody was told.

    A fan-out that raises — no guardian checkout, a permission-denied state dir, a dead
    session bus — sits between "the row is appended", "the exit code is 2" and "a person
    reads a toast". The first two are the recorder's contract and the third is what this
    item is FOR, so a broken announce has to degrade to the loud, visible failure it can
    still deliver (stderr + exit 2 + a stored breach) and never to a missing row or a clean
    exit. The failure is also printed, because a silently-swallowed announce exception is
    the same silence this item is fixing, one layer down.
    """
    home = tmp_path
    repo = _fanout_check(tmp_path, raising=True)
    out = home / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    per_night, codes, stored, last_run = _nights(home, rates=[0.06, 0.06, 0.06], out=out, repo=repo)
    assert codes == [0, 0, 2], (
        f"a raising fan-out changed the exit codes to {codes}")
    assert per_night == [0, 0, 0], (
        "the receipt is empty by construction here — this is a failed announcement, not a "
        "quiet one")
    assert len(stored) == 3, (
        f"the series holds {len(stored)} rows, expected 3: the row must survive its own "
        "broken alert")
    assert bool(stored[-1].get("breach")) is True, (
        "and it must still carry the verdict, or the next night cannot tell it was inside "
        "a breach")
    assert "breach announcement FAILED" in last_run.stderr, (
        "the failure has to be legible verbatim in the run record — that line is the only "
        f"evidence a reader gets that the room got nothing\nstderr: {last_run.stderr!r}")
    assert "exit code 2" in last_run.stdout and "exit code 2" in last_run.stderr, (
        "the verdict stays on both streams, since the exit code is invisible to the "
        "nightly and stdout is invisible to a shell that only shows stderr on failure")


def test_the_substitute_fan_out_is_the_real_ones_shape():
    """Why the receipt file is admissible evidence at all.

    Every clause-2/3/4 count in this file is taken from `RECORDING_FANOUT`, so its signature
    has to be the real one or the counts are counting a fiction. `announce_breach` constructs
    `Notifier(ledger=..., state_dir=..., vault_root=..., voice=False, voice_window=...)` and
    calls `announce(title, body, level="warning")`; the real `announce` returns a dict of
    per-channel booleans, which the recorder reports channel-by-channel. The live class is
    imported here by the same path route the recorder uses, so this pins the substitute
    against the thing it replaces rather than against this file's memory of it.

    Executed from the module source rather than read as text, and proven to be the file the
    fixture actually has: `Path` cannot hold a module, so the shape check and the checkout
    are forced to agree on one string.
    """
    notify_mod = _real_notify_module()
    real_ctor = inspect.signature(notify_mod.Notifier.__init__)
    stub_ns: dict = {}
    exec(RECORDING_FANOUT.replace('os.environ.get("%s")' % RECEIPT, "None"), stub_ns)
    fixture = _make_repo(Path(tempfile.mkdtemp()))
    assert (fixture / "agent-services" / "guardian" / "notify.py").read_text(
        encoding="utf-8") == RECORDING_FANOUT, (
        "the fixture's fan-out is not the module whose shape is being checked here, so this "
        "test pins one file while the subprocesses run another")
    stub_ctor = inspect.signature(stub_ns["Notifier"].__init__)
    for name, param in real_ctor.parameters.items():
        if name == "self":
            continue
        assert name in stub_ctor.parameters, (
            f"the substitute fan-out cannot construct a Notifier the way the recorder does "
            f"missing {name}")
    real_ann = inspect.signature(notify_mod.Notifier.announce)
    stub_ann = inspect.signature(stub_ns["Notifier"].announce)
    assert [p.name for p in real_ann.parameters.values()] == [
        p.name for p in stub_ann.parameters.values()], (
        "the substitute's announce signature drifted from the real one; every count in "
        "this section is then counting a method the recorder never calls")


def test_a_breach_announcement_writes_no_ledger_row_no_alert_file_and_no_task(tmp_path):
    """Clause 2's other half: `announce`, and specifically never `alert`.

    `alert()` is the recording fan-out — it appends `ledger.jsonl`, writes `ALERT.md`, and
    above a threshold files a backlog task, so a five-night breach through `alert` files five
    tasks and five ledger rows for one condition (`notify.py:118-160`, backlog gate at
    `:157-159`). `announce()` has none of those channels: its body is `_journal`, `_desktop`
    and `_speak` (`notify.py:162-188`). A sustained bound breach is a condition, not an
    incident, which is the ruling this item exists to implement.

    Two halves, because one would be a tautology. (a) The structural one: the REAL
    `Notifier.announce` is read and proven to reach none of alert's recording methods, so
    the property is a fact about the guardian's code and not about this repo's stub. (b) The
    behavioural one: a breach run leaves nothing in the two state directories its own
    environment names — the paths `_announcing_env` actually passes to the subprocess, not
    side directories nothing points at. `Notifier._backlog_task` writes into
    `policy.VAULT_ROOT`, a literal path rather than an environment variable, so the vault is
    NOT redirectable and is deliberately not asserted on: the claim that no task is filed is
    carried by (a).
    """
    home = tmp_path
    repo = _fanout_check(tmp_path)
    out = home / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    per_night, codes, _stored, last_run = _nights(
        home, rates=[0.06, 0.06, 0.06], out=out, repo=repo)
    assert codes == [0, 0, 2] and per_night == [0, 0, 1], (
        "this fixture has to BE a starting breach for a claim about one to mean anything")

    import inspect
    recording = {"_alert_file", "_ledger", "_backlog_task", "_vault_note"}
    src = inspect.getsource(_real_notify_module().Notifier.announce)
    reached = sorted(name for name in recording if f"self.{name}(" in src)
    assert not reached, (
        f"announce() reaches alert()'s recording channels {reached}; it is supposed to be "
        "the fan-out with no bookkeeping")

    for name in ("ledger.jsonl", "ALERT.md"):
        for directory in (home / ".local/state/lloyd-guardian",
                          home / ".local/state/lloyd-automod"):
            assert not (directory / name).exists(), (
                f"{directory / name} exists after a breach announcement: alert() wrote it, "
                "or something is filing incidents for a recurring condition")


def test_the_announcing_env_mutes_the_room_but_never_the_recorders_own_channel(tmp_path):
    """Clause 5's variable discipline, plus the mute being loud rather than silent.

    Two things are checked and they pull in opposite directions, which is why they sit in one
    test.

    (a) The room channels are muted by the environment every announcing run gets:
    `LLOYD_JOURNAL_ALERTS=0` and `LLOYD_DESKTOP_ALERTS=0`, which `_channel_on`
    (`notify.py:47-65`) treats as off, plus no session bus so `_desktop`'s pre-flight
    declines before it looks for `notify-send`. That is defence in depth, not the primary
    defence: the fan-out a fixture run resolves is the substitute `_make_repo` installs, so
    the live module is not reachable from inside a fixture at all. Whether those variables
    actually close the LIVE fan-out is measured, with a positive control, by
    `test_the_mutes_close_the_live_fan_out_and_every_fixture_sets_them`; whether a run reaches
    a channel process at all is measured by
    `test_the_announcement_tests_reach_neither_systemd_cat_nor_notify_send`.

    (b) `IV_METRICS_ANNOUNCE` — the recorder's own mute — is NOT among them, and
    `_announce_enabled()` reads it from the environment with no default other than "on". If it
    were set, every clause-3 assertion would pass while sending nothing. So the mute is run
    here to show what it does and does not cost: the announcement stops, exit 2 and the stored
    `breach` field survive, and stderr says both that nothing was announced and which variable
    did it. A silent return would be indistinguishable, in the run record, from a night that
    quietly decided not to alert.
    """
    env = _announcing_env(tmp_path, tmp_path / "lloyd")
    assert env["LLOYD_JOURNAL_ALERTS"] == "0"
    assert env["LLOYD_DESKTOP_ALERTS"] == "0"
    assert "IV_METRICS_ANNOUNCE" not in env, (
        "the recorder's own mute must be absent from every announcing test; set, it would "
        "satisfy 'a starting breach announces' by announcing nothing")
    # The positive control first: the environment above, nothing added, one chain.
    on = tmp_path / "unmuted"
    repo_on = _fanout_check(on)
    per_night, codes, _stored, _last = _nights(
        on, rates=[0.06, 0.06, 0.06], out=on / "iv-metrics.jsonl", repo=repo_on)
    assert per_night == [0, 0, 1], (
        f"with the mute unset the breach announced {per_night} times; clause 3 is the "
        "assertion that this absence is load-bearing, not decorative")

    # The negative control: the identical chain with ONLY the mute added, in its own fixture
    # so the receipt file cannot be shared. Mutating one variable and comparing two runs is
    # what makes the mute the difference rather than the fixture.
    off = tmp_path / "muted"
    repo_off = _fanout_check(off)
    per_night, codes, stored, last_run = _nights(
        off, rates=[0.06, 0.06, 0.06], out=off / "iv-metrics.jsonl", repo=repo_off,
        env_extra={"IV_METRICS_ANNOUNCE": "0"})
    assert codes == [0, 0, 2], (
        f"with the mute set the exit codes were {codes}, expected [0, 0, 2] — muting the "
        "alert must not mute the verdict")
    assert per_night == [0, 0, 0], (
        f"the mute let {per_night} messages through; it has to return before a notifier is "
        "constructed, because an announce that fires and is then discounted still puts a "
        "toast in the room")
    assert bool(stored[-1].get("breach")) is True, (
        "the row still carries the verdict, so the next night knows it was inside a breach "
        "it was never allowed to announce")
    assert "breach NOT announced" in last_run.stderr, (
        "the mute is LOUD: a silent return is indistinguishable, in the run record, from a "
        f"night that decided not to announce\nstderr: {last_run.stderr!r}")
    assert "IV_METRICS_ANNOUNCE" in last_run.stderr, (
        "and it names the variable, so a reader can tell a deliberate mute from a broken "
        f"fan-out\nstderr: {last_run.stderr!r}")


def test_the_announcement_tests_reach_neither_systemd_cat_nor_notify_send(tmp_path):
    """Clause 5, measured as invocations: a run that DOES announce starts no channel process.

    The refused first version of this guard asserted `"systemd-cat" not in RECORDING_FANOUT` —
    a string authored four hundred lines above in this same file, which could only fail if
    someone edited that literal. It passed in full on 2026-09-20 while the generic `_make_repo`
    fixture was copying the REAL `notify.py` into its fake home and 23 breach lines from 23
    distinct PIDs landed in the host journal (`journalctl --no-pager --since 2026-09-19 |
    grep -c dropped-verdict`) — 23 warning toasts about a breach that had not happened. A check
    that reads only its own fixture cannot see the other fixture, which is the pattern this
    file's own catalogue already names twice.

    So measure invocations instead, over a PATH of decoy binaries whose only behaviour is to
    record that they ran. The positive control is
    `test_the_mutes_close_the_live_fan_out_and_every_fixture_sets_them`: the same decoys under
    the live `Notifier.announce` DO get invoked, so a zero here is a verdict and not an artefact
    of a missing file or a mangled PATH — the denominator this file's clause-7 lesson says to
    print beside the numerator. And the run under test MUST announce, asserted before the zero:
    a run that alerted nobody would produce the same zero and prove the opposite of the clause.

    The last assertion is the structural half: what protects the machine is not the spelling of
    the substitute but that the fan-out a fixture installs has no way to start a process at all.
    Every channel in the live module is a `subprocess.run`, so that property fails the day a real
    channel call is added to a fixture fan-out, however the new command is spelled — and it
    cannot be satisfied by pointing at a file other than the one the runs executed.
    """
    room = tmp_path / "room"
    room.mkdir()
    bindir, hits = _room_bin(tmp_path)
    out = room / "iv-metrics.jsonl"
    repo = _fanout_check(room)
    # PATH and ROOM_HITS are the only additions: every other variable is the same
    # `_announcing_env` the clause-2/3/4 runs use, so this is that run and not a new one.
    per_night, codes, _stored, last_run = _nights(
        room, rates=[0.06, 0.06, 0.06], out=out, repo=repo,
        env_extra={"PATH": f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin",
                   "ROOM_HITS": str(hits)})
    assert codes == [0, 0, 2], f"exit codes were {codes}, expected [0, 0, 2]: {last_run.stderr}"
    assert sum(per_night) == 1, (
        f"the run recorded {sum(per_night)} announcements; the zero below only means "
        "'isolated' if something was actually announced through the fan-out")
    assert not hits.is_file() or not hits.read_text(encoding="utf-8").strip(), (
        "an announcing run invoked a real channel binary while the suite believed it was "
        f"recording instead: {hits.read_text() if hits.is_file() else ''}")

    fan_out = (repo / "agent-services" / "guardian" / "notify.py").read_text(encoding="utf-8")
    assert fan_out == RECORDING_FANOUT, (
        "the fan-out in the fixture is not the source reasoned about below, so anything asserted "
        "of it is a claim about a file the runs never executed")
    spawnable = [tok for tok in ("import subprocess", "Popen", "os.system", "os.exec",
                                 "os.spawn", "os.fork") if tok in fan_out]
    assert not spawnable, (
        f"the fan-out the fixture installs can start a process ({spawnable}), so 'no channel "
        "binary is reached' is no longer a property of the code that runs — an environment "
        "variable would be the only thing left between a fixture breach and the host journal, "
        "which is exactly the arrangement that alerted the machine on 2026-09-20")


#: The driver the clause-5 proof runs: the LIVE `Notifier.announce`, in a subprocess, over
#: the same keyword-free positional route and the same `level="warning"` that
#: `announce_breach` uses. Nothing here fakes the fan-out — the whole point is that the real
#: one is inert under the mutes and live without them.
_LIVE_ANNOUNCE_DRIVER = '''
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import notify
state = Path(sys.argv[2])
state.mkdir(parents=True, exist_ok=True)
notifier = notify.Notifier(ledger=state / "ledger.jsonl", state_dir=state,
                           vault_root=sys.argv[3], voice=False)
print(notifier.announce("IV metrics: clause-5 probe", "probe body", level="warning"))
'''


def _room_bin(tmp_path: Path) -> tuple[Path, Path]:
    """Executables named `systemd-cat` and `notify-send` that only record being run.

    The decoys are what make the clause-5 guard able to fail. The alternatives each answer
    nothing on this machine: grepping the fixture's own source asserts one literal against
    another literal authored in the same file, and `shutil.which` finds the real binaries
    because this box has both installed — so the only observable is whether a process
    invokes those names, and the only way to observe it is to be the thing it invokes.
    Decoys go on the FRONT of `PATH`, so the machine's real binaries are never run.
    """
    bindir = tmp_path / "room-bin"
    bindir.mkdir(parents=True, exist_ok=True)
    hits = tmp_path / "room-hits.txt"
    hits.touch()
    for name in LIVE_CHANNEL_BINARIES:
        script = bindir / name
        # Built as a concatenation, not an f-string: the shell needs `${VAR}` and an
        # f-string would eat the braces.
        script.write_text("#!/bin/sh\n"
                          "printf '%s\\n' '" + name + " $*' >> \"$ROOM_HITS\"\n",
                          encoding="utf-8")
        script.chmod(0o755)
    return bindir, hits


def test_the_mutes_close_the_live_fan_out_and_every_fixture_sets_them(tmp_path):
    """The clause-5 guard, run across a real process boundary in both directions.

    The first version of this check asserted that the string `systemd-cat` did not appear in
    a `notify.py` that this same file writes. That assertion cannot fail — the literal and
    the thing searched are both authored here, so editing one edits the other — and it sat
    green while the fixture builder copied the LIVE `notify.py` for every other test in the
    suite, whose breaching rows alerted for real: 23 lines into the host journal from 23
    distinct PIDs on 2026-09-20, a count `journalctl --no-pager --since 2026-09-19 |
    grep -c dropped-verdict` still gives. What was missing was the room. So this test puts
    the room there, as two decoy executables on the front of `PATH` named `systemd-cat` and
    `notify-send`, each of which only records that it was invoked. `shutil.which` cannot
    answer this question on this machine — both binaries are installed, so "would it have
    found them" is always yes —
    and reading the fixture's source answers nothing, which is exactly what just happened.

    Three claims, in this order:

    - **Positive control.** The live `Notifier.announce`, run as a subprocess with the mutes
      unset and a session bus present, reaches for both binaries. Without this the zero below
      is just a zero, and the class of bug this whole item is written about is a guard whose
      input is missing (`knowledge/software/guardian-data-damage-false-trip.md`).
    - **The mutes close it.** The same subprocess with `_room_mutes()` invokes neither. The
      door is closed by those variables, not by a sandbox that was inert anyway.
    - **Every fixture has them.** `_env` and `_announcing_env` both carry them, checked on
      the dicts the helpers return rather than on the source that builds them — the seam was
      two fixture builders disagreeing, so the guard is on the answer, not on the prose.
    """
    bindir, hits = _room_bin(tmp_path)
    # The LIVE fan-out, copied verbatim into a checkout of its own. Deliberately NOT
    # `_fanout_check`: this test's subject is the module that reaches the room, so it gets no
    # substitute at all.
    guardian = tmp_path / "live-guardian"
    guardian.mkdir()
    shutil.copy2(GUARDIAN / "notify.py", guardian / "notify.py")
    # `notify.py` is not self-contained since #1887: it imports `daily_note`, the
    # shared fresh-daily-note header, as a SIBLING module (`agent-services` is not a
    # package). Copying `notify.py` alone therefore produced a fake deployment the
    # machine never has — `agent-services/bin/guardian-stage.sh` copies `*.py`, so the
    # pinned snapshot at ~/.local/state/lloyd-guardian/bin always holds both files, and
    # this fixture claims to reproduce that layout. Carried from the source rather than
    # named, so the next sibling `notify.py` grows travels with it automatically and the
    # fake layout cannot lag the real one again.
    import ast as _ast
    _siblings = set()
    for _n in _ast.walk(_ast.parse((GUARDIAN / "notify.py").read_text())):
        if isinstance(_n, _ast.Import):
            _siblings |= {a.name.split(".")[0] for a in _n.names}
        elif getattr(_n, "module", None) and getattr(_n, "level", 1) == 0:
            _siblings.add(_n.module.split(".")[0])
    for _mod in sorted(_siblings):
        _src = GUARDIAN / f"{_mod}.py"
        if _src.is_file():
            shutil.copy2(_src, guardian / _src.name)
    driver = tmp_path / "live_announce_driver.py"
    driver.write_text(_LIVE_ANNOUNCE_DRIVER, encoding="utf-8")

    def announce_live(extra_env: dict) -> list[str]:
        hits.write_text("", encoding="utf-8")
        run = subprocess.run(
            [sys.executable, str(driver), str(guardian), str(tmp_path / "state"),
             str(tmp_path / "vault")],
            capture_output=True, text=True, timeout=90,
            env={"PATH": f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin",
                 "HOME": str(tmp_path), "ROOM_HITS": str(hits), **extra_env})
        assert run.returncode == 0, f"live announce driver died: {run.stderr[-400:]}"
        return [ln for ln in hits.read_text(encoding="utf-8").splitlines() if ln.strip()]

    # The two binaries this test guards are the two the live channels shell out to — read out
    # of the live module, so a channel renamed or swapped re-pins `LIVE_CHANNEL_BINARIES`
    # rather than leaving this test guarding names nobody calls.
    live = _real_notify_module()
    for method, binary in zip(("_journal", "_desktop"), LIVE_CHANNEL_BINARIES):
        assert binary in inspect.getsource(getattr(live.Notifier, method)), (
            f"the live {method} no longer runs `{binary}`; LIVE_CHANNEL_BINARIES is guarding "
            "a name that is not the room, and this test proves nothing about the real one")

    # ── positive control: door open, the fan-out reaches the room.
    open_hits = announce_live({"DBUS_SESSION_BUS_ADDRESS": "/tmp/definitely-not-a-bus"})
    assert sorted(ln.split()[0] for ln in open_hits) == sorted(LIVE_CHANNEL_BINARIES), (
        "expected the LIVE fan-out to invoke both room binaries with the mutes unset — that "
        f"control is what makes the closed case below evidence; got {open_hits!r}. Either "
        "the channels changed shape or this test stopped exercising them: rewrite it, do not "
        "leave it green on an input it cannot read")

    # ── the same call, the same decoys, with clause 5's mutes: nothing reaches the room.
    assert announce_live(_room_mutes()) == [], (
        "the live fan-out reached the room WITH the mutes set — clause 5 is a mute that does "
        f"not mute, and every announcement test in this file is unguarded: {open_hits!r}")

    # ── and both fixture environments the suite actually hands to a subprocess carry them.
    for label, env in (("_env", _env(tmp_path / "home-a")),
                       ("_announcing_env",
                        _announcing_env(tmp_path / "home-b", _make_repo(tmp_path / "l2")))):
        missing = [name for name in ROOM_MUTE_VARS if env.get(name) != "0"]
        assert not missing, (
            f"{label} does not mute {missing}, so a fixture subprocess fans out into the "
            "machine's journal and desktop — which is the 2026-09-20 accident: 20 breach "
            "lines, 32 PIDs, for a condition that never happened")
        assert env.get("DBUS_SESSION_BUS_ADDRESS") == "", (
            f"{label} leaves a session bus present for `_desktop`, the one channel "
            "`LLOYD_DESKTOP_ALERTS` alone would not have closed")


# ── #995 clause 4: the grader's new per-call keys must not move this seam ─────
#
# `iv_grade.py` now also reports p50/p90/p99 of `latency_ms` per call, because its
# one printed latency figure was a per-turn SUM and #458 read it as a round-trip
# ("25.8 s/turn against a 12 s deadline"). The SUM's JSON key is this recorder's
# input — `iv_metrics_record.py:290` reads `cost["observer_ms_per_turn"]` — so the
# naming fix had to happen on the PRINTED label, not in the payload. Two series
# rows already carry that key, and `tests/test_iv_metrics_series.py` fixtures it at
# `:520`, so a rename would break the trend at the seam and leave the archived rows
# unjoinable to the new ones. This test is the guard on that decision, run across
# the real pipe.
#
# #4345 added the OTHER half at the same seam: `_row` also copies the four
# per-call keys now, so this test guards two things at once — the SUM keeps its
# name and its value, and the round-trip keys arrive with the grader's values.
# Until then the recorder was the only writer of the series and it dropped them,
# which is why the item could not be measured from any row ever written.


def test_the_percentile_keys_leave_the_recorder_row_intact(tmp_path):
    """The documented pipe still appends one row, and `observer_ms_per_turn` is
    still its name and its value, while the grader adds the per-call keys beside it.

    Fixture: two completed calls, 100 ms and 300 ms, in one turn each — so the
    grader's SUM is (100+300)/2 = 200 per turn while its per-call percentiles over
    the same two rows are p50 100 / p90 300 / p99 300 (nearest-rank over n = 2).
    The two numbers differing by 2× in one fixture is the point: the row keeps the
    SUM, the new keys carry the round-trip, and neither is quietly redefined into
    the other. Run as a real `bash -c` pipe with the fixture `HOME`, exactly like
    every other end-to-end test in this file.

    #4345 clause 1 extends it: the four per-call keys are asserted ON THE ROW with
    the fixture's values (n 2, p50 100, p90 300, p99 300), not merely present in
    the grader's payload. Before that clause the row could lack every one of them
    while this test stayed green, which is exactly how the series ended up with 69
    rows and no per-call latency in any of them.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [
        {"created_at": NOW_LOCAL - datetime.timedelta(hours=3), "latency_ms": 100},
        {"created_at": NOW_LOCAL - datetime.timedelta(hours=2), "latency_ms": 300},
    ])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    since = _iso(NOW_LOCAL - datetime.timedelta(hours=26))

    result = _call(since=since, repo=repo, out=out, extra=["--hours 26"])

    assert result.returncode == 0, (result.returncode, result.stderr[:400])
    rows = _rows_of(out)
    assert len(rows) == 1, f"the pipe appended {len(rows)} rows, expected 1"
    row = rows[0]
    assert row["llm_calls"] == 2, row
    assert row["observer_ms_per_turn"] == 200, (
        "the persisted SUM moved — either the grader redefined its key or the "
        f"recorder stopped reading it: {row['observer_ms_per_turn']!r}")
    assert "observer_ms_summed_per_turn" not in row, (
        "the persisted key was renamed; the archived rows in "
        "_pipeline/reflection/iv-metrics.jsonl would no longer join to the new ones")

    # #4345 clause 1, asserted ON THE ROW rather than in the grader's payload: the
    # four per-call keys are in the series file now, with the fixture's own values,
    # beside the SUM that keeps its separate meaning. `latency_ms_per_call_n` 2 is
    # the two LLM calls in `_STANDARD_OBS`, and nearest-rank over n=2 gives p50 100
    # (rank 1) and 300 for both p90 and p99 (rank 2). Before this clause none of
    # these keys reached the row at all — 69 nightly rows carried
    # `observer_ms_per_turn` and no round-trip figure in any of them — so an assert
    # that only re-ran the grader could not tell the recorder's silence from the
    # grader's, which is how the gap survived #995 by seven weeks.
    for key, want in (("latency_ms_per_call_n", 2),
                      ("latency_ms_per_call_p50", 100),
                      ("latency_ms_per_call_p90", 300),
                      ("latency_ms_per_call_p99", 300)):
        assert key in row, f"{key} never reached the series: {sorted(row)}"
        assert row[key] == want, f"{key}={row[key]!r}, the grader says {want!r}"

    # The grader, same fixture and same bound, on its own — the row must agree with
    # the grader key for key, and the two views of one fixture must agree on the
    # SUM. `sys.executable` rather than the pipe's
    # `python3` because this call only reads keys; the pipe above is what pins the
    # interpreter a scheduled run actually gets.
    graded = subprocess.run(
        [sys.executable, str(repo / "scripts" / "iv_grade.py"),
         "--json", "--since", since],
        capture_output=True, text=True, check=False, cwd=str(repo))
    assert graded.returncode == 0, graded.stderr[:400]
    cost = json.loads(graded.stdout)["cost"]
    assert cost["observer_ms_per_turn"] == row["observer_ms_per_turn"] == 200, cost
    assert cost["latency_ms_per_call_n"] == 2, cost
    assert (cost["latency_ms_per_call_p50"], cost["latency_ms_per_call_p90"],
            cost["latency_ms_per_call_p99"]) == (100, 300, 300), cost


# ── #1874: the miss_rate denominator reaches the row ──────────────────────────

#: One grader report, the shape `iv_grade.py` builds: `_grade_terminal_noops`
#: returns at `:273-276` as `{"terminal_noops_with_a_following_user_message":
#: checked, "followed_by_correction": missed, "miss_rate": round(missed/checked, 3)
#: if checked else None, "miss_examples": [...]}`. 2 of 50 calls dropped at the
#: 12.0 s deadline; 1 of 4 checked terminal noops was followed by a correction.
_REPORT_1874 = {
    "scope": {"session": "all", "since": "2026-09-29T01:00:00",
              "first": "2026-09-29T01:04:11", "last": "2026-09-30T02:59:02"},
    "cost": {"observations": 120, "turns": 40, "llm_calls": 50,
             "input_tokens_per_turn": 8100, "observer_ms_per_turn": 412,
             "models": {"primary": 50},
             "errors": {"timeout after 12.0s": 2}},
    "precision_proxy": {"landed_rate": 0.955, "stranded": 3},
    "recall_proxy": {"terminal_noops_with_a_following_user_message": 4,
                     "followed_by_correction": 1, "miss_rate": 0.25,
                     "miss_examples": []},
}

#: The keys `_row` emitted before #1874, read off the shipped dict at base
#: 8cdf9d16 (`since`…`models`, `recorded_at`). Clause 3 is "purely additive", so
#: the row's key set must be exactly this set plus the two new counts.
_KEYS_BEFORE_1874 = {
    "since", "until", "window_hours", "first", "last", "observations", "turns",
    "llm_calls", "dropped_verdicts", "timeout_by_deadline", "error_total",
    "dropped_rate", "landed_rate", "miss_rate", "observer_ms_per_turn",
    "input_tokens_per_turn", "threshold", "threshold_source", "window_rows",
    "flagged", "models", "recorded_at",
}

#: What #4345 adds on top: the grader's four per-call figures, and the bound they
#: are read against stated three ways (the value, its source, the verdict). Named
#: separately rather than folded into the set above because the comment there is
#: #1874's clause-3 claim about the row AT that time, and rewriting it would make
#: this file cite a change as the guard for a later one.
_KEYS_ADDED_BY_4345 = {
    "latency_ms_per_call_n", "latency_ms_per_call_p50", "latency_ms_per_call_p90",
    "latency_ms_per_call_p99", "sync_deadline_ms", "sync_deadline_source",
    "latency_p90_over_sync_deadline",
}

#: What #4673 adds: the same four per-call figures over the SYNCHRONOUS path alone
#: (the grader's last-LLM-call-of-each-turn population), which is the figure
#: `latency_p90_over_sync_deadline` is now ruled on. #4345's seven keys keep their
#: names and their values — the blended four stay the published trend and the
#: population `async_timeout_seconds` is read against — and only which p90 the flag
#: subtracts changed. Kept as its own set for the same reason as the one above: the
#: comment there is #1874's claim about the row at #1874's time.
_KEYS_ADDED_BY_4673 = {
    "sync_latency_ms_per_call_n", "sync_latency_ms_per_call_p50",
    "sync_latency_ms_per_call_p90", "sync_latency_ms_per_call_p99",
}


def _row_1874(report: dict) -> dict:
    return iv_metrics_record._row(report, window_hours=26.0,
                                  threshold=RULED_BOUND,
                                  threshold_source="default", window_rows=7)


def test_row_stores_the_two_miss_counts_the_grader_emits():
    """#1874 clause 1: the counts beside the ratio become row fields.

    `recall_proxy` of 4 checked / 1 corrected / 0.25 emits `miss_checked` 4 and
    `miss_corrected` 1, both plain `int`s — the numbers `iv_grade.py:273-276`
    already computed and `_row` used to drop, keeping only `miss_rate`.
    """
    row = _row_1874(_REPORT_1874)
    assert row["miss_checked"] == 4, row.get("miss_checked")
    assert row["miss_corrected"] == 1, row.get("miss_corrected")
    for key in ("miss_checked", "miss_corrected"):
        assert type(row[key]) is int, f"{key}={row[key]!r} is not an int"
    assert row["miss_rate"] == pytest.approx(0.25)


def test_miss_rate_is_null_in_the_row_exactly_when_nothing_was_checked():
    """#1874 clause 2: the iff the null ratio could not carry on its own.

    With `terminal_noops_with_a_following_user_message: 0` and
    `miss_rate: None` the row reads `miss_checked == 0`, `miss_corrected == 0` and
    `miss_rate is None`; with the count at 4 the rate is a number. Asserted in both
    directions over both rows, because the failure this field exists to prevent is
    a null that means two different things — the last four live rows each pair
    `miss_rate: null` with a *scored* `landed_rate` and 164-1118 `llm_calls`.
    """
    unmeasured = _row_1874({**_REPORT_1874, "recall_proxy": {
        "terminal_noops_with_a_following_user_message": 0,
        "followed_by_correction": 0, "miss_rate": None, "miss_examples": []}})
    measured = _row_1874(_REPORT_1874)

    assert unmeasured["miss_checked"] == 0
    assert unmeasured["miss_corrected"] == 0
    assert unmeasured["miss_rate"] is None
    assert isinstance(measured["miss_rate"], float)

    for label, row in (("unmeasured", unmeasured), ("measured", measured)):
        assert (row["miss_rate"] is None) == (row["miss_checked"] == 0), (
            f"{label}: miss_rate={row['miss_rate']!r} with "
            f"miss_checked={row['miss_checked']!r} breaks the iff")


def test_the_miss_counts_are_added_without_changing_any_existing_field():
    """#1874 clause 3: additive means every old key keeps its name and its value.

    The golden half is the value each field of `_REPORT_1874` had before the
    change: 2 dropped of 50 calls = 0.04, `landed_rate` 0.955, `flagged` False
    against the ruled 0.05 bound. The key set must be the pre-#1874 set plus
    exactly `miss_checked` and `miss_corrected` — a renamed or dropped field, or a
    third field riding along, goes red here.

    The one edit #4345 made to this assertion is its right-hand side, and nothing on
    the left: `_row` now also copies the grader's per-call latency keys and their
    bound, so the set is `_KEYS_BEFORE_1874` + #1874's two counts +
    `_KEYS_ADDED_BY_4345`, still an exact equality — a field riding along beyond
    those still goes red, which is the clause #1874 filed and #4345 keeps
    ("additive means every old key keeps its name and its value"). #4345's own
    clause 1 is "add the four keys beside `observer_ms_per_turn`", and this is the
    test that would catch it silently renaming the SUM while doing so.

    The behavioural half is that the alert path cannot see the new fields: two
    rows differing only in the two counts (same 0.25 ratio, 4/1 against 400/100)
    agree on `flagged`, and `breach_basis` is computed from `dropped_rate` and
    `window_rows` alone.
    """
    row = _row_1874(_REPORT_1874)
    assert set(row) == (_KEYS_BEFORE_1874 | {"miss_checked", "miss_corrected"}
                        | _KEYS_ADDED_BY_4345 | _KEYS_ADDED_BY_4673), (
        f"extra={set(row) - _KEYS_BEFORE_1874}, "
        f"missing={(_KEYS_BEFORE_1874 | _KEYS_ADDED_BY_4345 | _KEYS_ADDED_BY_4673)
                   - set(row)}")
    # #4673's four arrive on a report that never carried them, and they arrive the way
    # #4345's arrive on the same report: the count through `_count` (so 0, the int the
    # recorder always stores for an absent count) and each percentile as null, never a
    # 0 ms that would read back as the fastest terminal review on record.
    for key in ("sync_latency_ms_per_call_p50", "sync_latency_ms_per_call_p90",
                "sync_latency_ms_per_call_p99"):
        assert row[key] is None, f"{key}={row[key]!r} fabricated a figure"
    assert row["sync_latency_ms_per_call_n"] == 0, row["sync_latency_ms_per_call_n"]

    expected = {
        "window_hours": 26.0,
        "observations": 120, "turns": 40, "llm_calls": 50,
        "dropped_verdicts": 2, "timeout_by_deadline": {"timeout after 12.0s": 2},
        "error_total": 2, "dropped_rate": pytest.approx(0.04),
        "landed_rate": pytest.approx(0.955), "miss_rate": pytest.approx(0.25),
        "observer_ms_per_turn": 412, "input_tokens_per_turn": 8100,
        "threshold": pytest.approx(RULED_BOUND), "threshold_source": "default",
        "window_rows": 7, "flagged": False, "models": ["primary"],
    }
    for key, want in expected.items():
        assert row[key] == want, f"{key}: {row[key]!r} != {want!r}"
    # The three window stamps are the only golden values #2654 moved, and they move by
    # their zone marker and nothing else. The report above is still naive local on
    # purpose — `iv_grade.py:445-449` echoes `--since` and `created_at` verbatim, and that
    # local-naive window filter is out of #2654's scope — so the row's values are those
    # same instants with this box's offset appended. #1874's own clause stays intact: a
    # renamed key or a shifted ratio goes red in the two asserts above, and a moved
    # INSTANT (the wrong fix, which would shift the window by the offset) goes red here.
    for key, naive in (("since", "2026-09-29T01:00:00"),
                       ("first", "2026-09-29T01:04:11"),
                       ("last", "2026-09-30T02:59:02")):
        # Both halves, because each catches a different wrong fix. Exact digits: an
        # append-only tag leaves the text in front of the marker untouched, so a
        # same-instant re-render (a UTC conversion, which would pass the instant assert
        # below) goes red here. Then the instant, which a bare markerless string or a
        # `+00:00` stamp on local digits would pass the digits test and fail.
        assert row[key].startswith(naive), (
            f"{key}: {row[key]!r} does not carry {naive!r}'s digits — #2654 names the zone, "
            f"it does not rewrite the value")
        assert _zone_bearing(row[key]) == _local_instant(naive), (
            f"{key}: {row[key]!r} is not the instant {naive} denotes on this box")
    # `until` and `recorded_at` are clock stamps, so their shape is what is
    # stable, not their value: the run's local instant naming its own offset for `until`
    # (#835 for the clock, #2654 for the marker), UTC for `recorded_at`.
    assert _near_local_now(row["until"]), row["until"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00",
                        row["recorded_at"]), row["recorded_at"]

    loud = _row_1874({**_REPORT_1874, "recall_proxy": {
        "terminal_noops_with_a_following_user_message": 400,
        "followed_by_correction": 100, "miss_rate": 0.25,
        "miss_examples": []}})
    assert loud["miss_checked"] == 400 and loud["miss_corrected"] == 100
    assert loud["flagged"] == row["flagged"] is False
    assert iv_metrics_record.breach_basis(row, [0.1] * 7) == (
        iv_metrics_record.breach_basis(loud, [0.1] * 7)) == [0.1] * 7 + [0.04]
    assert iv_metrics_record.over_bound(
        {"llm_calls": 50, "threshold": RULED_BOUND,
         "dropped_verdicts": 2}) is False


def test_a_series_of_rows_without_the_new_keys_still_reads_clean(tmp_path):
    """#1874 clause 4: rows written before the change keep their meaning.

    Nothing backfills, so the 17 live rows stay in the file without
    `miss_checked`/`miss_corrected` forever, and the reader that decides tonight's
    alert must not stumble over them. A seed row of exactly today's shape — one
    real appended row with the two new keys stripped, which is what a pre-#1874
    row is — yields the same `_prior_series` triple as the same file with them
    present (the reader reads `dropped_rate`, `threshold` and `window_rows`), and
    the row appended on top of it records `malformed_prior_rows == 0` for real,
    through the documented pipeline rather than a call into the helper.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [{"created_at": NOW_LOCAL - datetime.timedelta(hours=2)}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    since = _iso(NOW_LOCAL - datetime.timedelta(hours=26))

    first = _call(since=since, repo=repo, out=out, extra=["--hours 26"])
    assert first.returncode == 0, first.stderr
    shipped = _rows_of(out)[0]
    legacy = {k: v for k, v in shipped.items()
              if k not in ("miss_checked", "miss_corrected")}
    assert "miss_checked" not in legacy and "miss_rate" in legacy
    out.write_text(json.dumps(legacy) + "\n")

    keep = iv_metrics_record.DEFAULT_WINDOW_ROWS
    legacy_as_shipped = out.with_suffix(".withkeys")
    legacy_as_shipped.write_text(json.dumps(shipped) + "\n")
    assert (iv_metrics_record._prior_series(out, keep)
            == iv_metrics_record._prior_series(legacy_as_shipped, keep))
    rates, malformed, prior_breach = iv_metrics_record._prior_series(out, keep)
    assert malformed == 0, "a legacy-shaped row is not a malformed row"
    assert rates == ([shipped["dropped_rate"]]
                     if shipped["dropped_rate"] is not None else [])
    assert prior_breach is False

    second = _call(since=since, repo=repo, out=out, extra=["--hours 26"])
    assert second.returncode == 0, second.stderr
    rows = _rows_of(out)
    assert len(rows) == 2, rows
    assert rows[0] == legacy, "the older row is appended to, never rewritten"
    assert rows[1]["malformed_prior_rows"] == 0, rows[1]["malformed_prior_rows"]
    assert ("miss_checked" in rows[1] and "miss_corrected" in rows[1]), rows[1]

    # And `_prior_breaching` still re-derives a breach from a legacy row's own
    # `threshold`/`window_rows`: three priors at 0.20 plus a 0.30 newest row is a
    # median of 0.2 over four rates, over the ruled 0.05 bound, with no new key
    # anywhere in the file.
    breaching = out.with_suffix(".breach")
    with breaching.open("w", encoding="utf-8") as fh:
        for _ in range(3):
            fh.write(json.dumps({"since": "h", "dropped_rate": 0.20}) + "\n")
        fh.write(json.dumps({"since": "b", "dropped_rate": 0.30,
                             "threshold": RULED_BOUND,
                             "window_rows": 7}) + "\n")
    assert iv_metrics_record._prior_series(breaching, keep)[2] is True


def test_the_newly_appended_row_carries_all_three_miss_fields(tmp_path):
    """The seam the item turns on, end to end: grader stdout to jsonl line.

    The two counts are only worth storing if they survive the documented pipe
    (`iv_grade.py --json | iv_metrics_record.py`), so this runs it as two real
    processes over a fixture `usage.db` with no session transcripts: the grader
    checked nothing, so the newest row reads `miss_checked == 0`,
    `miss_corrected == 0` and `miss_rate: null` — the ambiguous null now carrying
    its own reason — while all three keys are present.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, [{"created_at": NOW_LOCAL - datetime.timedelta(hours=2),
                     "trigger": "result", "action": "noop"}])
    out = repo / "_pipeline" / "reflection" / "iv-metrics.jsonl"

    result = _call(since=_iso(NOW_LOCAL - datetime.timedelta(hours=26)),
                   repo=repo, out=out, extra=["--hours 26"])

    assert result.returncode == 0, result.stderr
    row = _rows_of(out)[-1]
    assert {"miss_checked", "miss_corrected", "miss_rate"} <= set(row), row
    assert row["miss_checked"] == 0 and row["miss_corrected"] == 0
    assert row["miss_rate"] is None
    assert (row["miss_rate"] is None) == (row["miss_checked"] == 0)


# ---------------------------------------------------------------------------
# #4216 — the R2 cost prediction is closed as a measurement, in its own unit
# ---------------------------------------------------------------------------

#: The live architecture doc — the repo's, not `~/obsidian/architecture/inner-voice.md`,
#: which is a divergent 2026-08-24 fork whose `## Verification` is a test list carrying
#: no R2 prediction at all.
ARCH_DOC = ROOT / "architecture" / "inner-voice.md"

#: The three newest rows of `~/obsidian/knowledge/inner-voice/iv-metrics.jsonl` as they
#: stood on 2026-11-17, as `(date, turns, llm_calls, input_tokens_per_turn)`, read per row
#: with `recorded_at, input_tokens_per_turn, turns, llm_calls`. A FROZEN snapshot and not
#: the live file on purpose: the nightly mirrors a new row the same day, so a test that
#: recomputed the doc's band from the live series would redden on schedule while pinning
#: nothing — #4216's own note is that a doc line quoting a moving series cannot be pinned
#: by a pre-landing test. What IS pinned here is the relation between the figures the doc
#: quotes and these rows.
ROWS_4216 = [
    ("2026-11-15", 7, 17, 26339),
    ("2026-11-16", 207, 630, 32740),
    ("2026-11-17", 200, 635, 33135),
]


def _verification_section() -> str:
    """The body of the doc's `## Verification` section, up to the next `## ` heading.

    Scoped rather than whole-file because the clause is about that section's claim, and
    an assertion over the whole doc could be satisfied by a sentence that landed
    somewhere it is not read.
    """
    text = ARCH_DOC.read_text(encoding="utf-8")
    start = text.index("## Verification")
    rest = text[start + len("## Verification"):]
    end = rest.find("\n## ")
    return rest if end == -1 else rest[:end]


def _units_block() -> str:
    """The grader's `UNITS` docstring block, where the field is produced."""
    doc = ast.get_docstring(ast.parse(GRADER.read_text(encoding="utf-8")))
    assert doc, "iv_grade.py carries no module docstring to hold the units"
    return doc[doc.index("UNITS —"):doc.index("Usage:")]


def test_the_architecture_doc_states_measured_bands_instead_of_the_r2_prediction():
    """Clause 3: the forecast is paid, in the field it was written against.

    `## Verification` ended on "After R2 the nightly series should show
    `input_tokens_per_turn` and `observer_ms_per_turn` falling (predicted ~15–20k tokens
    a turn against ~62k)", and the 2026-11-17 arch review (`12c42607`) amended it to say
    out loud that the line had never been squared with the series — an open question
    handed to #4216. Seven weeks of rows had already passed the prediction by.

    What closes it is a measurement in ONE field, both sides. The same field
    (`input_tokens_per_turn`), read the same way (`scripts/iv_grade.py`'s cost block,
    copied verbatim by `scripts/iv_metrics_record.py`), gives 63,356 median across the 12
    rows dated 2026-09-14 → 2026-09-23 against 23,440 median across the 49 rows dated
    2026-09-26 → 2026-11-17: R2 landed a ~2.7x cut that still sits ABOVE the ~15–20k
    target, so the honest outcome is a miss with dates on it, not a passing check. The
    target band has to stay named in the section — "above it" means nothing without it —
    and so does the one row (`2026-09-25`) held out of both bands, or the split reads as
    a chosen cut.
    """
    section = _verification_section()

    for stale in ("should show",
                  "predicted ~15–20k tokens a turn against ~62k",
                  "open question, not a passing check"):
        assert stale not in section, (
            f"the section still carries {stale!r}, which is the unpaid forecast #4216 "
            "was filed to close out")

    assert "input_tokens_per_turn" in section, section
    assert "same field" in section, (
        "the two bands have to be said to come from one field — that is what makes "
        "comparing them legal, and it is the half the old line got wrong")
    assert "63,356" in section, section
    assert "2026-09-23" in section, section
    assert "23,440" in section and "49 rows" in section, section
    assert "2026-09-26" in section and "2026-11-17" in section, section
    assert "26,339" in section and "32,740" in section and "33,135" in section, section
    assert "15–20k" in section, (
        "the target band is no longer named, so the stated miss has no reference")
    assert "2026-09-25" in section, (
        "the row between the two bands is unmentioned, so the cut looks chosen")

    # ── #4344: the ruling on that miss is now MADE, so the section says so ─────────
    # #4216's owed entry settled on 2026-11-19 that the ~15–20k target is retired as a
    # contract — `input_tokens_per_turn` is half reviews-per-turn, so the band was
    # never a prompt measurement. A ruling that lives only in a ledger row is invisible
    # where the question was asked, and the sentence that asked it is the first thing a
    # fresh reader of this section reaches: it read "is owed separately (#4216)" for two
    # days after the ruling, which is the carried-forward owed claim that re-asks.
    assert "owed separately" not in section, (
        "the section defers a ruling that was rendered on 2026-11-19, so the next loop "
        "re-opens it (#4344)")
    assert "retired as a contract" in section, (
        "the retirement has to be stated, not implied by the band's absence — the band "
        "stays named above precisely so this says WHICH target is retired")
    assert "#4216, ruled 2026-11-19" in section, (
        "a ruling in a doc outlives its reason unless it is dated; #4216 exists because "
        "an undated moving quote did exactly that")
    assert "median 2.27" in section and "6.6–8.8k" in section, (
        "the retirement's arithmetic is the claim: reviews-per-turn 2.27 turns the band "
        "into 6.6–8.8k a review, which is why it was never a prompt measurement")
    assert "10,419 actually measured" in section, (
        "the implied-per-review half of the comparison is missing, so 'wrong denominator' "
        "is an assertion with no figure under it")
    assert "wrong denominator" in section and "neither a pass nor a miss" in section, (
        "the verdict on the 23,440 per-turn median has to be stated; leaving it "
        "unresolved is what let 'a measured miss' stand")
    for open_question in ("a measured miss", "which is what this section owes",
                          "Whether a 23,440 median"):
        assert open_question not in section, (
            f"the section still keeps the target question open with {open_question!r}, "
            "which is the wording #4344 was filed to retire")


def test_the_architecture_doc_carries_the_per_review_figure_and_its_reading():
    """Clause 4: the section says which of its two numbers can show a prompt change.

    `input_tokens_per_turn` divides the window's reviews by its turns, so it moves with
    reviews-per-turn as well as with prompt size — the per-review figure is the one that
    isolates the observer prompt, and it reads 25,991 median before R2 against 10,431
    after, flat since late September. Without that second number in the section a reader
    sees 26,339 → 33,135 across 2026-11-15 → -17 and writes "cost regression", which is
    the reading #4216 exists to make impossible.

    The formula is asserted in BOTH carriers — the doc and the grader's `UNITS` block —
    because one claim with two carriers that may drift apart is exactly the failure
    #2964 closed for the 583-events figure.
    """
    section = _verification_section()

    assert "10,431" in section and "25,991" in section, section
    assert "input_tokens_per_turn / (llm_calls/turns)" in section, section
    assert "reviews-per-turn" in section, section
    assert "not a prompt-cost regression" in section, (
        "the section still leaves the three-night rise uninterpreted, which is the "
        "reading a reader will otherwise take")
    assert "2.26" in section, (
        "reviews-per-turn is asserted to be steady across both bands; the measured "
        "median that says so has to be in the sentence that claims it")

    # ── #4344: with the per-TURN target retired, this per-review figure is what the
    # section polices, so it now carries the ruled cut — median, extremes, interquartile
    # range, and the dates of the rows they were measured over — plus the bound that
    # re-opens the target. Dated, deliberately: the docstring above records that an
    # earlier round edited the doc to match a NEWEST row, and #4216's whole subject was
    # figures true in no window. These 50 rows (2026-09-26 → 2026-11-19) do not advance
    # with the mirror — a later cut is a NEW dated sentence beside this one, and the
    # 49-row / 10,431 reading asserted above stays, so a reader can see that one row
    # moved the median by 12 tokens and moved no verdict.
    assert "per-review cost" in section and "polices" in section, (
        "nothing in the section names what it polices now that the per-turn band is "
        "retired, so the section reads as having stopped policing cost")
    assert "median 10,419 tokens a review" in section, (
        "the policed figure has no value: the ruled median is not in the section")
    assert "min 6,109 / max 10,936" in section and "10,162–10,658" in section, (
        "the extremes and the interquartile range are what make 10,419 a distribution "
        "rather than one row's reading, and they are the ruling's own numbers")
    assert "50 rows dated 2026-09-26 → 2026-11-19" in section, (
        "the ruled cut is undated, which is the exact failure #4216 was filed about")
    assert "Re-arm bound" in section, (
        "retiring a target with no bound to re-open it by silently stops policing the "
        "cost: there would be no reading that could ever restart the question")
    assert "13,000" in section and "8,000" in section, (
        "the bound has to be numbers a nightly row can be compared to, not 'worsens'")

    assert "input_tokens_per_turn / (llm_calls/turns)" in _units_block(), (
        "the doc states a derivation the code that produces the field does not, so the "
        "two carriers of the unit can drift")


def test_the_three_newest_rows_are_frequency_rising_and_cost_flat_and_the_doc_says_so():
    """The doc's reading, checked against the rows it names rather than its prose.

    Per review these three nights are 10,845 / 10,757 / 10,436 — a 1.04x spread — while
    per turn they run 26,339 / 32,740 / 33,135, a 1.26x spread, because turns went 7 →
    207 → 200 and reviews 17 → 630 → 635. So the rise the doc refuses to call a cost
    regression is arithmetic, not a judgement: this node holds that arithmetic, and
    reddens if the rows it quotes are restated in the doc without the same relation, or
    if the relation stops holding and the doc still says it does.
    """
    section = _verification_section()

    per_turn = [row[3] for row in ROWS_4216]
    per_review = [row[3] / (row[2] / row[1]) for row in ROWS_4216]
    assert max(per_turn) / min(per_turn) >= 1.2, per_turn
    assert max(per_review) / min(per_review) <= 1.1, [round(v) for v in per_review]

    for date, _, _, per_turn_value in ROWS_4216:
        assert f"{per_turn_value:,}" in section, (
            f"{date}'s row reads {per_turn_value:,} and the doc no longer says so")
    for value in per_review:
        assert f"{round(value):,}" in section, (
            f"one of these rows reads {round(value):,} tokens a review and the section "
            "does not print it, so the per-turn rise above has nothing to be flat "
            "against")
    assert ROWS_4216[0][0] in section, "the section must date the rows it quotes"


# ── #4345: the per-call percentiles reach the row, with the bound they mean ─────
#
# `iv_grade.py` has computed `latency_ms_per_call_n/p50/p90/p99` since #995 and `_row`
# copied exactly two cost fields, so the round-trip figures died at the recorder: the
# live series and its vault mirror each held 69 rows and 0 occurrences of the key on
# 2026-11-24, byte for byte identical. The mirror could not have done it
# (`part.write_bytes(source.read_bytes())` has no key list), which is why `#4345`
# moved the blame to `_row` in both this file and `architecture/inner-voice.md`.
#
# What the tests below hold, past "the keys are copied":
#
#   * null, never 0. A window with no completed call stores n 0 and three nulls,
#     because `_percentile` answers "nothing to measure" with None and a `0 ms` p50
#     would read back as the fastest night on record — #1874's denominator rule in a
#     field #1874 never named.
#   * the bound, or the number is meaningless. p90 is only slow or fast relative to
#     the observer's synchronous per-call deadline, so the recorder reads
#     `inner_voice.observer.timeout_seconds` through `app.config.CONFIG` and states
#     the value with its source the way `threshold`/`threshold_source` state theirs.
#     A fixture that raises that timeout with `$LLOYD_CONFIG_OVERLAY` therefore moves
#     the verdict with the observations untouched — which a millisecond literal typed
#     into the recorder could not do, and #458 is what happens when one is.
#
#: The bound the flag reads, stated at BOTH keys and with the branch key stated too.
#: #4345's fixture carried `timeout_seconds: 8` and no `thinking` key at all, which is
#: not a config anyone runs: `app/inner_voice/observer.py:_call_observer` defaults
#: `thinking` to True, so that fixture asked the recorder for the bound of a thinking
#: call and the only number in the file belonged to the non-thinking path. #4673 is
#: that defect in the shipped config, so a fixture now has to say which branch it
#: means before it can say what the bound is. Written here rather than copied from the
#: tracked `config.yaml` for the same reason #4345 wrote one: the test names its bound.
_OBSERVER_KEYS = "inner_voice:\n  observer:\n"
THINKING_DEADLINE_CONFIG = (
    _OBSERVER_KEYS + "    thinking: true\n    timeout_seconds: 8\n"
    "    thinking_timeout_seconds: 20\n")
#: The same two numbers with thinking off: the operative bound becomes the plain key's.
NON_THINKING_DEADLINE_CONFIG = (
    _OBSERVER_KEYS + "    thinking: false\n    timeout_seconds: 8\n"
    "    thinking_timeout_seconds: 20\n")
#: Thinking on with the thinking bound MISSING. `config.yaml` never ships this, but the
#: observer answers it from its own in-code default (`cfg.get("thinking_timeout_seconds",
#: 20)`), and the recorder must not: a bound it made up is unreadable in the series five
#: hundred rows on, so the row says it could not find the key instead of repeating a
#: number it found nowhere. The plain 8 s key is present in the same file and is NOT the
#: answer — that is the whole defect, one config write away from happening again.
THINKING_WITHOUT_BOUND_CONFIG = (
    _OBSERVER_KEYS + "    thinking: true\n    timeout_seconds: 8\n")
#: Thinking on with the thinking bound sitting at 8 s — the SAME number the plain key
#: carries. Two reasons. It is the number that makes the split fixture below straddle the
#: bound (sync p90 4,000 ms inside it, blended p90 9,000 ms outside), and it is the number
#: that makes the overlay test bite: raising `thinking_timeout_seconds` to 20 flips the
#: flag while `timeout_seconds: 8` sits unchanged in both rows, so a recorder still
#: reading the plain key could not produce the flip at all.
RAISED_FROM_DEADLINE_CONFIG = (
    _OBSERVER_KEYS + "    thinking: true\n    timeout_seconds: 8\n"
    "    thinking_timeout_seconds: 8\n")
RAISE_THINKING_BOUND_YAML = "inner_voice:\n  observer:\n    thinking_timeout_seconds: 20\n"

#: Ten completed round-trips, 1 s through 10 s, one per turn. `_percentile` is
#: nearest-rank, so over n = 10 the ranks are 5 / 9 / 10 and the trio is
#: p50 5,000 / p90 9,000 / p99 10,000 ms. p90 is 1,000 ms over the 8 s bound and
#: 11,000 ms under the 20 s one the overlay arm raises it to: one row, two verdicts,
#: and the only thing that moved is the bound.
ROUND_TRIP_LADDER_MS = [1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000, 9000, 10000]


def _make_config_repo(tmp_path: Path, config: str = THINKING_DEADLINE_CONFIG) -> Path:
    """A fixture repo that can answer the bound question — and answers it at `config`.

    `_make_repo`'s `app` chain is the grader's, which is stdlib-only by the rule in
    `tests/fixture_checkout.py`, and `app/config.py` is not in it and not stdlib-only:
    it imports `yaml` and `app.atomic_io`. A plain fixture repo therefore has no bound
    to read and the recorder stores a null flag naming that — the honest arm, tested
    on its own below. The tests that need a flag which DECIDES need the chain, and
    these three files are the whole of it (`app/paths.py` is already copied), so the
    bound under test is a value in a fixture `config.yaml` rather than the machine's.

    The default is the thinking config because that is the branch `config.yaml` ships
    and so the branch production is in; the tests that want the other arm pass it.
    """
    repo = _make_repo(tmp_path)
    for rel in ("app/config.py", "app/atomic_io.py"):
        shutil.copy2(ROOT / rel, repo / rel)
    (repo / "config.yaml").write_text(config, encoding="utf-8")
    return repo


def _ladder_rows() -> list[dict]:
    """The ten round-trips, spread across the 26-hour window the nightly asks for."""
    return [{"latency_ms": ms, "turn_id": f"trip{i}",
             "created_at": NOW_LOCAL - datetime.timedelta(hours=25 - i)}
            for i, ms in enumerate(ROUND_TRIP_LADDER_MS)]


#: Four turns of three calls each: two off-critical-path reviews at 9,000 ms and then
#: the terminal review at 1,000-4,000 ms. Insertion order is `sequence_in_turn` order in
#: `_make_db`, so the last row of each triple is that turn's last call — the synchronous
#: one.
#:
#: Blended, nearest-rank over all twelve (1,000 / 2,000 / 3,000 / 4,000 then eight
#: × 9,000): p50 rank 6 = 9,000, p90 rank 11 = 9,000, p99 rank 12 = 9,000. Over the
#: terminal calls alone (n 4): p50 2,000 / p90 4,000 / p99 4,000. The two populations are
#: 5,000 ms apart at p90 and straddle the 8,000 ms bound from opposite sides, which is
#: what makes the flag's choice of POPULATION observable rather than merely asserted: a
#: recorder still ruling on the blended p90 stores True at that bound, and one ruling on
#: the sync p90 stores False. Same rows, same grader run, one flag.
SPLIT_REVIEW_MS = 9000
SPLIT_TERMINAL_MS = [1000, 2000, 3000, 4000]


def _split_rows() -> list[dict]:
    """The twelve observations: six 9,000 ms reviews then a 1,000-4,000 ms terminal one.

    Spread over the 26-hour window so every row is inside any `--hours 26` bound, with
    `trigger` left at the helper's `assistant_message`: what makes a call the synchronous
    one here is its POSITION in the turn, which is the only separator
    `inner_voice_observations` carries — `_spawn` passes `async_call=` to the call and
    that never reaches the row.
    """
    rows = []
    for turn, terminal in enumerate(SPLIT_TERMINAL_MS):
        base = NOW_LOCAL - datetime.timedelta(hours=25 - turn * 3)
        rows.append({"latency_ms": SPLIT_REVIEW_MS, "turn_id": f"turn{turn}",
                     "created_at": base})
        rows.append({"latency_ms": SPLIT_REVIEW_MS, "turn_id": f"turn{turn}",
                     "created_at": base + datetime.timedelta(minutes=5)})
        rows.append({"latency_ms": terminal, "turn_id": f"turn{turn}",
                     "created_at": base + datetime.timedelta(minutes=10)})
    return rows


def _pipe_row(repo: Path, since: str, out: Path,
              extra_env: dict | None = None) -> dict:
    """The documented pipe over `repo`, returning the single row it appended.

    `--no-outcome-score` because the outcome scorer opens the session transcripts,
    which is another test's subject; everything the cost block reads is in the
    observations the fixture wrote.
    """
    env = _env(repo.parent)
    env.update(extra_env or {})
    result = _call(since=since, repo=repo, out=out,
                   extra=["--hours 26", "--no-outcome-score"], env=env)
    assert result.returncode == 0, (result.returncode, result.stderr[:400])
    rows = _rows_of(out)
    assert len(rows) == 1, f"expected one appended row, got {len(rows)}: {rows}"
    return rows[0]


def test_a_window_with_no_completed_call_stores_the_percentiles_as_null(tmp_path):
    """#4345 clause 2: n 0 with three nulls, and the flag null beside them.

    Two config-carrying fixture repos, one pipe each, both at the same 20 s thinking
    bound so a null below cannot be blamed on a missing config. #4673 re-based this
    node's `sync_deadline_ms` expectation from 8000 to 20000 and added the four
    sync-path keys to it: the fixture is the thinking branch `config.yaml` ships, and
    an all-error window is the one shape where BOTH populations are empty at once, so
    it is where the new keys' null rule belongs.

      * every observation errored — the shape `tests/test_iv_grade_latency.py`'s
        all-error node builds, and the reason percentiles exclude error rows at all:
        a failed call's latency is its own deadline cut-off, not a round-trip. The
        grader emits `latency_ms_per_call_n: 0` and None for each percentile.
      * the ten completed round-trips, where all four keys are numbers.

    Asserted in both directions because the failure is one-sided: storing 0 rather than
    null is what makes an unmeasurable night read as a fast one, which is the exact
    misreading #1874 rules out for ratios and #995 for percentiles. The bound is
    asserted present in the null row at the same time: a null flag with no bound beside
    it would be ambiguous between "nothing to measure" and "not over the bound".
    """
    unmeasured_repo = _make_config_repo(tmp_path / "unmeasured")
    _make_db(unmeasured_repo, [
        {"latency_ms": 12000, "error": "timeout after 8.0s", "turn_id": f"err{i}",
         "created_at": NOW_LOCAL - datetime.timedelta(hours=5 - i)}
        for i in range(2)])
    measured_repo = _make_config_repo(tmp_path / "measured")
    _make_db(measured_repo, _ladder_rows())
    since = _iso(NOW_LOCAL - datetime.timedelta(hours=26))

    unmeasured = _pipe_row(unmeasured_repo, since, unmeasured_repo / "unmeasured.jsonl")
    measured = _pipe_row(measured_repo, since, measured_repo / "measured.jsonl")

    assert unmeasured["latency_ms_per_call_n"] == 0, unmeasured
    assert type(unmeasured["latency_ms_per_call_n"]) is int, unmeasured
    for key in ("latency_ms_per_call_p50", "latency_ms_per_call_p90",
                "latency_ms_per_call_p99"):
        assert unmeasured[key] is None, (
            f"{key} stored {unmeasured[key]!r} over a window with no completed call; "
            "only null says 'nothing was measured' without also reading 'it was fast'")
    assert unmeasured["sync_deadline_ms"] == 20000, unmeasured["sync_deadline_source"]
    assert unmeasured["sync_deadline_source"] == (
        "inner_voice.observer.thinking_timeout_seconds"), unmeasured
    assert unmeasured["latency_p90_over_sync_deadline"] is None, (
        "a flag of False here would be a verdict on nothing; only None is honest")

    # #4673 clause 4's null half, on the same window: the sync population is empty when
    # every call errored, so its count is the int 0 and its three percentiles are null —
    # a stored 0 ms p90 would file this night as the fastest terminal review on record,
    # and a flag computed against a missing p90 would be a verdict on nothing.
    assert unmeasured["sync_latency_ms_per_call_n"] == 0, unmeasured
    assert type(unmeasured["sync_latency_ms_per_call_n"]) is int, unmeasured
    for key in ("sync_latency_ms_per_call_p50", "sync_latency_ms_per_call_p90",
                "sync_latency_ms_per_call_p99"):
        assert unmeasured[key] is None, (
            f"{key} stored {unmeasured[key]!r} over a window with no completed call")

    assert measured["latency_ms_per_call_n"] == 10, measured
    assert (measured["latency_ms_per_call_p50"], measured["latency_ms_per_call_p90"],
            measured["latency_ms_per_call_p99"]) == (5000, 9000, 10000), measured
    for key in ("latency_ms_per_call_n", "latency_ms_per_call_p50",
                "latency_ms_per_call_p90", "latency_ms_per_call_p99"):
        assert isinstance(measured[key], int) and not isinstance(measured[key], bool), (
            f"{key}={measured[key]!r} is not a number on a window that had calls")


def test_the_row_names_the_deadline_the_observer_actually_applies(tmp_path):
    """#4673 clause 1: `sync_deadline_source` names the key that answered, and the key
    that answers depends on `thinking` — which is the branch #4345 never reproduced.

    Three fixture configs, three pipes, identical observations:

      * `thinking: true` with `timeout_seconds: 8` and `thinking_timeout_seconds: 20` —
        the shape `config.yaml` ships. The row must carry 20,000 ms and name the THINKING
        key: `app/inner_voice/observer.py:_call_observer` computes
        `thinking = bool(cfg.get("thinking", True))` and takes the thinking timeout, so
        8,000 is a number no call reads.
      * the same file with `thinking: false`: 8,000 ms naming the plain key, because
        that is the only arm where it is operative.
      * the same file with `thinking: true` and NO thinking timeout at all: a null bound
        naming the thinking key. The observer answers that config with its own in-code
        default of 20 s; this script must not, because a fallback it invented is
        indistinguishable, five hundred rows on, from a bound somebody set.

    The third arm is the case #4345's fixtures never expressed — they carried
    `timeout_seconds` and no `thinking` key, which the observer's default resolves to the
    thinking branch with no value in it.
    """
    since = _iso(NOW_LOCAL - datetime.timedelta(hours=26))
    arms = {}
    for label, config in (("thinking", THINKING_DEADLINE_CONFIG),
                          ("non-thinking", NON_THINKING_DEADLINE_CONFIG),
                          ("thinking-unset-bound", THINKING_WITHOUT_BOUND_CONFIG)):
        repo = _make_config_repo(tmp_path / label)
        (repo / "config.yaml").write_text(config, encoding="utf-8")
        _make_db(repo, _ladder_rows())
        arms[label] = _pipe_row(repo, since, repo / f"{label}.jsonl")

    thinking = arms["thinking"]
    assert thinking["sync_deadline_ms"] == 20000, thinking
    assert thinking["sync_deadline_source"] == (
        "inner_voice.observer.thinking_timeout_seconds"), thinking
    assert thinking["latency_ms_per_call_p90"] == 9000, thinking
    assert thinking["latency_p90_over_sync_deadline"] is False, (
        "9,000 ms p90 is 11,000 ms inside the operative 20 s bound; a row calling that "
        "a breach is reading `timeout_seconds`, which thinking: true does not read")

    plain = arms["non-thinking"]
    assert plain["sync_deadline_ms"] == 8000, plain
    assert plain["sync_deadline_source"] == "inner_voice.observer.timeout_seconds", plain
    assert plain["latency_p90_over_sync_deadline"] is True, plain

    undecided = arms["thinking-unset-bound"]
    assert undecided["sync_deadline_ms"] is None, undecided
    assert undecided["latency_p90_over_sync_deadline"] is None, undecided
    assert "inner_voice.observer.thinking_timeout_seconds" in (
        undecided["sync_deadline_source"]), undecided["sync_deadline_source"]
    assert "inner_voice.observer.timeout_seconds" not in (
        undecided["sync_deadline_source"]), (
        "the row named the non-thinking key as the missing one: with thinking on, the "
        "key that is missing is the thinking one, and `timeout_seconds` is not a bound "
        "this config's calls would have used")

    # Clause 1's second sentence, checked in the source: neither bound may be typed into
    # the recorder, so the thinking arm is derived the same way #4345 ruled the plain arm
    # must be. #4345 pinned "8000"; the mistake it guards against is symmetric, and a
    # `20000` here would survive exactly as long as the thinking timeout stayed at 20.
    source = RECORDER.read_text(encoding="utf-8")
    assert "8000" not in source, source
    assert "20000" not in source, (
        "the recorder carries the thinking bound as a millisecond literal, so retuning "
        "`thinking_timeout_seconds` would leave every later row judging the flag against "
        "a deadline nobody set — the #4673 defect re-created one key over")


def test_the_p90_verdict_follows_the_bound_in_config_and_not_the_rows(tmp_path):
    """#4345 clause 3, re-based by #4673 clause 2: one unchanged p90, two bounds, two
    verdicts — and the bound that moves is the THINKING one.

    Same fixture, same observations, same output of the grader — two runs of the pipe,
    the second carrying `LLOYD_CONFIG_OVERLAY` raising `thinking_timeout_seconds` from 8
    to 20. Blended p90 is 9,000 ms in both rows and the flag goes true → false with
    nothing but the bound having moved. That is what "derived from `app.config.CONFIG`"
    has to mean: a millisecond literal copied into the recorder would have printed 8000
    twice and ruled true twice, and the series would have kept judging 2027's traffic
    against this year's deadline.

    #4345 wrote this node with the overlay on `timeout_seconds` and asserted
    `sync_deadline_source` was EQUAL across the two rows — an assertion that passed only
    because the recorder read exactly that one key. The fixture now carries `thinking:
    true` with `timeout_seconds: 8` unchanged in both runs, which makes the same overlay
    shape bite the new way: raising the non-thinking key leaves the flag exactly where it
    was (the arm below), and only raising the thinking key moves it. A recorder that
    picked the wrong branch produces a false verdict on one of those two rows, and the
    row that is wrong is the one that names a key the run was never asked to change.
    """
    repo = _make_config_repo(tmp_path, RAISED_FROM_DEADLINE_CONFIG)
    _make_db(repo, _ladder_rows())
    since = _iso(NOW_LOCAL - datetime.timedelta(hours=26))

    ruled = _pipe_row(repo, since, repo / "at-8s.jsonl")
    assert ruled["latency_ms_per_call_p90"] == 9000, ruled
    assert ruled["sync_latency_ms_per_call_p90"] == 9000, (
        "one call per turn, so the sync population IS the blended one here; the fixture "
        "that separates them is the node below")
    assert ruled["sync_deadline_ms"] == 8000, ruled
    assert ruled["sync_deadline_source"] == (
        "inner_voice.observer.thinking_timeout_seconds"), ruled
    assert ruled["latency_p90_over_sync_deadline"] is True, ruled

    quiet = _pipe_row(repo, since, repo / "plain-key-raised.jsonl", extra_env={
        "LLOYD_CONFIG_OVERLAY": str(_overlay(repo, "plain-bound.yaml",
                                             "    timeout_seconds: 20\n"))})
    assert quiet["sync_deadline_ms"] == 8000, (
        "moving `timeout_seconds` moved the bound while thinking was on, so the flag is "
        "still ruled on the key a thinking call never reads")
    assert quiet["latency_p90_over_sync_deadline"] is True, quiet

    overlay = _overlay(repo, "raise-the-thinking-bound.yaml",
                       "    thinking_timeout_seconds: 20\n")
    raised = _pipe_row(repo, since, repo / "at-20s.jsonl",
                       extra_env={"LLOYD_CONFIG_OVERLAY": str(overlay)})
    assert raised["latency_ms_per_call_p90"] == ruled["latency_ms_per_call_p90"] == 9000, (
        "the blended p90 moved, so the two rows no longer differ only by the bound")
    assert raised["sync_latency_ms_per_call_p90"] == 9000, raised
    assert raised["sync_deadline_ms"] == 20000, raised
    assert raised["sync_deadline_source"] == ruled["sync_deadline_source"], raised
    assert raised["latency_p90_over_sync_deadline"] is False, (
        "the flag stayed true over a bound it is now 11,000 ms inside: the bound is "
        "not being read from the config the run was given")

    # The clause's "not a literal 8000" is a claim about the source, so it is checked
    # in the source: no millisecond figure of this size may appear anywhere in the
    # recorder, which is what keeps a retuned `config.yaml` honest for the next author
    # rather than only for the rows above. (The same check for `20000` is in the node
    # above, where the thinking branch is the subject.)
    assert "8000" not in RECORDER.read_text(encoding="utf-8"), (
        "the recorder carries a millisecond literal again, so retuning the deadline in "
        "config.yaml would leave every later row judging p90 against a bound nobody set")


def _overlay(repo: Path, name: str, body: str) -> Path:
    """A `LLOYD_CONFIG_OVERLAY` file under `repo.parent`, carrying one observer key."""
    path = repo.parent / name
    path.write_text(_OBSERVER_KEYS + body, encoding="utf-8")
    return path


def test_the_deadline_flag_is_ruled_on_the_sync_path_p90(tmp_path):
    """#4673 clause 4: the flag subtracts the terminal review's p90, not the window's.

    Twelve calls in four turns, six off-critical-path reviews at 9,000 ms and one
    terminal review per turn at 1,000-4,000 ms (see `_split_rows`), against a thinking
    bound of 8 s:

      * blended p90 9,000 ms — OVER the bound.
      * sync p90 4,000 ms — inside it.

    The row must store False and keep the blended 9,000 beside it. That single
    combination is the whole item: #4345 ruled on the blended figure, so a window whose
    synchronous calls were comfortably inside the deadline still filed a breach, which
    is the flag that has read true on every nightly row since and the number
    `architecture/inner-voice.md` used to say the barge-in question "turns on".

    A second arm lowers the same bound under the sync p90 to show the flag is not simply
    pinned false: at a 3 s thinking bound the terminal review's own p90 is over it, the
    flag reads True, and the blended figure in the row has not moved. The null arms —
    either side missing — are the all-error window above and the no-config checkout
    below, where the bound is absent while both p90s are present.
    """
    repo = _make_config_repo(tmp_path, RAISED_FROM_DEADLINE_CONFIG)
    _make_db(repo, _split_rows())
    since = _iso(NOW_LOCAL - datetime.timedelta(hours=26))

    row = _pipe_row(repo, since, repo / "split.jsonl")
    assert row["latency_ms_per_call_n"] == 12, row
    assert row["latency_ms_per_call_p90"] == 9000, row
    assert row["sync_latency_ms_per_call_n"] == 4, row
    assert row["sync_latency_ms_per_call_p50"] == 2000, row
    assert row["sync_latency_ms_per_call_p90"] == 4000, row
    assert row["sync_latency_ms_per_call_p99"] == 4000, row
    assert row["sync_deadline_ms"] == 8000, row
    assert row["latency_p90_over_sync_deadline"] is False, (
        "the flag was ruled on the blended 9,000 ms: the terminal review this window "
        "actually waits behind finished in 4,000 ms, inside the 8,000 ms bound")
    assert row["latency_ms_per_call_p90"] == 9000, (
        "the blended p90 left the row when the flag stopped using it, and the series' "
        "existing trend and the async path's population went with it")

    under = _pipe_row(repo, since, repo / "split-under.jsonl", extra_env={
        "LLOYD_CONFIG_OVERLAY": str(_overlay(
            repo, "bound-under-sync.yaml", "    thinking_timeout_seconds: 3\n"))})
    assert under["latency_ms_per_call_p90"] == row["latency_ms_per_call_p90"] == 9000, under
    assert under["sync_latency_ms_per_call_p90"] == 4000, under
    assert under["sync_deadline_ms"] == 3000, under
    assert under["latency_p90_over_sync_deadline"] is True, (
        "the flag never reads true at all: it is not a constant with a subtraction next "
        "to it")


def test_a_repo_with_no_config_to_read_stores_a_null_flag_that_names_the_key(tmp_path):
    """The fallback arm of the same clause: an unreadable bound is reported, not guessed.

    `_make_repo`'s stdlib-only `app` chain has no `app/config.py`, so the recorder
    cannot ask the question — and must not answer it. The row keeps its four
    percentiles (those need no config) and stores both the bound and the flag as null,
    with the source naming the key it tried to read. A default of `False` here would
    put "inside the deadline" into the series for a checkout that never said so.
    """
    repo = _make_repo(tmp_path)
    _make_db(repo, _ladder_rows())
    row = _pipe_row(repo, _iso(NOW_LOCAL - datetime.timedelta(hours=26)),
                    repo / "no-config.jsonl")

    assert row["latency_ms_per_call_p90"] == 9000, row
    assert row["sync_deadline_ms"] is None, row
    assert row["latency_p90_over_sync_deadline"] is None, row
    # Prefix asserted, not the punctuation after it: the shipped string is
    # `unavailable (ModuleNotFoundError): inner_voice.observer.thinking_timeout_seconds
    # / inner_voice.observer.timeout_seconds`, and both halves are the point. A bare
    # `unavailable` would say something failed without saying which bound left the row,
    # so a reader of a null flag could not tell this from any other source failure the
    # series might one day carry.
    #
    # #4673 adds the other half of the naming: with no config there is no `thinking` flag
    # either, so the row cannot know WHICH of the two keys was operative and names both
    # rather than guessing the branch. It must not name only the non-thinking key — that
    # is how a five-week run of rows came to state a fallback as a bound.
    assert row["sync_deadline_source"].startswith("unavailable"), row
    assert "inner_voice.observer.thinking_timeout_seconds" in (
        row["sync_deadline_source"]), row["sync_deadline_source"]
    assert "inner_voice.observer.timeout_seconds" in row["sync_deadline_source"], row
    # And the null flag here is the null-from-no-bound, not a null-from-no-latency: the
    # grader's two p90s are computed without config and are both in the row, so this is
    # clause 4's "either number missing" half seen from the bound side.
    assert row["sync_latency_ms_per_call_p90"] == 9000, row


def test_the_architecture_doc_blames_the_recorder_and_states_the_bound():
    """#4345 clause 4: the doc names the file that filtered, and the number to judge by.

    Two sentences in `architecture/inner-voice.md`'s `## Verification` are under test.
    Before this clause the doc said the per-call percentiles were missing because
    "`scripts/iv_metrics_mirror.py` does not carry them into the series" — and the
    mirror is `part.write_bytes(source.read_bytes())`, a whole-file byte copy with no
    key list, which is why source and mirror agreed on the absence. The false blame
    sent the fix to a file that had none while `_row` went unnamed, and the doc also
    never said what the percentiles would be judged against, which is the half that
    makes #4216's addendum question answerable at all.

    Scoped to `## Verification`, like the other doc clauses in this file: a sentence
    added somewhere else in the doc is not the sentence a reader of that defect reaches.
    """
    section = _verification_section()
    start = section.index("`observer_ms_per_turn` is a SUM over the window's reviews")
    para = section[start:]

    assert "scripts/iv_metrics_record.py" in para and "`_row`" in para, (
        "the doc still does not name the recorder's `_row` as where the per-call "
        "percentiles are dropped")
    # Exonerated in the same breath, with the reason: deleting the false blame alone
    # leaves nothing for the next triage pass to read, and the mirror gets blamed again.
    assert "iv_metrics_mirror.py" in para and "write_bytes" in para, (
        "the doc must still say what the mirror is, and why a byte copy cannot drop a "
        "key — that reason is what stops this being re-filed against the wrong file")
    assert "does not carry them into the series" not in para, (
        "the sentence blaming the mirror for filtering is still standing")
    assert "inner_voice.observer.timeout_seconds" in para and "8,000 ms" in para, (
        "the paragraph must state the deadline the percentiles are read against, in "
        "the unit the percentiles are in — a trio with no bound is not a verdict")


# --------------------------------------------------------------------------- #
# #4623 — the median window is keyed per UTC NIGHT, not per row.
#
# The recorder appends one row per RUN, and a run that dies after the append (task #86's
# 300 s ceiling, six times since 2026-09-26) leaves a second row on a night that already
# has one: the live series is 71 rows over 67 UTC dates (`2026-09-14` x3, `2026-11-19`
# and `2026-11-24` x2 each). A row-sliced 7-row window therefore held 8 rows and one
# night's traffic took 2 of the 8 slots — 25% of the median's weight. These nodes are the
# five acceptance clauses of the item; the numbers in each are computed, not asserted from
# the implementation.
# --------------------------------------------------------------------------- #

def _iv_row_at(rate, night, *, hour=0, **extra):
    """A series row stamped on one UTC night, for the reader-level nodes below.

    `recorded_at` carries the `+00:00` marker every one of the 71 live rows has had since
    #2654's stamping, so these files are shaped like the real series and the key under
    test is exercised on the field the item ruled on — not on `since`/`until`, which are
    local wall clock (#835) and would make a node pass on a key production never uses.
    No `breach` field: the nodes below want `_prior_breaching` to RE-DERIVE the last
    night, which it only does when the row did not store one.
    """
    row = {"recorded_at": f"{night}T{hour:02d}:00:00+00:00", "dropped_rate": rate,
           "threshold": 0.05, "threshold_source": "test", "window_rows": 7,
           "since": f"{night}T03:00:00", "llm_calls": 100,
           "dropped_verdicts": round(rate * 100), "timeout_by_deadline": {},
           "landed_rate": None, "miss_rate": None, "flagged": rate > 0.05}
    row.update(extra)
    return row


def _write_iv_series(tmp_path: Path, rows) -> Path:
    path = tmp_path / "iv-metrics.jsonl"
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows),
                    encoding="utf-8")
    return path


def test_a_second_row_on_one_utc_night_buys_it_one_slot_and_the_later_row_its_rate(tmp_path):
    """Clause 1: two readable rows on one UTC `recorded_at` date contribute ONE rate to the
    basis — the later row's — so a doubled night cannot hold two of the window's slots.

    The file is 8 rows over 7 nights: 0.01..0.05 on 2026-11-17..21, then 2026-11-22 twice
    (0.07 first, 0.02 later), and 0.09 on 2026-11-23. Keyed, the window is 7 rates over 7
    nights with the 22nd present once, at 0.02 — the later row, which is the ruling. Read
    as rows, the same 7 slots hold the 22nd TWICE (0.07 and 0.02) and spend no slot at all
    on 2026-11-17, whose 0.01 the extra row pushed out: 7 rows covering 6 nights.
    """
    rows = [_iv_row_at(rate, f"2026-11-{17 + day}") for day, rate in
            enumerate([0.01, 0.02, 0.03, 0.04, 0.05])]
    rows += [_iv_row_at(0.07, "2026-11-22", hour=0), _iv_row_at(0.06, "2026-11-22", hour=12)]
    rows += [_iv_row_at(0.09, "2026-11-23")]
    assert len(rows) == 8 and len({r["recorded_at"][:10] for r in rows}) == 7
    series = _write_iv_series(tmp_path, rows)

    rates, malformed, _was = iv_metrics_record._prior_series(
        series, 7, own_night="2026-11-24")
    assert malformed == 0, "no line here is malformed; a dropped row must not read as one"
    assert rates == [0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.09], (
        f"one rate per night, the later of the 22nd's two rows winning: {rates}")
    assert rates.count(0.06) == 1 and 0.07 not in rates, (
        "the superseded earlier row must not also sit in the window")
    assert len(rates) == 7, f"7 nights, 7 slots, none of them doubled: {rates}"

    own = _iv_row_at(0.08, "2026-11-24")
    basis = iv_metrics_record.breach_basis(own, rates)
    assert len(basis) == 8 == len(rates) + 1, (
        f"the own row always joins its own night's basis, once: {basis}")
    assert sum(1 for rate in basis if rate in (0.02, 0.07)) == 1, (
        f"the 22nd holds exactly one of the eight slots: {basis}")

    row_sliced = [r["dropped_rate"] for r in rows][-7:]
    assert row_sliced == [0.02, 0.03, 0.04, 0.05, 0.07, 0.06, 0.09], (
        "the node's own comparison: as-shipped, one slice holds the 22nd twice "
        f"({row_sliced})")
    assert 0.01 not in row_sliced, "and a whole other night lost its slot to that doubling"


def test_a_series_of_distinct_nights_still_medians_eight_rates_with_rows_equal_to_them(tmp_path):
    """Clause 2: with no duplicate date anywhere the behaviour is byte-for-byte what it was —
    the last 7 prior nights plus the row's own rate, 8 medianed, and `breach_basis_rows`
    equal to the number of rates medianed.

    Eight real nightlies through the shipped pipeline (the same fixture the 0.118-spike
    node above uses), so nothing here is seeded: `breach_basis_rows` is the recorder's own
    stored field and `prior_rates` is what its reader hands `breach_basis`. A fix that
    keyed the window by dropping rows — collapsing a clean 8-night chain to 7 — would take
    7 here and is exactly what this node is for.
    """
    home = tmp_path
    repo = _fanout_check(tmp_path)
    out = home / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    _per_night, codes, stored, _last = _nights(home, rates=[0.0] * 7 + [0.06], out=out,
                                              repo=repo)
    assert len(stored) == 8 and codes == [0] * 8, "seven clean nights then 6%: no breach"
    assert len({r["recorded_at"][:10] for r in stored}) == 8, "no duplicate date in the chain"
    row = stored[-1]
    assert row["breach"] is False and row["breach_median"] == 0.0

    rates, malformed, _was = iv_metrics_record._prior_series(
        out, 7, own_night=row["recorded_at"][:10])
    assert malformed == 0
    assert len(rates) == 7, f"a clean chain still offers 7 prior nights: {rates}"
    basis = iv_metrics_record.breach_basis(row, rates)
    assert basis == rates + [row["dropped_rate"]]
    assert len(basis) == 8, f"8 rates medianed, unchanged: {basis}"
    assert row["breach_basis_rows"] == len(basis) == 8, (
        "the stored count must equal the number medianed — it is what the announcement "
        "quotes, and the claim #2511 made about the toast")


def test_the_row_that_cannot_name_its_night_is_its_own_night_never_merged_never_dropped(tmp_path):
    """Clause 3(a): a row whose `recorded_at` is missing, blank or unparseable is KEPT and
    medianed as its own night — never merged with a neighbour, never dropped.

    A naive key of `recorded_at[:10]` would collapse all three nameless rows into one
    night and quietly shrink a window; a key of `None` that the caller then excludes would
    drop them. Both are asserted against here: three unstamped rows (0.10, 0.11, 0.12) plus
    two rows on 2026-11-20 (0.02 then 0.03) must yield FOUR rates.
    """
    rows = [{"dropped_rate": 0.10, "threshold": 0.05, "window_rows": 7},
            _iv_row_at(0.11, "2026-11-19").__class__(
                **{**_iv_row_at(0.11, "2026-11-19"), "recorded_at": ""}),
            _iv_row_at(0.12, "2026-11-19", recorded_at="yesterday, I think")]
    rows += [_iv_row_at(0.02, "2026-11-20", hour=0), _iv_row_at(0.03, "2026-11-20", hour=12)]
    series = _write_iv_series(tmp_path, rows)
    assert iv_metrics_record._night_key(rows[0]) is None
    assert iv_metrics_record._night_key(rows[1]) is None
    assert iv_metrics_record._night_key(rows[2]) is None

    rates, malformed, _was = iv_metrics_record._prior_series(
        series, 7, own_night="2026-11-27")
    assert malformed == 0, "an unstamped row is not a MALFORMED row — it parsed fine"
    assert rates == [0.10, 0.11, 0.12, 0.03], (
        f"every nameless night kept as itself; only the 20th's superseded 0.02 goes: {rates}")
    assert len(rates) == 4, "three nameless nights plus one stamped night, not one night"
    assert 0.02 not in rates


def test_the_night_keyed_read_still_reads_only_the_bounded_tail_not_the_whole_file(tmp_path):
    """Clause 3(b): deduping by night must not turn the bounded backward read into a
    whole-file read — the reader still takes `keep + READ_SLACK` lines and no more.

    111 rows: three deep nights at 0.5 (2026-01-01..03) and 108 rows all stamped
    2026-11-25 at 0.01. The tail is `7 + 100 = 107` lines, so the deep nights are outside
    it: the answer is ONE rate (the flood's single night), and the absence of 0.5 is the
    witness that the budget held rather than that the keying worked. Whole-file keying
    would have found the three deep nights and returned 4 rates.
    """
    assert iv_metrics_record.READ_SLACK == 100 and iv_metrics_record.DEFAULT_WINDOW_ROWS == 7
    rows = [_iv_row_at(0.5, f"2026-01-0{d}") for d in (1, 2, 3)]
    rows += [_iv_row_at(0.01, "2026-11-25", hour=i % 24) for i in range(108)]
    assert len(rows) == 111 > 7 + iv_metrics_record.READ_SLACK
    series = _write_iv_series(tmp_path, rows)

    rates, _malformed, _was = iv_metrics_record._prior_series(
        series, iv_metrics_record.DEFAULT_WINDOW_ROWS)
    assert rates == [0.01], f"one night inside the 107-line tail: {rates}"
    assert 0.5 not in rates, (
        "a rate reachable only by reading past keep + READ_SLACK appeared: the night key "
        "made the read unbounded")


def test_re_deriving_last_night_over_the_same_keyed_basis_does_not_announce_twice(tmp_path):
    """Clause 4, at the function boundary: `_prior_breaching` re-derives last night over
    ONE rate per night, so a night whose second row arrived during a breach cannot look
    like the breach having ended.

    Six nights (four at 0.06, two at 0.0) then two rows on 2026-11-20 at 0.0 — the shape
    2026-11-19 has on the live series. Deciding 0.06 on that same night:
      keyed    prior = [0.06, 0.06, 0.06, 0.06, 0.0, 0.0] -> median 0.06 > 0.05: breach,
               and last night re-derived over the same key -> True, so `announce` is
               suppressed and no second warning is emitted;
      as-shipped row slice = [0.06, 0.06, 0.06, 0.06, 0.0, 0.0, 0.0] -> median 0.03: no
               breach and no re-derivation of last night at all.
    The doubled night's two zero rows occupy two of eight slots in the second reading and
    that is what silences the alert path.
    """
    rows = [_iv_row_at(rate, f"2026-11-{10 + day}") for day, rate in
            enumerate([0.06, 0.06, 0.06, 0.06, 0.0, 0.0])]
    rows += [_iv_row_at(0.0, "2026-11-20", hour=1), _iv_row_at(0.0, "2026-11-20", hour=2)]
    series = _write_iv_series(tmp_path, rows)
    own = _iv_row_at(0.06, "2026-11-20", hour=3)

    keyed, _malformed, keyed_was = iv_metrics_record._prior_series(
        series, 7, own_night="2026-11-20")
    keyed_basis = iv_metrics_record.breach_basis(own, keyed)
    assert sorted(keyed_basis) == [0.0, 0.0, 0.06, 0.06, 0.06, 0.06, 0.06]
    assert iv_metrics_record._verdict(dict(own), keyed, 0)[0] is True
    assert keyed_was is True, (
        "last night must re-derive as a breach over the same basis — otherwise the "
        "suppression never fires and the breach is announced a second time")

    as_shipped = [r["dropped_rate"] for r in rows][-7:]
    shipped_basis = iv_metrics_record.breach_basis(own, as_shipped)
    assert len(shipped_basis) == 8 and sorted(shipped_basis) == [0.0, 0.0, 0.0, 0.0,
                                                                0.06, 0.06, 0.06, 0.06]
    assert iv_metrics_record._verdict(dict(own), as_shipped, 0)[0] is False, (
        "the node's own comparison: two slots for one night's zero rows move the median "
        "to 0.03 and the alert path goes quiet")


def test_a_retried_night_keeps_one_slot_and_emits_no_second_warning(tmp_path):
    """Clause 4, end to end: six real runs, the last two of them the same UTC night, and the
    breach is announced ONCE while every stored basis holds one rate per night.

    Four nights at 6% (2026-09-15..18, stamped), then tonight at 0% TWICE — the shape the
    defect actually has: the nightly run appends its row ~15 s in, and a second run later
    the same UTC date appends again (2026-11-19 at 00:38Z then 12:40Z, 2026-11-24 at
    00:54Z then 12:55Z). Those last two runs stay on the real clock deliberately:
    `own_night` is the night the DECIDING row belongs to, and only a retried pair sharing
    the recorder's own today reproduces that — a simulated date is a date the recorder
    never believes. Nightly #86 stores `breach` in every row, so the second retried run's
    silence depends on the retry row agreeing with the basis the recorder itself used, and
    it can only agree if both read one rate per night.

    Row-weighted, the sixth row medians SIX rates for FIVE nights (`breach_basis_rows` 6
    against 5) because the night's own earlier row sits in its prior window a second time:
    that is what the per-row claim below catches, and it is why this node is red before the
    fix. The announce count is 1 under either reading here — a 0% pair does not move this
    median — so the verdict-flipping case is the one
    `test_re_deriving_last_night_over_the_same_keyed_basis` pins, two nodes up.
    """
    home = tmp_path
    repo = _fanout_check(tmp_path)
    out = home / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    tonight = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    script = (
        "PY=$(readlink -f \"$LLOYD_REPO/../lloyd/.venvs/lloyd/bin/python\")\n"
        "[ -x \"$PY\" ] || PY=$(command -v python3)\n"
        "LLOYD_REPO=\"$LLOYD_REPO\" \"$PY\" - <<'EOF'\n"
        "import json\n"
        "print(json.dumps({\"scope\": {\"since\": \"2026-09-01T00:00:00\", "
        "\"first\": null, \"last\": null},\n"
        "        \"cost\": {\"llm_calls\": 100, \"turns\": 100, "
        "\"observations\": 100}}))\n"
        "EOF\n")
    plan = [("2026-09-15", 0.06), ("2026-09-16", 0.06), ("2026-09-17", 0.06),
            ("2026-09-18", 0.06), (tonight, 0.0), (tonight, 0.0)]
    codes, warnings = [], []
    last_stderr = ""
    for night, rate in plan:
        # `night=None` on the last two: the row keeps the recorder's own UTC date, which is
        # the only way a fixture can put two rows on the night it is deciding.
        result = _night(home, rate=rate, since=f"{night}T03:00:00",
                        night=None if night == tonight else night,
                        out=out, repo=repo, env_extra={"IV_GRADE_PREFIX": script})
        codes.append(result.returncode)
        warnings.append(len(_announced(home)))
        last_stderr = result.stderr
    opened = [w - (warnings[i - 1] if i else 0) for i, w in enumerate(warnings)]
    assert opened[2] == 1, f"the third night must open the breach with one warning: {opened}"
    assert opened[3:] == [0, 0, 0], (
        f"the retried night added no further warning: {warnings}")

    stored = _rows_of(out)
    assert len(stored) == 6, "the append stays per RUN — the fix is read-side, not a dedupe"
    assert sum(1 for r in stored if r["recorded_at"][:10] == tonight) == 2, (
        "one night, two rows, both kept in the ledger")
    last = stored[-1]
    assert last["breach"] is True and last["breach_median"] == 0.06
    assert "not announced again (one warning per breach)" in last_stderr, (
        "the suppression has to be stated, not silently taken")
    for index, row in enumerate(stored):
        nights = {r["recorded_at"][:10] for r in stored[:index + 1]}
        assert row["breach_basis_rows"] == min(len(nights) - 1, 7) + 1, (
            f"row {index + 1} medianed {row['breach_basis_rows']} rates for "
            f"{len(nights)} nights — a night is in the basis twice")
    assert last["breach_basis_rows"] == 5, "4 prior nights plus its own, not 5 rows plus own"

def test_the_window_key_is_written_down_where_both_readers_must_see_it(tmp_path):
    """Clause 5: the comment beside `DEFAULT_WINDOW_ROWS` states the implemented key, and
    the architecture document's night sentence describes keying that exists.

    Both claims used to assert a property nothing enforced: the recorder's comment said
    "7 nights at one row a night" and `architecture/autonomy-jobs.md` said the recorder
    "appends **one row per night**" while the live file was 71 rows over 67 UTC dates. A
    doc that keeps the old wording, or that moves the night claim into an append promise
    again, fails here rather than inheriting a false record.
    """
    source = (ROOT / "scripts" / "iv_metrics_record.py").read_text(encoding="utf-8")
    def flat(text):
        # Compare PROSE, not layout: markdown wraps a sentence across lines and a comment
        # block repeats its `#: ` marker on every one of them.
        return re.sub(r"\s+", " ", re.sub(r"^#:\s*", "", text, flags=re.MULTILINE))
    comment = re.search(r"#: Rows the median is taken over.*?\nDEFAULT_WINDOW_ROWS", source,
                        re.DOTALL)
    assert comment, "the block beside DEFAULT_WINDOW_ROWS is gone — its key claim went with it"
    words = flat(comment.group(0))
    assert "one row per UTC `recorded_at` date" in words, (
        f"the comment must state the key that is implemented: {words[:240]!r}")
    assert "the later run for a night wins" in words, "the tie-break is part of the key"
    assert "one row per RUN" in words, "and so is what the append still does, per run"

    doc = flat((ROOT / "architecture" / "autonomy-jobs.md").read_text(encoding="utf-8"))
    assert "one row per run** to `_pipeline/reflection/iv-metrics.jsonl`" in doc, (
        "the document must state the append invariant it can actually guarantee")
    assert "one row per night" not in doc, "the false append guarantee must not survive"
    assert "one rate per UTC `recorded_at` date" in doc, (
        "the night sentence has to describe the keying that now exists")
    assert "the later run for a night winning" in doc, "and name the tie-break it took"
    assert "nights, not rows" in doc, (
        "the median-window sentence must say which unit the 7 counts")


def test_the_fixture_stamps_each_simulated_night_with_a_date_of_its_own(tmp_path):
    """The fixture guard #4623 needs: a chain of simulated nightlies runs inside one test
    session, so its rows share the REAL UTC date unless `_night` stamps each one — and the
    window keyed on that date would then hold one rate where the node asserts six.

    Two claims, both about the fixture rather than the recorder: every row a chain wrote
    carries the `night=` the node asked for, and none of them carries tonight's date — the
    one way a stamped fixture could still collapse, by naming a date that equals the
    reader's `own_night` and so excluding a night from its own basis.
    """
    home = tmp_path
    repo = _fanout_check(tmp_path)
    out = home / "_pipeline" / "reflection" / "iv-metrics.jsonl"
    _per_night, _codes, stored, _last = _nights(home, rates=[0.0, 0.02, 0.04], out=out,
                                                repo=repo)
    assert [r["recorded_at"][:10] for r in stored] == ["2026-09-15", "2026-09-16",
                                                       "2026-09-17"]
    assert len({r["recorded_at"][:10] for r in stored}) == 3
    tonight = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    assert tonight not in {r["recorded_at"][:10] for r in stored}, (
        "a simulated night that shares the real UTC date is excluded from its own basis "
        "by `_prior_series(own_night=...)`, which would make six nights read as five")
    assert all(r["recorded_at"].endswith("+00:00") for r in stored), (
        "the stamp must be the UTC field the key is taken from, not a local wall clock")
