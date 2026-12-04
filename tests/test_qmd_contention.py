"""#1495: the log join that prices contention on qmd's own card (eval/qmd_contention.py).

The card number is not hardcoded in here. qmd's own supervisord program is what
decides it, so `test_the_docstring_names_the_card_the_daemon_conf_pins` reads that
conf and turns this suite red the day the module's prose and the pin disagree (#4474).

The rest of this file is the join's dating, which is what made its figure
non-reproducible: the runner's stamps are local and cross the DST boundary, the
daemon's are UTC and undated, and the daemon log is rotated (#4631). Every test here
that dates something dates it from a fixture it constructs, so none of it depends on
what today's log happens to contain.

The last group is the window itself (#4856): the CLI can now be told the interval a card
reports, and the card's quoted figures are pinned to one committed `.jsonl` line produced by
exactly that command. Nothing in this file reads `agent-qmd-daemon.err*` from the data root —
those bytes rotate every 1.9 to 3.0 days, so a test that read them would be green for a week
and then red for the rest of time, which is the same defect the card had.
"""
import configparser
import datetime as dt
import json
import re
import shlex
from pathlib import Path

import pytest

from eval import qmd_contention
from eval.qmd_contention import (analyse, generation_span, in_window, merge,
                                parse_daemon, parse_pin_windows, window_rows)
from scripts.automod.evalpin import (QMD_PROGRAM_CONF, QMD_PROGRAM_SECTION,
                                     _program_environment)

ROOT = Path(__file__).resolve().parent.parent
CARD = ROOT / "eval" / "measurements" / "qmd-contention-gpu4-2026-11-27.md"
#: The bytes behind the card's headline window: one `--json` line written by a bounded run
#: over the joined logs, committed in the same directory as the prose it witnesses (#4856).
#: `.jsonl` and not `.json` because `.gitignore` ignores `*.json` and that file is a denied
#: path for a round, so a `.json` witness has no home in the repo at all.
WITNESS = ROOT / "eval" / "measurements" / "qmd-contention-gpu4-2026-11-27.jsonl"

# A card mention in prose: "GPU" then a space or a hyphen then a card index. Spelled
# as a character class and with no worked example, so this pattern's own bytes never
# match the files it scans — the suite stays free of the card labels it is checking for.
_CARD_MENTION = re.compile(r"GPU[- ](\d+)")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")
# Wording that would place a service co-resident with qmd on qmd's own card.
_CO_RESIDENT = re.compile(r"(same|this|that)\s+card|shares? (?:the |qmd)?\s*card|on the card",
                          re.I)
# The card qmd's daemon left on 2026-11-10, when a372c876 moved the stack. Held as a
# bare digit so this file stays free of the label it forbids.
LEFT_CARD = "0"

DAEMON = """QMD MCP server listening on http://localhost:8181/mcp
23:59:58.000 POST /query 2 queries (50ms) [fts=2 embed=7 vec=30 chunk=2]
00:00:30.000 POST /query 2 queries (300ms) [fts=2 embed=160 vec=30 chunk=2]
00:00:31.000 POST /query 1 queries (5ms) [fts=2 vec=0 chunk=2]
00:05:00.000 POST /query 2 queries (900ms) [fts=2 embed=9 vec=40 chunk=2 rerank=800]
"""
REG = """2026-09-25 17:00:10,000 [INFO] lloyd-workers.automod-regression: measuring abcdef12 against 12345678 (1 pending)
2026-09-25 17:01:00,000 [INFO] lloyd-workers.automod-regression: abcdef12: success — no regression
"""


def pinned_card(conf: Path = QMD_PROGRAM_CONF):
    """CUDA_VISIBLE_DEVICES as qmd's daemon program sets it.

    ``None`` means there is no pin to agree with in this checkout -- the conf is
    absent or carries no ``[program:agent-qmd-daemon]`` -- which is a skip. A conf
    that has the section but no ``CUDA_VISIBLE_DEVICES`` comes back as ``""``, so it
    fails rather than quietly skipping: that daemon is on no card the prose can name.
    """
    if not conf.exists():
        return None
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(" ;",),
                                   strict=False)
    cp.read(conf, encoding="utf-8")
    if not cp.has_section(QMD_PROGRAM_SECTION):
        return None
    env = _program_environment(cp.get(QMD_PROGRAM_SECTION, "environment", fallback=""))
    return env.get("CUDA_VISIBLE_DEVICES", "")


def _sentences(text: str) -> list[str]:
    return [s.replace("\n", " ").strip() for s in _SENTENCE_BREAK.split(text)]


def _bash_argv(md: str, must_contain: str) -> tuple[str, list[str]]:
    """The first ```bash fence containing `must_contain`, as printed and as a shell splits it.

    A card's command is the thing a reader copies, so 'the flags appear in the section' is
    not a check on it. An unquoted `agent-qmd-daemon.err*` is one token to the eye and eight
    argv slots to bash, and `--daemon-log-glob` is append-only, so the seven extra slots make
    argparse exit 2 on `unrecognized arguments` — the review rung ran exactly that failure.
    Joining the continuations and splitting with `shlex` is what pins the fence as runnable.
    """
    for block in re.findall(r"```bash\n(.*?)\n```", md, re.S):
        if must_contain in block:
            return block, shlex.split(re.sub(r"\\\s*\n", " ", block))
    raise AssertionError(f"no bash fence containing {must_contain!r}")


def _section(md: str, heading: str) -> str:
    """The body of one `## <heading>` section of the card, up to the next `## `.

    Needed because two of the card's sections are being corrected for saying something in
    the present tense that only ever held at write time: the assertion has to be able to
    say *where* the corrected wording is, or a `needle in card` check passes on an
    unrelated mention and the false sentence survives beside it.
    """
    start = md.index(heading)
    rest = md[start + len(heading):]
    nxt = rest.find("\n## ")
    return rest if nxt < 0 else rest[:nxt]


def _row(elapsed_h: float, ms: int = 200, phases: str = "fts=6 embed=8 vec=14 chunk=2") -> str:
    """One `/query` line whose stamp is `elapsed_h` after midnight, mod 24 h — the shape
    of an undated log: the stamp only ever says where in the day the request landed."""
    t = dt.timedelta(hours=elapsed_h) % dt.timedelta(days=1)
    h, rem = divmod(int(t.total_seconds()), 3600)
    m, s = divmod(rem, 60)
    return (f"{h:02d}:{m:02d}:{s:02d}.000 POST /query 2 queries ({ms}ms) [{phases}]")


def test_the_clock_wrap_is_the_next_day_and_phases_parse():
    rows = parse_daemon(DAEMON, dt.date(2026, 9, 25))
    assert [r["ts"].day for r in rows] == [25, 26, 26, 26]
    assert rows[1]["embed"] == 160 and "rerank" in rows[3]


def test_pin_windows_are_local_time_and_classify_requests():
    rows = parse_daemon(DAEMON, dt.date(2026, 9, 25))
    wins = parse_pin_windows(REG)
    assert len(wins) == 1 and wins[0][0].utcoffset() == dt.timedelta(hours=-7)
    out = analyse(rows, wins)
    assert out["recall_doc_leg__pin"]["total_ms"]["n"] == 1      # 00:00:30Z = 17:00:30 PDT
    assert out["recall_doc_leg__no_pin"]["total_ms"]["n"] == 1
    assert out["rerank__no_pin"]["rerank_ms"]["p50"] == 800


# --- the runner's stamps are dated by the zone that wrote them (#4631) ----------

STAMPS_ACROSS_DST = """2026-10-15 01:00:00,000 [INFO] lloyd-workers.automod-regression: measuring aaaaaaaa against 11111111 (1 pending)
2026-10-15 01:04:00,000 [INFO] lloyd-workers.automod-regression: aaaaaaaa: success — no regression
2026-11-15 01:00:00,000 [INFO] lloyd-workers.automod-regression: measuring bbbbbbbb against 22222222 (1 pending)
2026-11-15 01:09:00,000 [INFO] lloyd-workers.automod-regression: bbbbbbbb: success — no regression
"""


def test_a_pin_window_is_placed_by_its_own_stamp_date():
    """One regression log, two offsets: the runner's clock springs forward.

    The window this join prices spans the DST boundary in any run long enough to matter,
    and the whole file used to be read at one offset. A stamp of 2026-11-15 01:00 is
    09:00Z and one of 2026-10-15 01:00 is 08:00Z; read at a single offset every November
    window sat an hour early against the UTC daemon log, which moves which `/query` rows
    are 'inside' a pin — 1,026 lex-only rows against 564 on the real logs (#4631).
    """
    wins = parse_pin_windows(STAMPS_ACROSS_DST)
    assert len(wins) == 2
    oct_start, nov_start = wins[0][0], wins[1][0]
    assert (oct_start.year, oct_start.month, oct_start.day) == (2026, 10, 15)
    assert oct_start.astimezone(dt.timezone.utc).strftime("%H:%M:%S") == "08:00:00"
    assert (nov_start.year, nov_start.month, nov_start.day) == (2026, 11, 15)
    assert nov_start.astimezone(dt.timezone.utc).strftime("%H:%M:%S") == "09:00:00"
    assert nov_start.utcoffset() != oct_start.utcoffset(), \
        "one offset was applied to both stamps, which is #4631"


def test_no_fixed_utc_offset_survives_in_the_join():
    """The offset must come from a zone, so no per-stamp arithmetic can drift back in.

    #4631 filed this because `local_offset_h: int = -7` was a default nobody re-checked
    after 2026-11-01: a literal offset in the module is the defect, whatever it is set to.
    """
    src = Path(qmd_contention.__file__).read_text()
    assert "local_offset" not in src, "the join is taking an offset from its caller again"
    assert not re.search(r"hours\s*=\s*-\s*\d", src), (
        "a negative fixed offset is back in eval/qmd_contention.py; RUNNER_TZ is what "
        "places a stamp, per its own date")


def test_the_join_reads_stamps_in_the_machines_own_zone():
    """`RUNNER_TZ` is a name for the box's clock, so it has to stay that way.

    Same shape as the card rail above: the module hardcodes a fact about the machine, so
    the machine is asked. A box moved to another zone makes the runner's stamps mean
    something else, and this is the failing test that says so.
    """
    now = dt.datetime.now(dt.timezone.utc)
    assert now.astimezone(qmd_contention.RUNNER_TZ).utcoffset() == now.astimezone().utcoffset(), (
        f"eval/qmd_contention.py reads stamps as {qmd_contention.RUNNER_TZ} but this box's "
        "clock is something else")


# --- the daemon's own log: a quiet stretch is a day, not six hours (#4631) ------

#: Hourly traffic for a day, 30 h of nothing, then hourly traffic for another day. The
#: true span is 75 h; the stamps only ever move 51 h, because a 30 h silence shows up as
#: the 6 h the clock advanced.
QUIET_ROWS = [float(h) for h in range(0, 25)] + [float(h) for h in range(54, 76)]
QUIET_LOG = "\n".join(_row(h) for h in QUIET_ROWS) + "\n"


def test_a_quiet_stretch_longer_than_a_day_gains_its_day_back():
    """A 75 h log whose clock moves 51 h held a day of silence, not a faster day.

    `parse_daemon` advances on a backwards clock only, and a 30 h silence moves the stamp
    forward by 6 h, so the stretch is invisible by construction: the rows come out on
    three calendar days spanning 51 h when the file itself ran 75 h. Given the file's own
    duration the same text is four calendar days spanning 75 h (#4631). The wrap rule the
    older node pins is untouched — the hourly steps here still roll the day over, twice.
    """
    plain = parse_daemon(QUIET_LOG, dt.date(2026, 11, 10))
    assert sorted({r["ts"].date() for r in plain}) == [dt.date(2026, 11, d) for d in
                                                       (10, 11, 12)]
    assert (plain[-1]["ts"] - plain[0]["ts"]).total_seconds() == 51 * 3600

    dated = parse_daemon(QUIET_LOG, dt.date(2026, 11, 10), observed_span_s=75 * 3600)
    assert len(dated) == len(QUIET_ROWS)
    assert sorted({r["ts"].date() for r in dated}) == [dt.date(2026, 11, d) for d in
                                                       (10, 11, 12, 13)]
    assert dated[0]["ts"] == dt.datetime(2026, 11, 10, tzinfo=dt.timezone.utc)
    assert dated[-1]["ts"] == dt.datetime(2026, 11, 13, 3, tzinfo=dt.timezone.utc)
    # the day is given back where the silence is, not smeared over the busy hours
    stamps = [r["ts"] for r in dated]
    busy = [b - a for a, b in zip(stamps, stamps[1:]) if b - a < dt.timedelta(hours=2)]
    assert len(busy) == 45 and all(d == dt.timedelta(hours=1) for d in busy), busy


def test_an_observed_span_shorter_than_the_clock_moves_adds_nothing():
    """The correction is one-directional: a file that ran less than its stamps claim
    must not have a day taken off, or a quiet stretch would be 'fixed' into the past."""
    same = parse_daemon(QUIET_LOG, dt.date(2026, 11, 10), observed_span_s=40 * 3600)
    assert (same[-1]["ts"] - same[0]["ts"]).total_seconds() == 51 * 3600


# --- the rotations are readable, and each is dated by itself (#4631) ------------

def _fake_stats(table):
    """Replace `birth_and_mtime` with a table of (creation, last-write) epochs per name,
    which is the only way to exercise generation dating: a test filesystem under /tmp is
    tmpfs, and its creation times are all 'now'."""
    def fake(path: Path):
        return table[path.name]
    return fake


def test_covering_windows_agrees_with_testing_them_one_by_one():
    """`analyse` asks `in_window(merge(wins), ts)` for every row; 350k rows against a few
    hundred windows was nine minutes of `any(...)` per row, which is why the rotated join
    could not be re-run at all. The fast form must answer identically, overlapping
    windows and all: two windows that touch are one stretch of pin, and a request in the
    overlap is inside either way."""
    d0 = dt.date(2026, 11, 10)
    wins = [(dt.datetime.combine(d0, dt.time(), tzinfo=dt.timezone.utc) + dt.timedelta(
        minutes=m), dt.datetime.combine(d0, dt.time(), tzinfo=dt.timezone.utc)
        + dt.timedelta(minutes=m + 40)) for m in (0, 20, 100, 105, 300, 295)]
    covered = merge(list(wins))
    probes = [dt.datetime.combine(d0, dt.time(), tzinfo=dt.timezone.utc)
              + dt.timedelta(minutes=m) for m in
              (-1, 0, 10, 19, 20, 39, 40, 41, 60, 99, 100, 140, 141, 250, 294, 340, 341)]
    for ts in probes:
        assert in_window(covered, ts) == any(a <= ts <= b for a, b in wins), ts
    assert len(covered) == 3, covered          # 0-40+20-60, 100-145, 295-340


def test_a_generation_is_dated_in_utc_and_from_its_own_creation_time(monkeypatch):
    """The rotation lands whenever the log fills, and 00:34Z is 16:34 here the day before.

    One shared `--first-day` for a concatenated set meant at most one generation could be
    right; measured against their own mtimes, every generation on this box read 86,400 s
    off. The date is therefore taken from the file's creation instant *in UTC*, which is
    the only clock the daemon log is written in (#4631).
    """
    rotated = dt.datetime(2026, 11, 25, 0, 34, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(qmd_contention, "birth_and_mtime",
                        _fake_stats({"gen.err": (rotated.timestamp(),
                                                 rotated.timestamp() + 3600)}))
    g = generation_span(Path("/nowhere/gen.err"))
    assert g["first_day_utc"] == dt.date(2026, 11, 25)
    assert g["observed_span_s"] == 3600
    assert rotated.astimezone().date() == dt.date(2026, 11, 24), \
        "the fixture no longer shows a UTC date the local date disagrees with"
    assert g["first_day_utc"] != rotated.astimezone().date()


def test_a_generation_with_no_creation_time_is_refused_not_guessed(monkeypatch, tmp_path):
    """`stat`'s %W is 0 where the filesystem carries no creation time. Zero is the epoch,
    and 1970 would silently move a window by 56 years, so the caller has to say a date."""
    p = tmp_path / "flat.err"
    p.write_text(_row(1.0) + "\n")
    monkeypatch.setattr(qmd_contention, "birth_and_mtime",
                        _fake_stats({"flat.err": (None, 1795777925)}))
    with pytest.raises(SystemExit) as refused:
        qmd_contention.read_daemon_rows([str(p)])
    assert "creation time" in str(refused.value)
    rows = qmd_contention.read_daemon_rows([str(p)], first_day=dt.date(2026, 11, 27))
    assert rows[0]["ts"].date() == dt.date(2026, 11, 27)


def test_rotated_generations_join_without_a_shared_first_day(tmp_path, monkeypatch, capsys):
    """The CLI seam: two generations, one pattern, no `--first-day` anywhere.

    Each file is dated from its own creation instant, so a row from the older one keeps
    the older day and a row from the newer keeps the newer, and the pin window written in
    local time classifies them together. Both files are read through one glob and the
    rows come out in clock order, which is what makes the figure re-derivable from the
    rotated logs rather than from one person's `--first-day` judgement (#4631).
    """
    def epoch(y, m, d, hh=0, mm=0):
        return dt.datetime(y, m, d, hh, mm, tzinfo=dt.timezone.utc).timestamp()

    (tmp_path / "gen.err.2").write_text(_row(3 + 10 / 60) + "\n" + _row(5.0) + "\n")
    (tmp_path / "gen.err.1").write_text(_row(0 + 40 / 60) + "\n" + _row(1 + 20 / 60) + "\n")
    monkeypatch.setattr(qmd_contention, "birth_and_mtime", _fake_stats({
        "gen.err.2": (epoch(2026, 11, 20, 3), epoch(2026, 11, 20, 8)),
        "gen.err.1": (epoch(2026, 11, 24, 0, 34), epoch(2026, 11, 24, 2)),
    }))
    reg = tmp_path / "regression.log"
    # Local stamps: 2026-11-23 16:00 PST is 2026-11-24T00:00Z, so this window holds the
    # newer generation's two rows and none of the older one's.
    reg.write_text(
        "2026-11-23 16:00:00,000 [INFO] lloyd-workers.automod-regression: measuring "
        "abcdef12 against 12345678 (1 pending)\n"
        "2026-11-23 17:30:00,000 [INFO] lloyd-workers.automod-regression: abcdef12: "
        "success — no regression\n")
    out = tmp_path / "nested" / "join.json"

    rc = qmd_contention.main(["--daemon-log-glob", str(tmp_path / "gen.err*"),
                              "--regression-log", str(reg), "--json", str(out)])
    assert rc == 0
    data = json.loads(out.read_text())
    assert data["query_rows"] == 4
    assert data["log_span_utc"][0].startswith("2026-11-20")
    assert data["log_span_utc"][1].startswith("2026-11-24")
    assert data["recall_doc_leg__pin"]["total_ms"]["n"] == 2
    assert data["recall_doc_leg__no_pin"]["total_ms"]["n"] == 2
    assert json.loads(capsys.readouterr().out)["query_rows"] == 4


# --- the join can be cut to a card's window (#4856) -----------------------------

#: Two generations one day apart, so a bound has something to exclude. Each file's rows
#: are at 01:00/03:00/05:00Z of its own creation day, which is the day `generation_span`
#: gives it from the faked `stat -c %W` below.
WIN_GENS = {
    "win.err.1": (dt.datetime(2026, 11, 10, tzinfo=dt.timezone.utc),
                  _row(1) + "\n" + _row(3) + "\n" + _row(5) + "\n"),
    "win.err.2": (dt.datetime(2026, 11, 12, tzinfo=dt.timezone.utc),
                  _row(1) + "\n" + _row(3) + "\n" + _row(5) + "\n"),
}
#: Local stamps (PST, UTC−8) → 2026-11-10T01:00Z–03:00Z and 2026-11-12T00:00Z–07:00Z, so
#: one pin window sits on the older generation and one on the newer.
WIN_REG = """2026-11-09 17:00:00,000 [INFO] lloyd-workers.automod-regression: measuring aaaaaaaa against 11111111 (1 pending)
2026-11-09 19:00:00,000 [INFO] lloyd-workers.automod-regression: aaaaaaaa: success — no regression
2026-11-11 16:00:00,000 [INFO] lloyd-workers.automod-regression: measuring bbbbbbbb against 22222222 (1 pending)
2026-11-11 23:00:00,000 [INFO] lloyd-workers.automod-regression: bbbbbbbb: success — no regression
"""


def _win_fixture(tmp_path, monkeypatch):
    def epoch(d):
        return d.timestamp()

    table = {name: (epoch(born), epoch(born) + 6 * 3600)
             for name, (born, _) in WIN_GENS.items()}
    for name, (_, text) in WIN_GENS.items():
        (tmp_path / name).write_text(text)
    monkeypatch.setattr(qmd_contention, "birth_and_mtime", _fake_stats(table))
    reg = tmp_path / "regression.log"
    reg.write_text(WIN_REG)
    return reg


def test_a_bound_row_set_is_the_closed_interval_it_names():
    """`window_rows` is the filter the card's figures were always cut with, by hand.

    Closed on both ends, one-sided bounds allowed, and no bound means the whole read, which
    is what keeps every existing caller's output identical. `parse_utc` is the other half:
    the daemon log is UTC with no date and the runner's stamps are local, so a bound with no
    offset has to mean UTC here and not the machine's clock.
    """
    d0 = dt.datetime(2026, 11, 10, tzinfo=dt.timezone.utc)
    rows = [{"ts": d0 + dt.timedelta(hours=h), "ms": 1} for h in (0, 3, 6, 9)]
    assert [r["ts"] for r in window_rows(rows)] == [d0 + dt.timedelta(hours=h)
                                                    for h in (0, 3, 6, 9)], \
        ("no bound must hand back all four rows; the expected set is spelled out rather than "
         "taken from `rows` again, so this fails if an unbounded call drops or duplicates one")
    assert [r["ts"] for r in window_rows(rows, start=d0 + dt.timedelta(hours=3),
                                        end=d0 + dt.timedelta(hours=6))] == \
        [d0 + dt.timedelta(hours=3), d0 + dt.timedelta(hours=6)], "the interval is not closed"
    assert len(window_rows(rows, start=d0 + dt.timedelta(hours=6))) == 2
    assert len(window_rows(rows, end=d0 + dt.timedelta(hours=3))) == 2
    assert qmd_contention.parse_utc("2026-11-10T00:02Z") == dt.datetime(
        2026, 11, 10, 0, 2, tzinfo=dt.timezone.utc)
    assert qmd_contention.parse_utc("2026-11-10 00:02").utcoffset() == dt.timedelta(0), \
        "a bound with no offset must be read as UTC, the clock the daemon log uses"
    assert qmd_contention.parse_utc("2026-11-10T00:02+09:00") == dt.datetime(
        2026, 11, 9, 15, 2, tzinfo=dt.timezone.utc), "an explicit offset was discarded"


def test_the_window_flags_cut_the_join_to_the_cards_window(tmp_path, monkeypatch, capsys):
    """The CLI seam: the same logs, three commands, three different figures (#4856).

    `analyse` prices a pin's duty cycle against the span of the rows it is handed, so a
    card's window has to reach it as a set of rows. Before this the CLI could only report
    the whole rotated read — 921,166 rows over 2,203 pin windows on this box as at
    2026-12-04 — and the card's 418.6 h / 352,281-row window could not be re-emitted at all,
    which is the whole of #4856. The bound is asserted three ways: the sub-window's rows,
    span and pin windows, the bounds echoed back into the report, and the whole-read path
    still reporting everything with both bounds null.
    """
    reg = _win_fixture(tmp_path, monkeypatch)
    argv = ["--daemon-log-glob", str(tmp_path / "win.err*"), "--regression-log", str(reg)]

    out_all = tmp_path / "all.json"
    assert qmd_contention.main(argv + ["--json", str(out_all)]) == 0
    whole = json.loads(out_all.read_text())
    assert whole["query_rows"] == 6
    assert whole["pin_windows"] == 2
    assert whole["span_h"] == 52.0
    assert whole["recall_doc_leg__pin"]["total_ms"]["n"] == 5
    # duty cycle is pin coverage over the span of the rows: both fixture windows clipped to
    # those rows' 52 h come to 7 h, and no bound cuts anything.
    assert whole["pin_fraction_of_time"] == 0.1346
    assert whole["window_utc"] == {"start": None, "end": None}, \
        "an unbounded run must record that it is unbounded rather than claim a window"
    assert "\n  " in out_all.read_text(), "--json must stay pretty-printed for a .json path"

    out_win = tmp_path / "nested" / "win.jsonl"
    assert qmd_contention.main(argv + [
        "--window-start", "2026-11-12T00:30Z", "--window-end", "2026-11-12T05:30Z",
        "--json", str(out_win)]) == 0
    line = out_win.read_text()
    assert line.count("\n") == 1 and line.endswith("\n"), \
        "a .jsonl witness is one run per line, which is what makes it committable and diffable"
    bounded = json.loads(line)
    assert line == json.dumps(bounded, sort_keys=True, default=str) + "\n"
    assert bounded["query_rows"] == 3 and bounded["span_h"] == 4.0
    assert bounded["pin_windows"] == 1, "the older generation's pin window outlived its rows"
    assert bounded["log_span_utc"] == ["2026-11-12T01:00:00+00:00",
                                      "2026-11-12T05:00:00+00:00"]
    assert bounded["window_utc"] == {"start": "2026-11-12T00:30:00+00:00",
                                     "end": "2026-11-12T05:30:00+00:00"}
    assert bounded["recall_doc_leg__pin"]["total_ms"]["n"] == 3
    assert bounded["recall_doc_leg__no_pin"]["total_ms"]["n"] == 0
    assert bounded["pin_fraction_of_time"] == 1.0, \
        ("duty cycle is covered pin time over the span of the rows it is given, and this "
         "slice sits wholly inside the 00:30–05:30Z window: it is the figure §1 says moves "
         "with the window, which is why it is pinned on the bounded path and not only in "
         "the witness")

    capsys.readouterr()  # every run prints its report; keep only the one being read
    assert qmd_contention.main(argv + ["--window-start", "2026-11-12T00:30Z"]) == 0
    only_start = json.loads(capsys.readouterr().out)
    assert only_start["query_rows"] == 3
    assert only_start["window_utc"] == {"start": "2026-11-12T00:30:00+00:00",
                                        "end": None}

    assert qmd_contention.main(argv + ["--window-end", "2026-11-10T04:00Z"]) == 0
    only_end = json.loads(capsys.readouterr().out)
    assert only_end["query_rows"] == 2 and only_end["span_h"] == 2.0
    assert only_end["window_utc"] == {"start": None, "end": "2026-11-10T04:00:00+00:00"}


# --- who else is on the card (#4631, over #4474's wording) ----------------------

def test_the_docstring_names_the_card_the_daemon_conf_pins():
    """#4474: the module's prose and the daemon's own pin cannot disagree.

    This is the rail a card move spends. Nothing here knows which card qmd runs on:
    the number comes from the conf, so moving the daemon off it is what turns this red.
    """
    card = pinned_card()
    if card is None:
        pytest.skip(f"{QMD_PROGRAM_CONF} is absent here, so nothing pins a card to agree with")
    assert card.isdigit(), (f"{QMD_PROGRAM_CONF.name} sets CUDA_VISIBLE_DEVICES={card!r}, "
                            "which is not a card index this docstring could name")
    named = set(_CARD_MENTION.findall(qmd_contention.__doc__ or ""))
    assert named == {card}, (
        f"eval/qmd_contention.py names card(s) {sorted(named)}, but "
        f"{QMD_PROGRAM_CONF.name} pins {card}")


def test_no_file_of_the_join_teaches_the_card_qmd_left():
    """#4474: the retired pairing must not survive in either file of the join.

    This file's own bytes are in scope: its docstring taught the retired pairing once.
    Runs even with the conf absent -- what is asserted is about the prose, not the card.
    """
    if pinned_card() == LEFT_CARD:
        pytest.skip("qmd is back on the card this test retires")
    for f in (Path(qmd_contention.__file__), Path(__file__)):
        named = set(_CARD_MENTION.findall(f.read_text()))
        assert LEFT_CARD not in named, (
            f"{f.name} still names card {LEFT_CARD}, which qmd's daemon left on 2026-11-10")


def test_the_docstring_names_the_watcher_as_a_co_resident_tenant():
    """#4631, over #4474's wording: the pin is not the card's only other tenant.

    The node before this one required a sentence matching 'only ... tenant', so the
    docstring stayed wrong while the suite stayed green: `agent-qmd-watcher` sets the
    same CUDA_VISIBLE_DEVICES as the daemon in its own supervisord conf, and its
    re-embeds are load on the card that no `/query` line shows. What must be pinned is
    that the watcher is named as co-resident, and that TTS is not placed here at all.
    """
    doc = qmd_contention.__doc__ or ""
    for s in _sentences(doc):
        if "tts" in s.lower():
            assert not _CO_RESIDENT.search(s), f"TTS is still placed on qmd's card: {s!r}"
    tenants = [s for s in _sentences(doc) if "watcher" in s.lower()]
    assert tenants, ("the docstring does not mention agent-qmd-watcher at all, and it is "
                     "one of the two things co-resident with production qmd")
    assert any(_CO_RESIDENT.search(s) for s in tenants), (
        f"no sentence places the watcher on qmd's card: {tenants}")
    assert any("pin" in s.lower() for s in tenants), (
        f"the tenant sentence names the watcher but not the eval pin beside it: {tenants}")


# --- the recorded figure (#4631) ------------------------------------------------

def test_the_gpu_4_figure_is_recorded_and_says_how_it_was_dated():
    """The card is the deliverable; this keeps it honest as a record.

    Every figure below is the corrected join over 2026-11-10T00:02Z→2026-11-27T10:42Z:
    352,281 rows, 339 windows, duty cycle 0.0481, the recall doc leg 198 ms p50 and mean
    213.2 ms outside. The needles chosen are the parts a later reader cannot re-derive —
    the rerank arm's sample size, how an undated rotated log got its dates, and that the
    machine-readable rows live in `$LLOYD_DATA/eval` and `/tmp` is tmpfs, so nothing
    survives there to be checked against.
    """
    assert CARD.exists(), f"{CARD} is where the GPU-4 join's figure belongs"
    card = CARD.read_text()
    for needle in ("2026-11-10T00:02", "2026-11-27T10:42", "418.6", "0.0481", "352,281",
                   "213.2", "339", "not priced", "tmpfs", "--daemon-log-glob",
                   "stat -c %W", "$LLOYD_DATA/eval"):
        assert needle in card, f"the card no longer states {needle!r}"
    assert "p95" in card, "the card must give p95 beside p50, or it hides the tail"
    assert re.search(r"22 (of them |rows )?(landed inside|inside a pin|against)", card) \
        or "22 rows" in card, "the rerank arm's sample size is unpinned"
    assert re.search(r"86,400", card), \
        "the card no longer states how far the old per-file dating was off"


# --- the bytes behind the card's window (#4856) ---------------------------------

def test_the_committed_witness_holds_every_figure_the_card_quotes():
    """The card's headline window is now re-derivable from bytes in this repo (#4856).

    Read only from `WITNESS` — never from the live `agent-qmd-daemon.err*` set, which
    supervisord rotates every 1.9–3.0 days and which deletes this window's 2026-11-10 start
    generation by generation. Every value below is what §6's bounded command emits, and
    each one is also checked against the prose so a re-typed figure that disagrees with the
    witness goes red here rather than shipping a card whose numbers nobody can re-derive.
    """
    assert WITNESS.exists(), (
        f"{WITNESS} is the committed witness the card points at; without it the card's "
        "figures live only in prose")
    assert not WITNESS.with_suffix(".json").exists(), \
        "a .json witness is ignored by .gitignore (*.json) and so cannot be landed"
    text = WITNESS.read_text()
    assert text.count("\n") == 1 and text.endswith("\n"), \
        "the witness is one --json run per line, which is the .jsonl form the CLI writes"
    d, card = json.loads(text), CARD.read_text()
    assert d["window_utc"] == {"start": "2026-11-10T00:02:00+00:00",
                              "end": "2026-11-27T10:42:00+00:00"}, \
        "the report must say which window it is, or it reads as the whole log"
    assert d["log_span_utc"] == ["2026-11-10T00:02:31.644000+00:00",
                                "2026-11-27T10:41:25.857000+00:00"], \
        "the first and last rows inside the bounds are what the card's 418.6 h is"
    assert d["query_rows"] == 352281
    assert d["span_h"] == 418.6
    assert d["pin_windows"] == 339
    assert d["pin_fraction_of_time"] == 0.0481
    assert d["rerank__pin"]["total_ms"]["n"] == 22
    assert d["rerank__no_pin"]["total_ms"]["n"] == 624
    assert d["recall_doc_leg__no_pin"]["total_ms"]["n"] == 320392
    assert d["recall_doc_leg__no_pin"]["total_ms"]["mean"] == 213.2
    assert d["minutes_with_any_request"] == 8460
    assert d["minutes_with_10plus_requests"] == 4141
    for figure in (f"{d['query_rows']:,}", str(d["span_h"]),
                   str(d["pin_fraction_of_time"]),
                   f"{d['minutes_with_any_request']:,}",
                   f"{d['minutes_with_10plus_requests']:,}",
                   str(d["recall_doc_leg__no_pin"]["total_ms"]["mean"])):
        assert figure in card, \
            f"the witness says {figure} and the card no longer quotes it"


def test_the_card_points_at_committed_bytes_and_bounds_its_own_rerun():
    """§6 tells the reader where the bytes are and how to re-emit them (#4856).

    The paragraph this replaces said the copy the card was drafted from was in `/tmp` and
    gone. Two things were wrong about that: the file is still on disk, and it is not this
    card's set anyway — it is the superseded −8 h read, span 418.7 h with the rerank arms at
    n=19 inside and 627 outside against this card's 418.6 h and 22 and 624. And the re-run
    command used to name no window, so a reader copying it got the whole rotated read
    (921,166 rows / 2,203 pin windows as at 2026-12-04), not the figures above the fence.
    """
    card = CARD.read_text()
    s6 = _section(card, "## 6.")
    rel = str(WITNESS.relative_to(ROOT))
    assert rel in s6, f"§6 does not name the committed witness {rel}"
    # The byte count is quoted as the command's own output, but as a comment: a bare `1789`
    # line inside a ```bash fence is a command a reader copies, and copying the fence whole
    # then dies on `1789: command not found`. Review attempt 1 refused this section for a
    # fence that exited 2 when copied, so the printed fence has to be the runnable one.
    assert f"wc -c < {rel}\n# {WITNESS.stat().st_size}\n" in card, \
        ("§6 must quote the witness's byte count as the command's own output — the real "
         f"{WITNESS.stat().st_size} B, commented so the fence still runs when copied")
    for block in re.findall(r"```bash\n(.*?)\n```", card, re.S):
        for line in block.strip().splitlines():
            assert not re.fullmatch(r"\d[\d,]*", line.strip()), \
                (f"a bash fence in the card prints {line.strip()!r} as its own line, so a "
                 "reader copying the fence runs the answer instead of the command")
    raw, argv = _bash_argv(s6, "--daemon-log-glob")
    pat = argv[argv.index("--daemon-log-glob") + 1]
    assert pat.endswith("/agent-qmd-daemon.err*"), \
        f"§6's glob argument parses to {pat!r}, not the daemon log set"
    assert shlex.quote(pat) in raw, \
        "§6's glob is unquoted in the fence, so bash expands it and argparse exits 2"
    assert not pat.startswith("~"), \
        "a quoted '~' is never expanded: the printed pattern has to be an absolute path"
    assert sum(1 for tok in argv if re.search(r"\.err(\.\d+)?\*?$", tok)) == 1, \
        "the fence as printed hands argparse one argument per generation; it takes one pattern"
    for flag, bound in (("--window-start", "2026-11-10T00:02Z"),
                        ("--window-end", "2026-11-27T10:42Z")):
        assert argv[argv.index(flag) + 1] == bound, \
            f"§6's {flag} is not the bound this card's window was cut with"
    assert WITNESS.name not in argv[argv.index("--json") + 1], \
        "§6's command writes the witness: copying it would overwrite the record it points at"
    assert "it is gone" not in s6, \
        "§6 is back to claiming the /tmp copy is gone; it is on disk at 2,490 B"
    for needle in ("/tmp/qmd_gpu4_contention.json", "2,490", "418.7", "19", "627",
                   "tmpfs", "$LLOYD_DATA/eval", "--daemon-log-glob"):
        assert needle in s6, f"§6 no longer states {needle!r}"
    assert "518,118" in s6 or "921,166" in s6, \
        "§6 must say what the unbounded read holds, or a reader cannot tell the two apart"
    assert "§5's table" not in card, \
        "the two-offset table is in §4; the header and §3 used to send a reader to §5 for it"


def test_the_card_dates_its_generations_at_write_time_not_by_suffix():
    """§5 is a reading of one afternoon, not an address that survives a rotation (#4856).

    It used to read 'spread over four generations on this box right now (`.err.3` holds its
    2026-11-10 start)'. There are eight files and the start sits in `.err.6`, because
    rotations here run 1.9–3.0 days apart and every one of them renames every suffix. A
    reader told a number and a suffix is told something that stops being true within a week;
    a reader told `stat -c %W` can find it in any month.
    """
    card = CARD.read_text()
    s5 = _section(card, "## 5.")
    for needle in ("2026-12-04", "eight generations", ".err.6", "stat -c %W", "suffix"):
        assert needle in s5, f"§5 no longer states {needle!r}"
    assert "four generations" not in card, \
        "a generation count has moved again; state it as a dated reading"
    assert re.findall(r"\.err\.\d+", card) == [".err.6"], (
        "every `.err.N` the card names is a pointer that moves within days: §4 used to name "
        "`.err.1` and §5 used to name `.err.3`, and both were false within a week, so only "
        "§5's dated reading may carry a suffix now")
