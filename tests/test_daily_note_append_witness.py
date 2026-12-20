"""#1799 — the delayed witness for a confirmed daily-note alert append.

What was broken. `app.autonomy.append_daily_alert_line` confirms its own append by
reading the note back (`landed = entry in path.read_text(...)`, `app/autonomy.py`),
and that verification can only ever be true of the instant it runs. The
2026-09-27 21:14 fleet-watchdog alarm is the shape it cannot see: the write was
confirmed, the writer returned True, ten minutes later the note was rewritten from an
older snapshot (mtime moved to 21:24:12, content byte-identical to `HEAD`), and the
alarm was gone with nobody the wiser (#1736 owed entry 3). No instrument on this box
witnessed it — `~/obsidian/memory/audit/writes.jsonl` records only the `vault_write`
route.

What the fix is, and where the seam is. On a CONFIRMED append the writer adds one
JSONL row `{ts, note_path, line_sha256, entry_prefix}` to
`~/lloyd-data/alerts/daily-note-appends.jsonl`, and a new leg of the health script
re-reads the last 48 h of those rows and reports any line whose sha is no longer in
its note.

The boundary is a process boundary twice over, and neither half of it is importable
from the other:

  * the writer runs inside `lloyd-backend`, the leg runs in a `python3` the operator
    or an agent starts out of a skill — the ledger file is the only thing between
    them. So the round-trip test feeds the leg a ledger the WRITER wrote, and a row
    the leg's own reader cannot parse would never surface as a failure of the writer.
  * the leg lives in `~/obsidian/skills/system-health-check/system_health_check.py`,
    a vault file with no importable module, so this loads it with
    `importlib.util.spec_from_file_location` exactly as
    `tests/test_system_health_check_vault_sync.py` does, and the CLI seam
    (`--component daily_note_appends`) is exercised by running the script.

Deliberate choices the tests pin, because each is a place a later "improvement"
would quietly break the witness:

- **No dedupe.** `~/obsidian/memory/2026-09-27.md` holds 13 same-shaped alert lines
  and the fleet-watchdog line re-fires on a 6 h cooldown, so N re-fires must be N
  rows. A ledger that collapsed them would hide 12 re-fires from the one check that
  exists to catch a loss (#1727 ruled the same about the read-back).
- **The witness cannot change the writer's answer.** The caller is a scheduler tick.
- **`0 rows examined` is never a clean verdict.** The question is askable of an empty
  input, so the denominator travels with the verdict.
- **A loss names a path and a sha and no cause.** The note has three mutators — this
  writer, `app/post_capture.py:467-499`, and inbound Obsidian Sync (#1752/#1753).

Ledger path and note directory are both honoured per call through
`LLOYD_DAILY_NOTE_APPEND_LEDGER` / `LLOYD_DAILY_NOTE_DIR`, so nothing here writes
into the production ledger or the real vault. And the pair is ONE invariant (#2213):
a confirmed append whose note dir is redirected while the ledger is not leaves NO
witness row at the default ledger. On 2026-10-04 exactly that combination —
`LLOYD_DAILY_NOTE_DIR=$(mktemp -d)`, the ledger variable unset — put the live
ledger's only row in from one synthetic probe, and the leg reported `witnessed
(1 rows examined, 0 lost)` off zero production appends. The skip logs exactly one
WARNING naming both variables, and `tests/conftest.py` gives the suite a scratch
default for the ledger, so the combination cannot resolve to the live file twice
over: the writer refuses it, the environment never defaults to it.
"""
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

# The leg's script lives in the vault, not this repo (same seam as the vault_sync
# tests): default is the real file, `LLOYD_SHC_SCRIPT` points at a candidate copy.
SCRIPT = Path(os.environ.get("LLOYD_SHC_SCRIPT")
              or Path.home() / "obsidian/skills/system-health-check/system_health_check.py")
SKILL = Path(os.environ.get("LLOYD_SHC_SKILL") or (SCRIPT.parent / "SKILL.md"))
LEDGER_ENV = "LLOYD_DAILY_NOTE_APPEND_LEDGER"

# Red, never skipped: this file is the only evidence for four of the five clauses, so
# a skip here would drop all of it at once and still report a green suite — which is
# how the sibling vault_sync test is written too (it asserts on the same seam).
assert SCRIPT.exists(), (
    f"{SCRIPT} is the leg's own file and it is not there, so there is no leg to "
    "test — the writer half would still pass and the delayed check would be untested")


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


shc = _load_module("_shc_daily_note", SCRIPT)

from app.data_root import ACCOUNT_HOME, production_data_root  # noqa: E402
import app.autonomy as A  # noqa: E402


def _rows(ledger: Path):
    if not ledger.exists():
        return []
    return [json.loads(line) for line in
            ledger.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.fixture()
def witness(tmp_path, monkeypatch):
    """A note directory, an empty ledger path, and the env that points at both.

    The note file is created by the writer on the first append, so the first append
    is not flattered by a fixture that made the file beforehand.
    """
    notes = tmp_path / "notes"
    notes.mkdir()
    ledger = tmp_path / "alerts" / "daily-note-appends.jsonl"
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(notes))
    monkeypatch.setenv(LEDGER_ENV, str(ledger))
    return {"notes": notes, "ledger": ledger}


def _today():
    return datetime.now().strftime("%Y-%m-%d")


def _alert_lines(note: Path):
    """The alert-shaped lines of a note, front matter and headings excluded."""
    import re
    return [ln for ln in note.read_text(encoding="utf-8").splitlines()
            if re.match(r"^- \d\d:\d\d [A-Z]{2,5} — ", ln)]


# ---------------------------------------------------------------- cl. 1: rows ---
def test_every_confirmed_append_leaves_one_row_and_re_fires_are_not_deduped(witness):
    """3 legitimate re-fires on one day are 3 rows, each checking its own line.

    Same body twice inside the same minute produces the SAME line text, which is the
    dedupe trap: a ledger keyed on the line would hold 1 row for 3 appends, and 2 of
    the 3 re-fires would become invisible to the check that exists to notice a loss.
    """
    # Three distinct bodies because that is what a real re-fire looks like: the
    # fleet-watchdog line carries the oldest item id and age, so no two of its lines
    # were ever identical (18:38 and 21:14 on 2026-09-27 differ in both). Identical
    # bodies are not refused either — `append_daily_alert_line` has NO pre-write
    # presence check, because #1727 rules one out — so they each land as a duplicate
    # line and each get a row; that case is pinned on its own below.
    for probe in ("oldest item id=1701", "oldest item id=1712", "oldest item id=1735"):
        assert A.append_daily_alert_line(f"fleet watchdog: stalled, {probe}") is True

    rows = _rows(witness["ledger"])
    assert len(rows) == 3, (
        "three confirmed appends left "
        f"{len(rows)} witness row(s) — the ledger must not dedupe re-fires (#1727)")
    assert len({r["line_sha256"] for r in rows}) == 3, rows

    note = witness["notes"] / f"{_today()}.md"
    lines = _alert_lines(note)
    assert len(lines) == 3, f"the note holds {len(lines)} alert line(s): {lines}"
    by_sha = {hashlib.sha256(line.encode("utf-8")).hexdigest(): line for line in lines}
    for row in rows:
        # `line` joins the set in #4658: without the whole text a confirmed append that
        # is later rewritten away cannot be re-landed at all. The rest of the shape is
        # unchanged, and the sha is STILL over `line` — which is what lets a re-land
        # append the stored text and make this row's own sha match again.
        assert set(row) == {"ts", "note_path", "line_sha256", "entry_prefix",
                            "line"}, row
        assert row["note_path"] == str(note)
        assert row["line_sha256"] in by_sha, "the row must hash a line of its note"
        assert row["line"] == by_sha[row["line_sha256"]], (
            "each row names the one line it witnessed, byte for byte — three re-fires "
            "sharing a hint would be indistinguishable to a repair")
        assert row["entry_prefix"] == by_sha[row["line_sha256"]][:80]
        assert datetime.fromisoformat(row["ts"]).tzinfo is not None, (
            f"ts {row['ts']!r} carries no offset, so a later reader cannot "
            "subtract it from an aware now()")

    # (There is no "a repeat returns False" assertion to make here: the writer has no
    # pre-write presence check at all, so a repeat does not return False — see the
    # next test, which pins what a repeat actually does.)


def test_an_unconfirmed_append_leaves_no_row_at_all(witness, tmp_path, monkeypatch):
    """No row for a line that did not land, and none written before the read-back.

    A row for an append that failed would make the leg report a loss the writer
    itself manufactured, which is the fastest way to teach everyone to ignore it.
    """
    broken = tmp_path / "mem"
    broken.mkdir()
    (broken / f"{_today()}.md").write_text("---\ntype: note\n---\n\n", encoding="utf-8")
    os.chmod(broken / f"{_today()}.md", 0o400)        # unwritable: the append fails
    witness["notes"].rmdir()
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(broken))
    try:
        assert A.append_daily_alert_line("this line never lands") is False
    finally:
        os.chmod(broken / f"{_today()}.md", 0o600)
    assert _rows(witness["ledger"]) == []


# ----------------------------------------------------- cl. 2: the writer's answer ---
def test_an_unwritable_ledger_changes_neither_answer_nor_raises(witness, tmp_path,
                                                                monkeypatch):
    """Ledger refused three different ways: True is still True, and nothing raises.

    The witness is an observer of a scheduler tick's log line. If it could raise, or
    flip the return, the fix for a lost alarm would become a new way to lose runs.
    """
    body = "fleet watchdog: scheduler may be stalled"

    # (a) the ledger's parent is a regular file, so mkdir() refuses.
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv(LEDGER_ENV, str(blocker / "sub" / "daily-note-appends.jsonl"))
    assert A.append_daily_alert_line(body + " (a)") is True

    # (b) the ledger path itself is a directory, so open(..., "a") refuses.
    a_dir = tmp_path / "led_is_a_dir"
    a_dir.mkdir()
    monkeypatch.setenv(LEDGER_ENV, str(a_dir))
    assert A.append_daily_alert_line(body + " (b)") is True

    # (c) the ledger's directory exists but is not writable.
    cold = tmp_path / "cold"
    cold.mkdir(mode=0o500)
    monkeypatch.setenv(LEDGER_ENV, str(cold / "daily-note-appends.jsonl"))
    assert A.append_daily_alert_line(body + " (c)") is True

    # (d) and the False path still answers False with a healthy ledger waiting.
    monkeypatch.setenv(LEDGER_ENV, str(witness["ledger"]))
    broken = tmp_path / "mem"
    broken.mkdir()
    note = broken / f"{_today()}.md"
    note.write_text("---\ntype: note\n---\n\n", encoding="utf-8")
    os.chmod(note, 0o400)
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(broken))
    try:
        assert A.append_daily_alert_line("never lands") is False
    finally:
        os.chmod(note, 0o600)


# --------------------------------------------------------- cl. 3: the delayed loss ---
def _confirm_an_append_then_clobber(witness):
    """Append for real, remember the note's pre-append bytes, then restore them.

    This is the 2026-09-27 sequence: a confirmed append that returned True, then a
    write-back of the pre-append content. `git checkout HEAD -- <note>` is the real
    route (that is how the 09-27 note got byte-identical to HEAD); restoring the
    bytes the note held before the append is the same state change, without a vault
    checkout in a unit test.
    """
    note = witness["notes"] / f"{_today()}.md"
    # The pre-append state has to be captured BEFORE the append, and for the first
    # append of the day it is "the file does not exist" — restoring the note as it
    # read AFTER the append would restore the line we are trying to lose.
    before = note.read_text(encoding="utf-8") if note.exists() else None
    assert A.append_daily_alert_line("fleet watchdog: scheduler may be stalled") is True
    landed = note.read_text(encoding="utf-8")
    assert "fleet watchdog" in landed, "the append must land before we lose it"
    assert landed != (before or ""), "the append must have changed the note"
    lost_row = _rows(witness["ledger"])[-1]
    if before is None:
        note.unlink()
    else:
        note.write_text(before, encoding="utf-8")
    assert not note.exists() or "fleet watchdog" not in note.read_text(encoding="utf-8")
    return note, lost_row, before


def test_a_note_restored_after_a_confirmed_append_is_reported_lost(witness):
    """The exact case the return-time read-back cannot see, seen hours later."""
    note, lost_row, pre = _confirm_an_append_then_clobber(witness)

    result = shc.check_daily_note_appends(ledger=witness["ledger"])
    assert result["state"] == shc.DAILY_NOTE_APPENDS_LOST, result
    assert result["healthy"] is False
    assert result["rows_examined"] == 1
    assert result["rows_lost"] == 1
    assert lost_row["line_sha256"] in shc.daily_note_appends_reason(result), (
        "the report must name the row's sha, or the reader has nothing to look up")
    assert str(note) in shc.daily_note_appends_reason(result)
    assert result["lost"][0]["note_path"] == str(note)
    assert result["lost"][0]["line_sha256"] == lost_row["line_sha256"]

    # It fails the box, and the reason travels with the failure.
    healthy, reasons = shc.compute_overall([], [], [], None, ["daily_note_appends"],
                                           daily_note_appends=result)
    assert healthy is False
    assert any("no longer in its note" in r and str(note) in r for r in reasons), reasons


def test_a_note_rewritten_from_an_older_snapshot_is_lost_while_the_note_stands(witness):
    """The state 2026-09-27 was actually found in: note present, readable, line gone.

    `_confirm_an_append_then_clobber` has to `unlink` for the first append of the day
    (there is no pre-append image to restore), so that test reaches the leg through
    its unreadable-note branch. This one pre-creates the note, so restoring the
    pre-append bytes leaves a file the leg CAN read and simply cannot find the line
    in — the sha-mismatch branch, which is the one the incident needs and which
    reports a different `why`.
    """
    note = witness["notes"] / f"{_today()}.md"
    pre = ("---\ntype: note\n---\n\n# today\n\n"
           "- 06:55 PDT — a line that was already here\n")
    note.write_text(pre, encoding="utf-8")
    assert A.append_daily_alert_line("fleet watchdog: scheduler may be stalled") is True
    lost_row = _rows(witness["ledger"])[-1]
    assert note.read_text(encoding="utf-8") != pre, "the append must have changed the note"

    note.write_text(pre, encoding="utf-8")          # the older snapshot comes back

    assert note.exists(), "this branch is about a note that is still on disk"
    result = shc.check_daily_note_appends(ledger=witness["ledger"])
    assert result["state"] == shc.DAILY_NOTE_APPENDS_LOST, result
    assert result["rows_examined"] == 1 and result["rows_lost"] == 1, result
    assert result["notes_read"] == 1, "the leg read the note; it was not missing"
    assert result["lost"][0]["why"] == "no line of the note hashes to this sha", (
        f"expected the sha-mismatch branch, not {result['lost'][0]['why']!r}")
    assert result["lost"][0]["line_sha256"] == lost_row["line_sha256"]
    assert str(note) in shc.daily_note_appends_reason(result)


def test_the_leg_reports_no_loss_while_the_line_is_still_in_the_note(witness):
    """Positive control: the same ledger, the line intact, is a pass — not a shrug."""
    assert A.append_daily_alert_line("fleet watchdog: scheduler may be stalled") is True
    result = shc.check_daily_note_appends(ledger=witness["ledger"])
    assert result["state"] == shc.DAILY_NOTE_APPENDS_GREEN, result["detail"]
    assert result["healthy"] is True and result["rows_lost"] == 0
    assert result["rows_examined"] == 1
    assert shc.compute_overall([], [], [], None, ["daily_note_appends"],
                               daily_note_appends=result)[0] is True
    green = shc.daily_note_appends_reason(result)
    assert "no longer in its note" not in green, green
    assert "1 confirmed daily-note alert line" in green, green


def test_a_two_line_alert_body_is_not_reported_lost(witness):
    """A body with a newline lands as several note lines; the row still matches.

    The writer hashes the whole `entry`, so a leg that hashed only the note's first
    line would call a two-line alarm lost while it sat plainly in the note.
    """
    assert A.append_daily_alert_line("first line\nsecond line of the same alert") is True
    result = shc.check_daily_note_appends(ledger=witness["ledger"])
    assert result["state"] == shc.DAILY_NOTE_APPENDS_GREEN, result["detail"]
    assert result["rows_examined"] == 1


# ------------------------------------------------------------ cl. 4: the window ---
def _row_for(note, body, ts):
    return {"ts": ts.isoformat(), "note_path": str(note),
            "line_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "entry_prefix": body[:80]}


def test_identical_repeats_each_get_a_row_even_when_their_sha_is_one_value(witness):
    """Two appends of ONE body are two rows, and one line sha cannot collapse them.

    `append_daily_alert_line` has no pre-write presence check (#1727 rules one out
    precisely so a re-fire stays visible), and the line's only per-fire difference is
    its `HH:MM` stamp — so a same-minute repeat is the same line text twice, and a
    ledger keyed on `line_sha256` would hold 1 row where 2 re-fires happened. That is
    the trap clause 1 names, so it is asserted against the note rather than against a
    count invented here: the rows must equal the appends, and the distinct row shas
    must equal the distinct alert lines the note actually holds — 1 when both appends
    fell in the same minute, 2 when the minute rolled over between them. Which shape
    it saw is in the failure message, so a red run says what it measured.
    """
    assert A.append_daily_alert_line("fleet watchdog: scheduler may be stalled") is True
    assert A.append_daily_alert_line("fleet watchdog: scheduler may be stalled") is True

    note = witness["notes"] / f"{_today()}.md"
    lines = _alert_lines(note)
    assert len(lines) == 2, (
        f"the note holds {len(lines)} alert line(s), not the 2 the writer appended: "
        "a pre-write presence check has appeared")

    rows = _rows(witness["ledger"])
    assert len(rows) == 2, (
        f"{len(rows)} row(s) for 2 confirmed appends — a repeat was deduped")
    assert {r["line_sha256"] for r in rows} == {
        hashlib.sha256(ln.encode()).hexdigest() for ln in lines}, (
        "the row shas are not the note's own line shas")
    assert len({r["line_sha256"] for r in rows}) == len(set(lines)), (
        f"2 rows carry {len({r['line_sha256'] for r in rows})} distinct sha(s) while "
        f"the note holds {len(set(lines))} distinct alert line(s)")


def test_only_rows_inside_the_window_are_examined(witness):
    """A 60 h-old row is out of the 48 h window: not examined, and never a loss.

    The stale row's line is deliberately MISSING from the note. If the window filter
    leaked, this test would report a loss instead of 1 examined.
    """
    note = witness["notes"] / f"{_today()}.md"
    now = datetime.now(timezone.utc)
    fresh_body = "- 07:00 PDT — inside the window"
    stale_body = "- 07:00 PDT — outside the window and gone from the note"
    note.write_text("---\ntype: note\n---\n\n" + fresh_body + "\n", encoding="utf-8")
    witness["ledger"].parent.mkdir(parents=True, exist_ok=True)
    witness["ledger"].write_text(
        "\n".join(json.dumps(r) for r in (
            _row_for(note, fresh_body, now - timedelta(hours=1)),
            _row_for(note, stale_body, now - timedelta(hours=60)))) + "\n",
        encoding="utf-8")

    result = shc.check_daily_note_appends(ledger=witness["ledger"])
    assert result["window_seconds"] == 48 * 3600
    assert result["rows_examined"] == 1, result
    assert result["rows_lost"] == 0
    assert result["state"] == shc.DAILY_NOTE_APPENDS_GREEN


def test_an_empty_or_absent_ledger_is_never_reported_clean(witness):
    """0 rows examined must read as nothing examined, in the dict and on the page."""
    for label, ledger in (("absent", witness["notes"] / "never-written.jsonl"),
                          ("empty", witness["ledger"])):
        if label == "empty":
            # An empty ledger is a real state, not a fixture shortcut: the file
            # exists, holds nothing, and the leg must still refuse to call it clean.
            witness["ledger"].parent.mkdir(parents=True, exist_ok=True)
            witness["ledger"].write_text("", encoding="utf-8")
        result = shc.check_daily_note_appends(ledger=ledger)
        assert result["rows_examined"] == 0, label
        assert result["state"] == shc.DAILY_NOTE_APPENDS_NOTHING, (label, result)
        assert result["state"] != shc.DAILY_NOTE_APPENDS_GREEN, label
        assert result["healthy"] is False, (
            f"{label} ledger answered healthy — an unasked question is not a pass")
        assert "not a clean result" in result["detail"], result["detail"]

        page = shc.format_text([], [], [], None, components=["daily_note_appends"],
                               daily_note_appends=result)
        assert "0 rows examined" in page, page[-500:]
        assert "witnessed" not in page, page[-500:]


def test_rows_the_leg_cannot_parse_are_counted_not_dropped(witness):
    """A ledger that fails its own date filter must not read as 0 rows and a pass.

    The malformed row sits beside a good one: examined counts only what the leg
    actually compared, and the unparseable count is printed next to it.
    """
    note = witness["notes"] / f"{_today()}.md"
    body = "- 07:00 PDT — readable"
    note.write_text("---\ntype: note\n---\n\n" + body + "\n", encoding="utf-8")
    witness["ledger"].parent.mkdir(parents=True, exist_ok=True)
    witness["ledger"].write_text(
        json.dumps(_row_for(note, body, datetime.now(timezone.utc))) + "\n"
        + "{not json\n"
        + json.dumps({"note_path": str(note), "line_sha256": "0" * 64}) + "\n",   # no ts
        encoding="utf-8")

    result = shc.check_daily_note_appends(ledger=witness["ledger"])
    assert result["rows_examined"] == 1, result
    assert result["rows_malformed"] == 2, result
    assert result["state"] == shc.DAILY_NOTE_APPENDS_GREEN
    page = shc.format_text([], [], [], None, components=["daily_note_appends"],
                           daily_note_appends=result)
    assert "2 ledger rows" in page and "NOT examined" in page, page[-400:]


# -------------------------- #2213: the note-dir / ledger pair (cl. 1, 2, 3) ---
def _warning_records(caplog):
    """WARNING-or-worse records this module's logger emitted, rendered.

    #2213's skip has to be ONE line naming both variables: a suppressed witness
    that logs nothing is the silent green the item forbids, and a warning per
    append would bury it under fleet traffic. Filtered to the writer's own
    logger so an unrelated record cannot satisfy the count.
    """
    return [(r.levelname, r.getMessage()) for r in caplog.records
            if r.name == "lloyd-autonomy" and r.levelno >= logging.WARNING]


def test_a_redirected_note_dir_with_the_default_ledger_skips_the_witness_and_warns(
        witness, monkeypatch, caplog):
    """cl. 1 + 2: note dir redirected, ledger not — the line lands, True is True,
    the default ledger's byte size is unchanged, and exactly one WARNING names both
    variables.

    This is the 2026-10-04 shape: `LLOYD_DAILY_NOTE_DIR` at a `mktemp -d`,
    `LLOYD_DAILY_NOTE_APPEND_LEDGER` absent. Before the fix the witness row still
    went to the writer's default ledger — the `witness` fixture points the notes at
    a temp dir and this test deletes the ledger pointer, so the red run shows both
    halves: the ledger grew, and no warning fired.
    """
    from app.paths import DATA_ROOT
    monkeypatch.delenv(LEDGER_ENV, raising=False)
    default = DATA_ROOT / "alerts" / "daily-note-appends.jsonl"
    default.parent.mkdir(parents=True, exist_ok=True)
    default.touch()  # so a leak reads as "grew", not as "no file" — byte-identical
    before = default.stat().st_size
    caplog.set_level(logging.WARNING, logger="lloyd-autonomy")

    assert A.append_daily_alert_line("witness leak probe") is True
    assert len(_alert_lines(witness["notes"] / f"{_today()}.md")) == 1, (
        "the note write itself is not what gets skipped")
    assert default.stat().st_size == before, (
        f"the default ledger moved {default.stat().st_size - before} byte(s) off a "
        f"fixture whose notes live under {witness['notes']} — green evidence no "
        "alarm produced, which is what #2213 forbids")

    warns = _warning_records(caplog)
    assert len(warns) == 1, (
        f"a suppressed witness must log exactly one line, saw {warns!r}")
    level, text = warns[0]
    assert level == "WARNING", level
    assert "LLOYD_DAILY_NOTE_DIR" in text, text
    assert "LLOYD_DAILY_NOTE_APPEND_LEDGER" in text, text


def test_a_redirected_note_dir_with_an_explicit_ledger_witnesses_and_the_leg_reads_it(
        witness, caplog):
    """cl. 3: both variables into one temp dir — exactly one row lands in that ledger,
    its `note_path` is the temp note, and the leg reading that same file counts it
    examined; with the ledger explicit the skip must NOT fire, so no warning either.
    """
    caplog.set_level(logging.WARNING, logger="lloyd-autonomy")
    assert A.append_daily_alert_line("fleet watchdog: scheduler may be stalled") is True

    rows = _rows(witness["ledger"])
    assert len(rows) == 1, f"both vars set must still witness: {len(rows)} row(s)"
    assert rows[0]["note_path"] == str(witness["notes"] / f"{_today()}.md"), rows[0]
    assert _warning_records(caplog) == [], (
        "the skip fired with the ledger explicitly set — it must key on the PAIR, "
        "not on the note dir alone")

    result = shc.check_daily_note_appends(ledger=witness["ledger"])
    assert result["rows_examined"] == 1, result
    assert result["state"] == shc.DAILY_NOTE_APPENDS_GREEN, result["detail"]
    assert result["rows_lost"] == 0


def test_the_items_probe_a_redirected_note_dir_never_reaches_the_default_ledger(tmp_path):
    """The item's own acceptance check, pinned: `LLOYD_DAILY_NOTE_DIR=$(mktemp -d)`
    with the ledger variable unset, in a fresh interpreter, no conftest in sight —
    and `LLOYD_DATA` standing in for the data root so the ledger's byte size is
    measurable the way `wc -c ~/lloyd-data/alerts/...` is on the box.

    Subprocess, because the probe is a process-environment claim: in-process,
    conftest has already set both variables (#2213 cl. 5), and the exact absent
    variable this check depends on cannot be produced by a test node that inherits
    them. The child still logs to stderr through logging's last-resort handler, so
    the WARNING naming both variables is asserted as the probe saw it: exactly one
    line of stderr, carrying both names and the skip's own sentence.
    """
    data = tmp_path / "data"
    data.mkdir()
    ledger = data / "alerts" / "daily-note-appends.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("", encoding="utf-8")
    before = ledger.stat().st_size
    notes = tmp_path / "notes"
    notes.mkdir()

    env = {k: v for k, v in os.environ.items()
           if k not in ("LLOYD_DAILY_NOTE_DIR", LEDGER_ENV, "LLOYD_DATA")}
    env.update({"PYTHONPATH": str(REPO), "LLOYD_DATA": str(data),
                "LLOYD_DAILY_NOTE_DIR": str(notes)})
    proc = subprocess.run(
        [sys.executable, "-c",
         "from app.autonomy import append_daily_alert_line; "
         "print('ok', append_daily_alert_line('witness leak probe'))"],
        capture_output=True, text=True, timeout=180, env=env)

    assert proc.returncode == 0, (proc.stdout[-800:], proc.stderr[-800:])
    assert "ok True" in proc.stdout, proc.stdout
    assert len(_alert_lines(notes / f"{_today()}.md")) == 1, (
        "the probe's note write must still happen; only the witness is skipped")
    assert ledger.stat().st_size == before, (
        f"the probe moved the default ledger {ledger.stat().st_size - before} "
        "byte(s) — the item's check demands byte-identical")
    # ONE line of the child's stderr, not a substring over all of it: the loose
    # form is satisfied by ANY child output naming both variables — a traceback, an
    # unrelated warning that mentions a path — and then this node would be pinning
    # nothing but the byte-identical ledger check above. The skip is exactly one
    # line, and both variable names have to be IN that line, which is what cl. 2
    # asks of a suppressed witness: visible, and legible as this skip.
    warn_lines = [ln for ln in proc.stderr.splitlines()
                  if "LLOYD_DAILY_NOTE_DIR" in ln and LEDGER_ENV in ln]
    assert len(warn_lines) == 1, (
        "the suppressed witness must be exactly ONE stderr line naming both "
        f"variables, saw {len(warn_lines)} in {proc.stderr[-800:]}")
    assert "skipping the daily-note append witness" in warn_lines[0], warn_lines[0]


# --------------------- #2213 cl. 4: the un-override path still witnesses -------
def test_a_confirmed_append_with_no_per_test_override_still_witnesses_to_the_default(
        caplog):
    """cl. 4: with neither variable overridden by the test (both stand at the values
    conftest gives every test — cl. 5 is what makes that ledger a scratch file), a
    confirmed append writes exactly ONE row to `_daily_note_append_ledger()`'s answer.

    This is the witness's reason for existing: it must keep firing on the shape
    production runs, where nothing sets either variable and the writer takes its
    default end to end. A skip keyed on the note dir ALONE would silence it here,
    because conftest always redirects the notes; keying on the pair is what this
    node pins. The row count is a delta, because every other test in the session
    that drives a confirmed append without its own ledger pointer appends to this
    same shared file — which is exactly why the delta is not the proof. The proof
    is the row's own identity: its `line_sha256` hashes a line of the note its
    `note_path` names, the leg's own test of a witness.
    """
    default = A._daily_note_append_ledger()
    assert default == Path(os.environ[LEDGER_ENV]), (
        "with no per-test override the resolver must answer the suite default, "
        f"saw {default} vs {os.environ[LEDGER_ENV]}")
    before = len(_rows(default))
    caplog.set_level(logging.WARNING, logger="lloyd-autonomy")

    assert A.append_daily_alert_line("fleet watchdog: default-path witness") is True

    after = _rows(default)
    assert len(after) == before + 1, (
        f"{len(after) - before} row(s) for one confirmed append at the suite "
        "default — the witness stopped firing on the un-override path")
    mine = after[-1]
    assert "default-path witness" in mine["entry_prefix"], mine
    # A count alone cannot say WHICH append arrived, and this ledger is shared by
    # every test in the session that drives a confirmed append without its own
    # pointer. So the row is pinned by the invariant the leg itself grades: the
    # row's `line_sha256` is the sha256 of a line of the note its `note_path`
    # names, and `entry_prefix` is that line's first
    # `WITNESS_ENTRY_PREFIX_CHARS` characters. A sibling test's row cannot satisfy
    # that, and neither can a witness of a line that never reached the note.
    note = Path(mine["note_path"])
    assert note.parent == Path(os.environ["LLOYD_DAILY_NOTE_DIR"]), (
        f"the row names a note outside the suite's own redirected note dir: {mine}")
    assert note.name == f"{_today()}.md", mine
    assert note.exists(), f"the row names a note that is not on disk: {mine}"
    by_sha = {hashlib.sha256(ln.encode("utf-8")).hexdigest(): ln
              for ln in note.read_text(encoding="utf-8").splitlines()}
    assert mine["line_sha256"] in by_sha, (
        "the row hashes no line of its own note, so the leg could never read this "
        f"append back as witnessed: {mine}")
    assert (mine["entry_prefix"]
            == by_sha[mine["line_sha256"]][:A.WITNESS_ENTRY_PREFIX_CHARS]), mine
    assert _warning_records(caplog) == [], (
        "the skip fired while the ledger had a default — it skips only when the "
        "ledger variable is the one that is absent")


def test_the_resolver_default_stays_under_the_data_root_when_the_note_dir_is_overridden(
        witness, monkeypatch):
    """cl. 4 (second half): the resolver's ANSWER must not move with the note dir.

    `test_the_writer_and_the_leg_default_to_the_same_ledger` below calls the
    resolver and compares its tail against the leg's hardcoded literal to catch a
    data-root cutover. A "fix" that made the resolver consult the note dir would
    turn that drift check into a comparison of a scratch path against `~/lloyd-data/
    ...` — red on the fixture instead of red on a cutover. The skip therefore lives
    in `_witness_daily_note_append`, and this node is the trap notice: with the note
    dir redirected (the `witness` fixture) and the ledger variable deleted, the
    resolver still answers the DATA ROOT's `alerts/daily-note-appends.jsonl`.

    FULL PATH, not the tail — the advisory this round's first review left on the
    node that used to sit here. Asserting only the two components
    `("alerts", "daily-note-appends.jsonl")` is satisfied by a resolver answering
    `<tmp>/alerts/daily-note-appends.jsonl`, which is the very behaviour this node
    exists to forbid: the tail is what a data-root cutover moves, and the PARENT is
    what a note-dir leak moves. So the assertion is equality with
    `DATA_ROOT / "alerts" / "daily-note-appends.jsonl"`, the one expression the
    resolver itself returns, and the fixture's note dir is first pinned to a
    different root so the equality cannot be won by both sides naming one temp dir.
    `DATA_ROOT` and not `production_data_root()` is the anchor because inside an
    automod gate `HOME` is the round's symlink farm and `LLOYD_DATA` points the data
    root at a scratch directory (`app/paths.py`'s header); the production-literal
    half of the drift check stays the seam test's job, on the passwd-derived anchor.
    """
    from app.paths import DATA_ROOT
    monkeypatch.delenv(LEDGER_ENV, raising=False)
    notes = Path(os.environ["LLOYD_DAILY_NOTE_DIR"])   # set by the `witness` fixture
    assert notes != DATA_ROOT and DATA_ROOT not in notes.parents, (
        f"the note dir {notes} IS the data root {DATA_ROOT} or sits under it, so "
        "this node cannot tell a ledger that followed the data root from one that "
        "followed the notes")
    redirected = A._daily_note_append_ledger()   # LLOYD_DAILY_NOTE_DIR set by fixture
    assert redirected == DATA_ROOT / "alerts" / "daily-note-appends.jsonl", (
        f"with the note dir redirected to {notes} and the ledger variable absent, "
        f"the resolver answered {redirected} instead of the data root's own "
        f"{DATA_ROOT / 'alerts' / 'daily-note-appends.jsonl'} — a resolver that "
        "consults the note dir breaks the seam test's drift check on the fixture, "
        "which is why #2213's skip sits in the writer instead")
    assert notes not in redirected.parents, (
        f"the default witness ledger resolves INSIDE the redirected note dir "
        f"{notes}: {redirected}")


# ------------------------ #2213 cl. 5: the suite's own ledger default ----------
def test_the_suite_ledger_default_is_a_scratch_file_not_the_production_ledger():
    """cl. 5: the pytest default for `LLOYD_DAILY_NOTE_APPEND_LEDGER` is a FILE path
    under the scratch directory conftest already builds (the `LLOYD_EGRESS_DB`
    shape), so no in-suite default resolves under the production data root.

    Read off `os.environ` — the state every test that touches neither variable
    actually runs in — and checked against `production_data_root()`, the
    passwd-derived anchor the seam test below uses, so it answers the same inside
    a gate (where `HOME` is a symlink farm) as on the box. The `.jsonl` tail is
    asserted because the tuple at `tests/conftest.py:81` creates DIRECTORIES and
    this store is a file: the directory-shaped version of the same mistake would
    leave every append dying on `IsADirectoryError` — no rows, and a leg reading
    nothing.
    """
    env_default = os.environ.get(LEDGER_ENV, "").strip()
    assert env_default, (
        "conftest must give the suite a default for this variable; unset, every "
        "test that drives a confirmed append resolves the witness to the "
        "production data root — which is the leak #2213 files")
    path = Path(env_default)
    assert path.name.endswith(".jsonl"), f"{path} is a directory-shaped default, not a file"
    assert path.parent.name.startswith(("lloyd-test-state-", "lloyd-test-data-")), (
        f"{path} is not under the scratch directory conftest builds")
    assert production_data_root() not in path.parents, path
    assert path != production_data_root() / "alerts" / "daily-note-appends.jsonl", path


# ------------------- #2213 cl. 6: the witness bytes now have a history ----------
#: The committed extract of the production witness ledger, byte-identical to the
#: vault copy at `backlog/data/daily-note-appends.jsonl` (vault commit `5ff50a5e`).
WITNESS_EXTRACT = (Path(__file__).resolve().parent
                   / "fixtures" / "daily_note_append_witness_2213.jsonl")
#: Where clause 6 asked for those bytes to live, for a reader who can reach it.
VAULT_WITNESS_COPY = Path.home() / "obsidian" / "backlog" / "data" / "daily-note-appends.jsonl"


def test_the_committed_witness_bytes_still_carry_the_quoted_one_fixture_row():
    """cl. 6: the ledger bytes the item quotes are committed, and the quoted report is
    re-derived from THOSE BYTES here — 1 line, 281 bytes, and the one row is the
    fixture-derived one the leg has been reporting green.

    Clause 6's reason is "The witness bytes have no history": the ledger lives at
    `~/lloyd-data/alerts/daily-note-appends.jsonl`, in no git tree, and the single row
    in it is the 2026-10-04 probe that made the leg read
    `witnessed (1 rows examined, 0 lost)` off zero production appends. That copy is in
    the vault (`backlog/data/daily-note-appends.jsonl`, landed under #2213's first
    round), but no node can open it: an automod gate runs with `HOME` at the round's
    symlink farm, where `~/obsidian` does not exist, and a node that opened it would
    skip — `tests/fixtures/.gitignore`'s own header says a skipping node pins nothing.
    So the same bytes are committed here, and every figure the item quotes is read off
    them, exactly as clause 6 asks (`wc -l` of the committed bytes is the figure).

    The line count and byte count are what clause 6 quotes; the rest of the node keeps
    those numbers MEANING something, because `wc -l` of an empty file is 0 and of a
    text file saying "1" is 1. The row must carry the writer's exact key set and an
    80-character `entry_prefix` (`WITNESS_ENTRY_PREFIX_CHARS`), so the extract cannot
    be prose standing in for a witness; and its `note_path` must be a `mktemp -d` path
    outside the vault note dir, because a fixture row is precisely what the item's
    premise is — the day's real alert appends left NO row, which is why this family is
    a witness to a gap and not evidence of health.
    """
    assert WITNESS_EXTRACT.exists(), (
        f"{WITNESS_EXTRACT} is missing: the ledger the item quotes has no history "
        "in this tree, which is what clause 6 exists to fix")
    tracked = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "--error-unmatch",
         str(WITNESS_EXTRACT.relative_to(REPO))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{WITNESS_EXTRACT.relative_to(REPO)} is on disk but NOT tracked — a witness "
        f"nobody can check out is no history at all: {tracked.stderr.strip()}")

    raw = WITNESS_EXTRACT.read_bytes()
    lines = raw.decode("utf-8").splitlines()
    assert len(lines) == 1, (
        f"clause 6's re-derive is `wc -l` of these bytes and the item quotes 1; "
        f"the committed extract has {len(lines)} line(s)")
    assert len(raw) == 281, (
        f"the committed extract is {len(raw)} bytes, not the 281 the item quotes — "
        "either the ledger gained a row or this extract was cut down to fit")
    assert raw.endswith(b"\n") and b"\n\n" not in raw, (
        "JSONL with a blank line is a row the leg skips, and a byte count quoted "
        "from such a file is not the figure `wc -l` answers")

    row = json.loads(lines[0])
    assert set(row) == {"ts", "note_path", "line_sha256", "entry_prefix"}, row
    assert len(row["entry_prefix"]) == A.WITNESS_ENTRY_PREFIX_CHARS, row
    assert len(row["line_sha256"]) == 64, row

    # The quoted figure is not just a count, it is a COUNT OF A FIXTURE ROW — the
    # item's premise, re-derived rather than repeated.
    note = Path(row["note_path"])
    assert note.parent.name.startswith("tmp"), (
        f"the committed row's note is {note}, not a `mktemp -d` directory — if a real "
        "production append ever lands in this extract, this node stops describing the "
        "2026-10-04 gap and must be re-titled, not quietly re-pointed")
    assert not str(note).startswith(str(Path.home() / "obsidian")), (
        f"{note} is inside the vault's real note tree: this row would be a genuine "
        "witness, and the extract's premise (zero production appends witnessed) "
        "would be false")
    assert row["ts"].startswith("2026-10-04T23:26"), row["ts"]

    # Whenever the vault IS reachable (a human's checkout, never a gate), the two
    # copies of these bytes must not have drifted. Guarded, and the node stands on
    # its own without it: this is a cross-check, not the pin.
    if VAULT_WITNESS_COPY.exists():
        assert VAULT_WITNESS_COPY.read_bytes() == raw, (
            f"the vault copy {VAULT_WITNESS_COPY} and the committed extract "
            f"{WITNESS_EXTRACT.relative_to(REPO)} are two histories of one ledger "
            "that no longer agree")


# ------------------------------------------------- the seam: the two default paths ---
def test_the_writer_and_the_leg_default_to_the_same_ledger(monkeypatch):
    """With no override, both halves must resolve one file, or the leg watches nothing.

    The writer asks `app.paths.DATA_ROOT`; the leg is a vault script with no venv and
    cannot import that module, so it hardcodes `~/lloyd-data/...`. Two independent
    literals on one path is the drift this round's own review named: after a data-root
    cutover the writer keeps writing to the new root, the leg keeps reading the old
    one, and it answers `nothing-examined` — which clause 4 makes it refuse to call
    clean, but it is still a witness that silently stopped witnessing, with a green
    suite. Every other test here sets `LLOYD_DAILY_NOTE_APPEND_LEDGER`, so this one
    deletes it.

    The comparison is deliberately HOME-independent, because inside an automod gate
    `HOME` is the round's symlink farm where `~/lloyd-data` is an empty directory
    (`app/paths.py`'s header): the leg's resolved path is checked by its tail, and its
    HARDCODED literal is checked against `production_data_root()`/`ACCOUNT_HOME`, the
    passwd-derived pair that answers the same in a gate as on the box.
    """
    monkeypatch.delenv(LEDGER_ENV, raising=False)
    tail = ("alerts", "daily-note-appends.jsonl")
    writer_default = A._daily_note_append_ledger()
    leg_default = shc._daily_note_append_ledger()
    assert tuple(writer_default.parts[-2:]) == tail, writer_default
    assert tuple(leg_default.parts[-2:]) == tail, leg_default

    hardcoded = PurePosixPath(shc.DAILY_NOTE_APPEND_LEDGER_DEFAULT)
    assert hardcoded.parts[0] == "~", hardcoded
    root_tail = production_data_root().relative_to(ACCOUNT_HOME).parts
    assert hardcoded.parts[1:1 + len(root_tail)] == root_tail, (
        f"the leg hardcodes {hardcoded}, but the production data root is "
        f"{production_data_root()} under {ACCOUNT_HOME} — a cutover moved one "
        "literal and not the other")
    assert hardcoded.parts[1 + len(root_tail):] == tail, hardcoded


# ------------------------------------------------- cl. 5: the CLI and the prose ---
def _run_cli(args, env_extra=None):
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True,
                          text=True, timeout=180, env=env)


def test_the_leg_is_selectable_by_name_and_fails_the_exit_status(witness, tmp_path):
    """`--component daily_note_appends` runs the leg and nothing else.

    Run as a subprocess because that is the only way this leg is ever reached: the
    skill tells a person or an agent to run the script. Exit `3` on a lost line is
    the ERROR surface — nothing imports this file.
    """
    assert "daily_note_appends" in shc.COMPONENTS
    note = witness["notes"] / f"{_today()}.md"
    body = "- 07:00 PDT — the alarm that later vanished"
    note.write_text("---\ntype: note\n---\n\n", encoding="utf-8")     # line NOT in note
    witness["ledger"].parent.mkdir(parents=True, exist_ok=True)
    witness["ledger"].write_text(
        json.dumps(_row_for(note, body, datetime.now(timezone.utc))) + "\n",
        encoding="utf-8")

    proc = _run_cli(["--component", "daily_note_appends", "--format", "json"],
                    {LEDGER_ENV: str(witness["ledger"])})
    assert proc.returncode == 3, (proc.returncode, proc.stdout[-800:], proc.stderr[-400:])
    payload = json.loads(proc.stdout)
    assert payload["daily_note_appends"]["state"] == shc.DAILY_NOTE_APPENDS_LOST
    assert payload["daily_note_appends"]["rows_examined"] == 1
    assert str(note) in proc.stdout and "line_sha256" in proc.stdout
    # Selecting one component must not RUN the others: they stay at their
    # not-measured placeholder instead of producing data or a verdict.
    assert payload["components"] == ["daily_note_appends"], payload["components"]
    assert payload["disk"] == {"healthy": None, "volumes": []}, payload["disk"]

    text_run = _run_cli(["--component", "daily_note_appends"],
                        {LEDGER_ENV: str(witness["ledger"])})
    assert "Daily-Note Append Witness" in text_run.stdout, text_run.stdout[-800:]
    assert "1 rows examined in the last 48 h" in text_run.stdout

    empty = _run_cli(["--component", "daily_note_appends", "--format", "json"],
                     {LEDGER_ENV: str(tmp_path / "nothing-here.jsonl")})
    page = json.loads(empty.stdout)["daily_note_appends"]
    assert page["state"] == shc.DAILY_NOTE_APPENDS_NOTHING
    assert page["rows_examined"] == 0
    assert "not a clean result" in page["detail"]


def test_the_skill_prose_names_the_component_and_every_verdict_state():
    """The prose is how the leg gets run at all, so its states have to be written down.

    Asserted as the four state strings plus the denominator rule: a run that prints
    `nothing-examined` and a skill that never says what that means is how an empty
    ledger becomes "clean" in someone else's summary.
    """
    assert SKILL.exists(), f"{SKILL} is where the prose must live"
    text = SKILL.read_text(encoding="utf-8")
    assert "--component daily_note_appends" in text
    for state in (shc.DAILY_NOTE_APPENDS_GREEN, shc.DAILY_NOTE_APPENDS_LOST,
                  shc.DAILY_NOTE_APPENDS_NOTHING, shc.DAILY_NOTE_APPENDS_UNREADABLE):
        assert state in text, f"the skill never names the {state!r} state"
    assert ("0 examined is never a pass" in text) or ("0 rows examined" in text), (
        "the skill must state that a nothing-examined ledger is not a clean result")
    assert shc.DAILY_NOTE_APPENDS_NOTHING == "nothing-examined", (
        "the skill text quotes this state name literally")


# ------------------------------------- #2694 cl. 4 / cl. 5: the fold above this ---
#
# Two nodes, one per clause, and both drive the REAL fold: `app/discord_notify.py`'s
# daily-note fold (#2694) bounds how many alarm lines reach the note, and this file is
# the only place its two constraints on this layer are checkable. It is a fold with a
# state file, so both nodes set `LLOYD_DAILY_NOTE_FOLD_STATE` alongside this file's
# note-dir and ledger redirects: without the third variable the fold skips itself
# (`_fold_unavailable`, #2213's pair seen from the suppressing side) and both nodes
# would pass for the wrong reason — a silently-skipped precondition being exactly the
# mistake #2213 was filed about.

_FOLD_STALL = ("autonomy scheduler may be stalled: oldest claimable queue item is "
               "185 min old")


def _arm_the_fold(monkeypatch, tmp_path):
    """Point the fold at this test's tmp_path, and pin the live box's transport."""
    from app import discord_notify as dn
    monkeypatch.setenv(dn.DAILY_NOTE_FOLD_STATE_ENV, str(tmp_path / "fold.json"))
    monkeypatch.setattr(dn, "CONFIG",
                        {"discord": {"home_channel": None, "token": ""}},
                        raising=False)
    return dn


def test_a_folded_repeat_writes_no_line_so_the_leg_has_no_row_to_call_lost(
        witness, monkeypatch, tmp_path):
    """Clause 4: the collapse only ever appends or stays silent.

    The reason a bound on this surface may not be a rewrite is this file's own leg:
    every confirmed append leaves a row carrying its line's sha, and the leg books
    `line-lost` / exit 3 for a row whose sha matches no line of its note. A collapse
    that edited the earlier line to append `x3` would therefore manufacture a false
    "a confirmed alert line vanished" outage on every day it ran — a red daily-note
    alert invented by the fix for a noise problem.

    So the second fire of the family writes NOTHING: one bullet in the note, one row
    in the ledger, and the leg walks that ledger against the note as it exists after
    the collapsed run and reports all-witnessed. `rows_examined == 1` is half the
    assertion; a ledger that had grown a row for a line nobody wrote would report
    `0 lost` just as happily if the collapse had also rewritten the note, and this is
    the shape the leg would then call `1 of 2 rows lost`.
    """
    import asyncio

    dn = _arm_the_fold(monkeypatch, tmp_path)
    asyncio.run(dn.discord_alert(_FOLD_STALL))
    asyncio.run(dn.discord_alert(_FOLD_STALL.replace("185 min", "250 min")))

    note = witness["notes"] / f"{_today()}.md"
    lines = _alert_lines(note)
    rows = _rows(witness["ledger"])
    assert len(lines) == 1, (
        f"two fires of one alarm family left {len(lines)} lines, so the fold did not "
        "stay silent on the repeat: " + " | ".join(lines))
    assert len(rows) == 1, (
        f"the collapsed repeat left {len(rows)} witness rows; a line that was never "
        "written must not be witnessed, or the leg is checking a line that cannot "
        "exist and reports a loss every day the fold runs")

    result = shc.check_daily_note_appends(ledger=witness["ledger"])
    assert result["rows_examined"] == 1, result
    assert result["rows_lost"] == 0, result["lost"]
    assert result["state"] == shc.DAILY_NOTE_APPENDS_GREEN, result["detail"]


def test_the_fold_above_the_writer_leaves_its_repeat_ruling_intact(
        witness, monkeypatch, tmp_path):
    """Clause 5: the collapse lives above `append_daily_alert_line`, not inside it.

    #1727's ruling — two calls carrying one body are two note lines and two ledger
    rows, because a presence test used as a dedupe key dropped 12 legitimate re-fires
    out of 13 — is pinned by
    `test_identical_repeats_each_get_a_row_even_when_their_sha_is_one_value` and stays
    green. What this node adds is the interference check that item's clause asks for:
    the fold is ARMED and has already folded that family today when the writer is
    called twice with one body. If the bound had been put in the writer, the second
    call here would return without a line and without a row; the fold is one function
    call higher up, so both land, the two rows carry one sha, and the leg still calls
    all three lines present.
    """
    import asyncio

    dn = _arm_the_fold(monkeypatch, tmp_path)
    asyncio.run(dn.discord_alert(_FOLD_STALL))
    asyncio.run(dn.discord_alert(_FOLD_STALL.replace("185 min", "250 min")))

    note = witness["notes"] / f"{_today()}.md"
    assert len(_alert_lines(note)) == 1, (
        "the fold did not fold before the writer was exercised, so this node would "
        "pass with the collapse anywhere")

    body = "**Scheduler alert not delivered** (twice): the same body both times"
    assert A.append_daily_alert_line(body) is True
    assert A.append_daily_alert_line(body) is True, (
        "a pre-write presence check has appeared in the writer")

    rows = _rows(witness["ledger"])
    assert len(_alert_lines(note)) == 3, (
        f"{len(_alert_lines(note))} note lines for 1 folded fire + 2 writer calls")
    assert len(rows) == 3, f"{len(rows)} rows for 3 confirmed appends"
    assert len({row["line_sha256"] for row in rows}) == 2, (
        "the two identical writer calls did not leave one sha twice, so the ledger is "
        f"no longer recording what was written: {[r['line_sha256'] for r in rows]}")
    result = shc.check_daily_note_appends(ledger=witness["ledger"])
    assert result["rows_examined"] == 3 and result["rows_lost"] == 0, result


# ── #2890 clause 2: the throughput census line reaches this note ─────────────
def test_the_worker_pool_throughput_census_line_lands_on_the_note_with_its_tallies(
        witness, tmp_path, monkeypatch, caplog):
    """Clause 2: the census's line arrives through the writer, witnessed, and readable.

    The whole route runs, with one exception stated below: the pool watchdog's `_alert`
    → `app.discord_notify.discord_alert` → its no-channel branch →
    `app.autonomy.append_daily_alert_line` → this ledger. The one thing pinned rather
    than read is `CONFIG`'s Discord block, because this box has no home channel
    configured and a test must not decide that by loading the real config — with a
    channel present the alert would have tried to POST to Discord instead of landing
    here, which is the branch `_survive_the_dropped_alert` exists for.

    What the line has to carry is the clause, not decoration: at least TWO failure-class
    tallies (a bare "137 failed" names no cause and cannot be triaged from the note), and
    the time bounds of the window they fall in, because #2890's incident was one
    availability event spread over three windows and a count alone cannot say that.
    """
    import asyncio
    import sqlite3

    import workers.fleet_watchdog as fw
    import app.discord_notify as dn
    from workers.queue import WorkQueue

    monkeypatch.setattr(dn, "CONFIG", {"discord": {}}, raising=False)
    # The census records the day it reported in `fleet_watchdog._state` before it
    # persists the row, and THIS file — unlike test_fleet_watchdog.py, which has an
    # autouse `_both_states_restored` — has no fixture guarding that dict. So rebind it
    # to a copy: the node still exercises the real write-through, and the module-global
    # it lands on is this node's copy rather than the one every later node in the
    # session reads. Leaking it would set today's suppression for whoever runs next,
    # and in natural collection order that is a watchdog test that would have posted.
    # The census records the day it reported in `fleet_watchdog._state` BEFORE it
    # persists the row, and `_throughput_reported_day` takes the later of that cache and
    # the watermark row — so a day left there by any earlier node in the session
    # suppresses this one's census outright, which is how this node failed while passing
    # on its own. Pin the ONE key this alarm owns through monkeypatch: copying the dict
    # would have carried the poisoned day along with it, and rebinding the whole
    # `_state` would churn the dict `scheduled_task` shares. Teardown restores the key
    # to exactly its prior value, so this node leaves nothing set for whoever is
    # collected next.
    monkeypatch.setitem(fw._state, fw._THROUGHPUT_WM_KEY, None)

    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    twodays = (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()
    q = WorkQueue(tmp_path / "runs.db")
    rows = ([("no structured answer: finalizer failed", "04:00")] * 99
            + [("ConnectError: All connection attempts failed", "18:05")] * 24
            + [("ConnectTimeout: ", "22:23")] * 2
            + [("RuntimeError: model server unhealthy — deferring task", "23:14")]
            + [("unclassified thing happened", "23:52")] * 11)
    conn = sqlite3.connect(str(q.db_path))
    for n, (summary, hhmm) in enumerate(rows):
        day, mins = (yesterday, n) if n < len(rows) else (twodays, 0)
        stamp = f"{day}T{hhmm}:{(mins % 60):02d}+00:00"
        conn.execute(
            "INSERT INTO runs (run_id, source, status, started_at, completed_at,"
            " summary) VALUES (?,?,?,?,?,?)",
            (f"r{n}", "owed-check", "failed", stamp, stamp, summary))
    for n in range(7):                       # the quiet predecessor day
        stamp = f"{twodays}T06:{n:02d}:00+00:00"
        conn.execute(
            "INSERT INTO runs (run_id, source, status, started_at, completed_at,"
            " summary) VALUES (?,?,?,?,?,?)",
            (f"p{n}", "autotriage", "failed", stamp, stamp, "one-off failure"))
    conn.commit()
    conn.close()

    async def _one_tick():
        # The loop is the one the coroutine is already running on, exactly as
        # `tick` obtains it in the pool: `_census_failure_throughput` hands its
        # store read to `run_in_executor`, and a loop built outside `asyncio.run`
        # would be a different loop from the running one.
        return await fw._census_failure_throughput(asyncio.get_running_loop(), q)

    asyncio.run(_one_tick())

    rows = _rows(witness["ledger"])
    assert len(rows) == 1, (
        "the throughput census posted an alert that this witness did not record — the "
        f"line either never reached the note or reached it unwitnessed: {rows}")
    note = Path(rows[0]["note_path"])
    assert note.exists(), f"the row names a note that is not on disk: {rows[0]}"
    lines = note.read_text(encoding="utf-8").splitlines()
    mine = [ln for ln in lines
            if hashlib.sha256(ln.encode("utf-8")).hexdigest()
            == rows[0]["line_sha256"]]
    assert mine, "the witnessed row hashes no line of the note it names"
    line = mine[0]

    assert f"{yesterday}" in line and f"{twodays}" in line, (
        "the line does not name both days it counted: " + line)
    assert "137 failed runs" in line and "against 7" in line, (
        "the line does not name the two counts the rule weighed: " + line)
    assert "classes:" in line, "the line carries no class tally at all: " + line
    classes = line.split("classes:", 1)[1].split(";")[0]
    nonzero = [part.strip() for part in classes.split(",")
               if part.strip() and not part.strip().endswith(" 0")]
    assert len(nonzero) >= 2, (
        f"the line names {len(nonzero)} failure class(es); the clause requires at "
        f"least two so the note says what kind of bad day it was: {line}")
    assert "no structured answer 99" in line and "connect error 24" in line, (
        "the two biggest classes are not the ones the seeded rows had: " + line)
    assert f"failures span {yesterday}T" in line and "Z to " in line, (
        "the line names no window bounds for the failures it counts: " + line)
    # The clocks genuinely disagree on this surface — `runs.started_at` carries
    # `+00:00` while `NOTE_DAY_TZ` is America/Los_Angeles — so the line has to say
    # which one it counts. A reader who takes "2026-10-16" off a note named for a
    # different day needs the sentence, not an inference.
    assert "UTC" in line and "America/Los_Angeles" in line, (
        "the line names a UTC day on a note keyed to another zone without saying so: "
        + line)
    # The line reached the note with the day recorded, and the pin above is what
    # restores that key on teardown — so the node has exercised the real write-through
    # without leaving a suppression behind for the rest of the session.
    assert fw._state[fw._THROUGHPUT_WM_KEY] == yesterday, (
        "the census posted the day without recording it in its own in-process key, so "
        "the dedupe this node exists to prove is not the one being run: "
        + repr(fw._state.get(fw._THROUGHPUT_WM_KEY)))


# ── #2899 clause 5: the ABSOLUTE-floor leg's line reaches this note too ──────
def test_a_floor_triggered_census_line_lands_on_the_note_naming_its_own_rule(
        witness, tmp_path, monkeypatch):
    """Clause 5: a census fired by the floor alone travels the real route, witnessed.

    The same route as the ratio leg's node above — `fleet_watchdog._alert` →
    `app.discord_notify.discord_alert` → its no-channel branch →
    `app.autonomy.append_daily_alert_line` → this ledger — with the one same pin:
    `CONFIG`'s Discord block, because this box has no home channel and a test must
    not decide that by loading the real config. What differs is the seeding: 40
    `failed` runs on the newest complete UTC day against 20 on its predecessor is
    2.0x, a fifth of the 10x rule, so the ONLY thing that can post here is the
    absolute leg. That is the shape of 2026-10-07 (75 against 12 = 6.25x), the
    silent day #2899 exists to recover, and the note line is the whole deliverable.

    Which is why the naming assertion sits in this file and not only beside the
    formatter: the seam that matters is between this process and the note a human
    reads a day later, and a floor day and a ratio day have to be tellable apart
    from the line alone.
    """
    import asyncio
    import sqlite3

    import workers.fleet_watchdog as fw
    import app.discord_notify as dn
    from workers.queue import WorkQueue

    monkeypatch.setattr(dn, "CONFIG", {"discord": {}}, raising=False)
    # Same reason as the node above: `_throughput_reported_day` takes the later of
    # `fw._state` and the watermark row, and this file has no fixture guarding that
    # module-global, so a day left there by any earlier node suppresses this
    # node's census outright. Pinning the one key this alarm owns restores it on
    # teardown and leaves nothing set for whoever is collected next.
    monkeypatch.setitem(fw._state, fw._THROUGHPUT_WM_KEY, None)

    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    twodays = (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()
    q = WorkQueue(tmp_path / "floor.db")
    # 26 + 10 + 4 = 40 failures on the counted day (the pinned floor exactly), over
    # two real classes so the note says what KIND of bad day it was, and 20 on the
    # predecessor so the pair is 2.0x and the ratio leg provably cannot fire.
    rows = ([("no structured answer: finalizer failed", "03:07")] * 26
            + [("ConnectError: All connection attempts failed", "19:41")] * 10
            + [("unclassified thing happened", "21:02")] * 4)
    conn = sqlite3.connect(str(q.db_path))
    for n, (summary, hhmm) in enumerate(rows):
        stamp = f"{yesterday}T{hhmm}:{(n % 60):02d}+00:00"
        conn.execute(
            "INSERT INTO runs (run_id, source, status, started_at, completed_at,"
            " summary) VALUES (?,?,?,?,?,?)",
            (f"f{n}", "owed-check", "failed", stamp, stamp, summary))
    for n in range(20):                       # the predecessor: 20, so 2.0x
        stamp = f"{twodays}T06:{n:02d}:00+00:00"
        conn.execute(
            "INSERT INTO runs (run_id, source, status, started_at, completed_at,"
            " summary) VALUES (?,?,?,?,?,?)",
            (f"p{n}", "autotriage", "failed", stamp, stamp, "one-off failure"))
    conn.commit()
    conn.close()

    async def _one_census():
        return await fw._census_failure_throughput(asyncio.get_running_loop(), q)

    asyncio.run(_one_census())

    led = _rows(witness["ledger"])
    assert len(led) == 1, (
        "a floor-triggered census posted an alert this witness did not record — the "
        f"line either never reached the note or reached it unwitnessed: {led}")
    note = Path(led[0]["note_path"])
    assert note.exists(), f"the row names a note that is not on disk: {led[0]}"
    line = [ln for ln in note.read_text(encoding="utf-8").splitlines()
            if hashlib.sha256(ln.encode("utf-8")).hexdigest()
            == led[0]["line_sha256"]][0]

    assert yesterday in line and twodays in line, (
        "the line does not name both days it counted: " + line)
    assert "40 failed runs" in line and "against 20" in line, (
        "the line does not name the two counts the floor leg weighed: " + line)
    # The LITERAL 40, not `fw._THROUGHPUT_FLOOR`: the 40 rows seeded above are a
    # literal as well, and an assertion that reads the threshold off the module would
    # follow the constant wherever a re-pricing moved it instead of pinning the number
    # this note line is supposed to carry. The module's own value is pinned at 40 by
    # `test_the_floor_leg_posts_on_a_40_versus_20_day_the_ratio_leg_is_blind_to`.
    assert "floor rule: >= 40" in line, (
        "the note cannot tell a floor day from a ratio day, so a reader re-pricing "
        "the floor from the notes has nothing to work from: " + line)
    assert "10x rule" not in line, (
        "the line blames the ratio rule for a 2.0x day: " + line)
    classes = line.split("classes:", 1)[1].split(";")[0]
    nonzero = [part.strip() for part in classes.split(",")
               if part.strip() and not part.strip().endswith(" 0")]
    assert len(nonzero) >= 2, (
        f"the line names {len(nonzero)} failure class(es); the clause requires at "
        f"least two so the note says what kind of bad day it was: {line}")
    assert "no structured answer 26" in line and "connect error 10" in line, (
        "the two biggest classes are not the ones the seeded rows had: " + line)
    assert f"failures span {yesterday}T" in line and "Z to " in line, (
        "the line names no window bounds for the failures it counts: " + line)
    assert "UTC" in line and "America/Los_Angeles" in line, (
        "the line names a UTC day on a note keyed to another zone without saying so: "
        + line)
    assert fw._state[fw._THROUGHPUT_WM_KEY] == yesterday, (
        "the floor leg posted a day it did not record in the ONE key both legs share, "
        "so a restart would post it again: "
        + repr(fw._state.get(fw._THROUGHPUT_WM_KEY)))


# ── #2956: the since-boot reading reaches this note too ──────────────────────
def test_a_floor_line_with_the_since_boot_reading_lands_on_the_note(
        witness, tmp_path, monkeypatch):
    """Clause 5: the number that makes a recovery day legible survives the whole route.

    Same route as the two nodes above — `fleet_watchdog._alert` →
    `app.discord_notify.discord_alert` → its no-channel branch →
    `app.autonomy.append_daily_alert_line` → this ledger — and the same single pin on
    `CONFIG`'s Discord block. What is under test here is not the formatter, which the
    fleet-watchdog file pins down to the literal: it is whether the NEW clause survives
    the trip to the artifact a human actually reads a day later. The 2026-10-17 line
    that started this lives in `~/obsidian/memory/2026-10-17.md`, not in a log, and a
    since-boot figure that got truncated by the note writer, or folded by the
    repeat-suppression above it, would fix nothing where the defect was observed.

    The seeding is the same 45-failure day the fleet-watchdog nodes use (33 failures
    before a boot pinned to 06:00Z, 10 in the ramp beside it, 2 at 20:00Z) over 20 on
    the predecessor, so 2.0-2.25x and the floor leg is the only trigger. BOTH of the
    census's clocks are held still here, exactly as `tests/test_fleet_watchdog.py`
    holds them: the boot instant is overridden, and the census is handed `now` =
    00:05Z today (the same value as that file's `_THROUGHPUT_NOW`), which is the clock
    its day gate and `minutes_since_boot` are both read from. So the window is 1085
    min and the rate is 12 * 15 / 1085 = 0.1659 → `0.17 / 15 min`: numbers this node
    writes down, not numbers it infers from the hour it happens to run in. It used to
    take the census at wall clock and assert the window was "at least 19 h", and that
    was false arithmetic — the census day is YESTERDAY, so at 00:00Z the real distance
    from 06:00Z yesterday is 18 h, and the node was red for the whole hour
    00:00–00:59Z (#3097: red at 00:39Z, where the line said 1119 min). What the figure
    is for has not moved: 0.17 failures per 15 min beside a headline of 45 says the
    pool was not failing when this was written.
    """
    import asyncio
    import re
    import sqlite3

    import workers.fleet_watchdog as fw
    import app.discord_notify as dn
    from workers.queue import WorkQueue

    monkeypatch.setattr(dn, "CONFIG", {"discord": {}}, raising=False)
    # The same watermark pin the two nodes above need: this file has no fixture
    # guarding that module-global, so a day left there by an earlier node would
    # suppress this node's census outright.
    monkeypatch.setitem(fw._state, fw._THROUGHPUT_WM_KEY, None)

    # ONE reading of the real date feeds the pair and the census clock below, so no
    # midnight inside this node can split the day the seeding writes from the day the
    # census's own gate expects.
    today = datetime.now(timezone.utc).date()
    yesterday = (today - timedelta(days=1)).isoformat()
    twodays = (today - timedelta(days=2)).isoformat()
    # The host came up at 06:00Z on the counted day, so 12 of its 45 failures are
    # at-or-after the boot and 33 are not. Pinned rather than read, because
    # `/proc/uptime` moves every second and an assertion over the real instant could
    # not state its own expected value.
    boot = datetime.fromisoformat(f"{yesterday}T06:00:00+00:00")
    monkeypatch.setattr(fw, "_host_boot_instant", lambda: boot)
    # The census's other clock: 00:05Z today, `tests/test_fleet_watchdog.py`'s
    # `_THROUGHPUT_NOW`, so `yesterday` is the newest COMPLETE day and the distance
    # from the pinned boot is 18 h 05 min = 1085 min whatever hour this runs in. It is
    # written as an instant rather than as `boot + 1085 min` so the 1085 asserted below
    # is that subtraction's result and not its input.
    census_now = datetime.fromisoformat(f"{today}T00:05:00+00:00")

    q = WorkQueue(tmp_path / "since-boot.db")
    rows = ([("run failed: no structured answer", f"00:{n:02d}") for n in range(33)]
            + [("ConnectError: All connection attempts failed", f"06:{n:02d}")
               for n in range(10)]
            + [("unclassified thing happened", "20:00")] * 2)
    conn = sqlite3.connect(str(q.db_path))
    for n, (summary, hhmm) in enumerate(rows):
        stamp = f"{yesterday}T{hhmm}:00+00:00"
        conn.execute(
            "INSERT INTO runs (run_id, source, status, started_at, completed_at,"
            " summary) VALUES (?,?,?,?,?,?)",
            (f"s{n}", "owed-check", "failed", stamp, stamp, summary))
    for n in range(20):                       # the predecessor: 20, so 2.25x
        stamp = f"{twodays}T06:{n:02d}:00+00:00"
        conn.execute(
            "INSERT INTO runs (run_id, source, status, started_at, completed_at,"
            " summary) VALUES (?,?,?,?,?,?)",
            (f"p{n}", "autotriage", "failed", stamp, stamp, "one-off failure"))
    conn.commit()
    conn.close()

    async def _one_census():
        # The pinned clock crosses the `run_in_executor` hand-off here and is read on
        # the executor thread; the window printed on the note below is the proof it
        # arrived, because a wrapper that dropped the argument would measure the
        # reading against the wall clock instead and print a different number.
        return await fw._census_failure_throughput(asyncio.get_running_loop(), q,
                                                   now=census_now)

    asyncio.run(_one_census())

    led = _rows(witness["ledger"])
    assert len(led) == 1, (
        "a census with a since-boot reading posted a line this witness did not "
        f"record — it either never reached the note or reached it unwitnessed: {led}")
    note = Path(led[0]["note_path"])
    assert note.exists(), f"the row names a note that is not on disk: {led[0]}"
    line = [ln for ln in note.read_text(encoding="utf-8").splitlines()
            if hashlib.sha256(ln.encode("utf-8")).hexdigest()
            == led[0]["line_sha256"]][0]

    # The count the rules weighed is still on the line (#2899's owed re-pricing of the
    # floor counts these lines), and beside it the count that says when they happened.
    assert "45 failed runs" in line and "against 20" in line, (
        "the line no longer names the day counts the alarm's rules fired on: " + line)
    assert f"12 of them since host boot {boot.isoformat()}" in line, (
        "the note carries no since-boot count with its boot instant, so a reader "
        "still cannot tell a boot-window burst from a day of pressure: " + line)
    # The width in the label is `_THROUGHPUT_RATE_WINDOW_MINUTES`'s business, so the
    # pattern reads it from the constant rather than restating 15: this is the same
    # rule `test_the_since_boot_rate_label_names_the_window_constant_not_a_literal`
    # enforces on the census's own docstring, applied to the line that reaches a note.
    width = fw._THROUGHPUT_RATE_WINDOW_MINUTES
    rate = re.search(rf"= (\d+\.\d{{2}}) / {width} min \((\d+) min since boot\)", line)
    assert rate, (
        "the since-boot count reaches the note with no rate and no window width: "
        + line)
    # 1085 stays a literal on purpose: it is this node's own expected value, and
    # deriving it from `census_now - boot` here would grade production's subtraction
    # against itself. The two instants above state it; nothing below recomputes it.
    elapsed = int(rate.group(2))
    assert elapsed == 1085, (
        f"the boot is pinned to 06:00Z yesterday and the census clock to 00:05Z today, "
        f"so the window is 18 h 05 min = 1085 min; the line says {elapsed} min — which "
        f"is the pinned clock failing to reach `_throughput_census` through "
        f"`_census_failure_throughput` and the census reading the wall clock instead: "
        + line)
    expected = f"{12 * width / 1085:.2f}"
    assert rate.group(1) == expected, (
        f"12 of them over a 1085-min window is 12 * {width} / 1085 = "
        f"{12 * width / 1085:.4f}, printed to two places as {expected}; the line says "
        f"{rate.group(1)}: " + line)
    assert float(rate.group(1)) < 1.0, (
        f"well under one per {width} min — a rate that reads like live pressure over "
        "an 18-hour window is the number this clause exists to keep small: " + line)
    assert "floor rule: >= 40" in line, (
        "the fired-rule parenthetical did not survive the trip: " + line)
    assert "classes:" in line and f"failures span {yesterday}T" in line, (
        "the tallies or the bounds the 2026-10-16 line was triaged with are gone: "
        + line)
    assert fw._state[fw._THROUGHPUT_WM_KEY] == yesterday, (
        "the census reached the note without recording the day, so the next process "
        "would post it again: " + repr(fw._state.get(fw._THROUGHPUT_WM_KEY)))


# ── #3097 clause 2: green here is earned by passing, not by being set aside ───
def test_no_node_in_this_file_reaches_green_by_being_skipped_or_excluded():
    """Clause 2 as a property of the file, because a diff cannot be graded for it.

    #3097 was filed against ONE red node, and the cheapest way to make a red node
    green is never to fix it: mark it `skip`/`skipif`/`xfail`, tag it `live_vault`
    so the gate's own `-m "not live_vault and not fault_injection"` deselects it, or
    delete it. Each of those leaves the report line reading as a pass. Clause 2 says
    the fix must make the test PASS, so it needs a pin that survives whoever edits
    this file next, and the pin is the file rather than any one assertion in it.

    Three checks, each failing a different way out:

    1. No skip/xfail machinery anywhere in the syntax tree — the AST, so a mark
       spelled on the decorator line and a bare `pytest.skip()` buried in a body are
       the same finding, and a comment or docstring that merely mentions the word is
       not.
    2. The gate's marker expression collects EXACTLY the set of nodes the file
       collects without it. Deselecting anything — by `live_vault`, by
       `fault_injection`, by a future marker — makes the two sets differ.
    3. Every `test_*` function defined in the tree is in that collected set, so a
       node cannot hide from the gate by renaming itself out of the pattern or by
       losing its own `test_` prefix.

    What this cannot prove is stated plainly: that no node was DELETED outright is a
    question about the diff against base, not about the file's own bytes, and the
    gate's `vet` and `tests` rungs see that diff. What it does prove is the part a
    later edit can quietly undo — that the 27 nodes this file collects today are the
    same 27 the gate runs, none of them set aside.
    """
    import ast
    import subprocess

    path = Path(__file__).resolve()
    tree = ast.parse(path.read_text(encoding="utf-8"))

    # Names that would take a node out of the run while leaving it in the report.
    # `live_vault` and `fault_injection` are the gate's two deselectors, listed here
    # as well as in the expression below so a mark is caught even if the marker
    # expression is one day widened and this file's nodes are named in it.
    banned = {"skip", "skipif", "xfail", "importorskip", "live_vault",
              "fault_injection"}
    def _mark_of(node):
        # `attr` exists only on Attribute and `id` only on Name, so both are read
        # through getattr with a default rather than as attribute access, which pyright
        # cannot narrow across the isinstance union.
        return getattr(node, "attr", None) or getattr(node, "id", None)

    offenders = [f"line {n.lineno}: {_mark_of(n)}" for n in ast.walk(tree)
                 if isinstance(n, (ast.Attribute, ast.Name))
                 and _mark_of(n) in banned]
    assert not offenders, (
        "this file now carries skip/xfail/deselection machinery, which is the one way "
        f"clause 2 of #3097 can be undone without a test failing: {offenders}")

    def _collect(*extra):
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q",
             "-p", "no:cacheprovider", *extra, str(path)],
            cwd=str(REPO), capture_output=True, text=True, timeout=300)
        assert run.returncode == 0, (
            f"collect-only on this file exited {run.returncode}; stdout+stderr:\n"
            f"{run.stdout[-1500:]}\n{run.stderr[-1500:]}")
        return {ln.strip() for ln in run.stdout.splitlines() if "::" in ln}

    plain = _collect()
    gated = _collect("-m", "not live_vault and not fault_injection")
    assert gated == plain, (
        "the gate's marker expression does not run everything this file defines — "
        f"deselected: {sorted(plain - gated)}")
    named = "test_a_floor_line_with_the_since_boot_reading_lands_on_the_note"
    assert any(n.endswith("::" + named) for n in gated), (
        f"the node #3097 was filed against is not in the set the gate runs: "
        f"{sorted(gated)[:3]}")

    defined = {n.name for n in tree.body
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name.startswith("test_")}
    missing = {n for n in defined if not any(g.endswith("::" + n) for g in gated)}
    assert not missing, (
        f"{len(defined)} test functions are defined here but "
        f"{len(gated)} nodes were collected; these are defined and not collected: "
        f"{sorted(missing)}")


# ══════════════════════════ #3096: the two prose pointers ══════════════════════════
#
# Both rulings this surface keeps re-booking as "owed" were made and recorded on
# 2026-10-20: #1799 owed entry 4 (23:46:11Z) ruled that `line-lost` stays the leg's
# ONLY failure state — naming the note path and the row's sha, attributing no cause,
# no `reflowed`/`sync-side` state added — and #1736 owed entry 3 (12:20:38Z) closed
# the 2026-09-27 mechanism question as unresolvable on exhausted evidence. The prose
# said otherwise in three places, which is how an already-answered question gets
# re-booked as an absence by the next pass that reads it. Four nodes: the pointers
# are gone and cannot silently return (cl. 1), the writer's own docstring carries the
# closure (cl. 2), both vault sites carry the ruling and its unexercised trigger
# (cl. 3), the four-state vocabulary is pinned so a fifth state is a deliberate act
# (cl. 4), and the loss report's printed shape is pinned character for character
# (cl. 5).
#
# These read the LIVE files, the same seam `test_the_skill_prose_names_the_component
# _and_every_verdict_state` already reads: the prose is the leg's instruction sheet,
# so a copy inside this repo would prove nothing about what a person running the
# script actually reads.

IMPL = SCRIPT.parent / "implementation.md"          # the leg's other prose surface
AUTONOMY_PY = Path(A.__file__)                      # the writer this leg witnesses

#: The exact strings that advertised a ruling as still owed. All three are listed on
#: purpose: the first item written for this used `owed on #1799|that is owed there`,
#: which cannot match the sentence at `app/autonomy.py` — it reads "is owed on #1736",
#: so that pattern reports a clean file with the pointer standing (the triage caught
#: it; a grep whose pattern misses its own target is a green light for the bug).
OWED_POINTERS = ("owed on #1799", "owed on #1736", "that is owed there")


def test_no_owed_pointer_survives_in_the_three_witness_prose_files():
    """Clause 1: the three pointers are gone, and the 0-hit is proved not dead.

    Every file is checked twice in one pass: first for a string the file MUST contain
    for an unrelated reason (`nothing-examined` is one of the four state names in both
    vault files, `readable back` is the writer's own return contract), then for each
    owed pointer. Without the first assertion a 0-hit could mean the path resolved to
    nothing — a grep against a missing file also returns no hits, which is the
    0-hit-without-a-positive-control class this repo has been bitten by twice.
    """
    controls = {SCRIPT: "nothing-examined", IMPL: "nothing-examined",
                AUTONOMY_PY: "readable back"}
    for path, control in controls.items():
        assert path.is_file(), f"{path} is a live prose surface and it is not there"
        text = path.read_text(encoding="utf-8")
        assert control in text, (
            f"{path} no longer contains {control!r}, so this node cannot tell an "
            "answered question from a file it failed to read — the positive control "
            "and the absence below are one instrument, not two")
        for pointer in OWED_POINTERS:
            assert pointer not in text, (
                f"{path} still says {pointer!r}: #1799 ruled on 2026-10-20 that "
                "`line-lost` stays the leg's only failure state and #1736 closed the "
                "2026-09-27 mechanism as unresolvable, so the sentence re-books a "
                "made decision as an open one")


def test_the_writer_docstring_states_the_09_27_mechanism_as_closed_not_owed():
    """Clause 2: the docstring a future reader trusts says CLOSED, not owed.

    Asserted on `A.append_daily_alert_line.__doc__` rather than a slice of the file:
    the thing the item rules on is what the shipped function tells its caller, and a
    docstring that moves within the file stays covered by it.
    """
    doc = A.append_daily_alert_line.__doc__ or ""
    assert doc, "append_daily_alert_line has no docstring to carry the closure"
    lowered = doc.lower()
    assert "closed" in lowered, (
        "the docstring must state the 2026-09-27 mechanism question as closed — "
        "#1736 owed entry 3 settled it on 2026-10-20")
    assert "unresolvable" in lowered or ("unsolvable" in lowered
                                         and "exhausted" in lowered), (
        "the closure has to say WHY it is closed: no evidence route that could "
        "distinguish the two mechanisms survives, so it is unresolvable on exhausted "
        "evidence and not merely unanswered")
    assert "exhausted" in lowered, (
        "the wording must name exhausted evidence, the entry's own term, or a reader "
        "cannot tell a settled closure from an abandoned question")
    assert "#1736" in doc, (
        "the decision must name the item that made it, so the next reader goes to "
        "the ruling instead of opening the question again")
    for pointer in OWED_POINTERS:
        assert pointer not in doc, f"the docstring still says {pointer!r}"
    # The numbers #1736's own entry carries (round-record counts, blob counts, the
    # log tail's depth) are not re-readable from the ledger — both activity lines are
    # stored truncated mid-sentence — so they are deliberately absent here. Restating
    # them would make this node cite a measurement nobody can re-run.
    for unmeasurable in ("1928", "1,928", " of 5 blobs", "only ~10"):
        assert unmeasurable not in doc, (
            f"the docstring restates {unmeasurable!r}, a figure that cannot be "
            "re-read from the ledger and so must not be cited as measured")


def test_both_vault_prose_sites_carry_the_ruling_and_its_unexercised_trigger():
    """Clause 3: the ruling as MADE in both files, plus the trigger that would reopen it.

    The same sentence lives in the script comment and in `implementation.md`, and the
    first item written for this named only the script — a round that fixed one site
    and left the other would still have a pointer advertising an owed ruling, so both
    paths are graded in one node over one list.

    The trigger is checked as PROPOSED-and-unexercised, not as a ruling: #1799's
    stored ledger line is truncated mid-sentence, so the revisit condition comes from
    this item, and prose that quoted it as #1799's words would cite text nobody can
    re-read.
    """
    for path in (SCRIPT, IMPL):
        text = path.read_text(encoding="utf-8")
        lowered = text.lower()
        assert "only" in lowered and "failure state" in lowered, (
            f"{path} does not state that `line-lost` is the leg's only failure state")
        assert "no cause" in lowered or "attributing no cause" in lowered, (
            f"{path} does not say the report attributes no cause")
        assert "sha" in lowered and "note path" in lowered, (
            f"{path} does not say the report names the note path and the row's sha")
        assert "reflowed" in lowered and "sync-side" in lowered, (
            f"{path} does not name the `reflowed`/`sync-side` state that was ruled "
            "OUT, so a reader could add one believing nothing decided it")
        assert "no `reflowed`/`sync-side` state is added" in text.replace(
            "**no `reflowed`/`sync-side` state is added**",
            "no `reflowed`/`sync-side` state is added"), (
            f"{path} must say in those words that no such state is added, not merely "
            "mention the two names: " + repr(text[-1200:]))
        assert "substring" in lowered and "entry_prefix" in text, (
            f"{path} is missing the revisit condition: a `line-lost` row whose "
            "`entry_prefix` survives as a substring of a note line while its sha "
            "matches nothing")
        assert "unexercised" in lowered, (
            f"{path} must mark that trigger as never yet seen — the leg does no "
            "substring comparison today, so nothing on this box has produced it")
        assert "ruled" in lowered, (
            f"{path} must attribute the decision to #1799 as a ruling already made")


def test_the_leg_can_emit_exactly_the_four_verdict_states_and_no_fifth():
    """Clause 4: a fifth state has to be emitted, and emitting it trips this node.

    The four verdict constants existed as names but nothing bounded the SET:
    `test_the_skill_prose_names_the_component_and_every_verdict_state` asserts each
    of the four APPEARS in SKILL.md, which a fifth state satisfies by appearing too,
    so a `reflowed` state was addable with a fully green suite — exactly what #1799's
    ruling forbids. The bound is read off the leg's own AST rather than off a name
    convention: every `state=` the leg can hand back (the `result.update(state=…)`
    calls and the `'state': …` dict entries), resolved to the module-level constants
    they name. A new state only becomes a state by being emitted somewhere, so the
    set of emitted names is the vocabulary and there is nothing to hand-filter.

    The `kind` axis is asserted as a SEPARATE set, because the two axes share the
    literal `"witnessed"` (it is both the green verdict and the proof kind) and a set
    taken over both would quietly contain 5 strings and read as if the leg had a
    fifth state. Same shape of scan, `kind=` instead of `state=`, and the two name
    sets must be disjoint.
    """
    import ast

    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))

    def _emitted(keyword: str) -> set[str]:
        """Constant names the leg assigns to `keyword=` or `'<keyword>': …`."""
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == keyword and isinstance(kw.value, ast.Name):
                        found.add(kw.value.id)
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if (isinstance(key, ast.Constant) and key.value == keyword
                            and isinstance(value, ast.Name)):
                        found.add(value.id)
        return {n for n in found if n.startswith("DAILY_NOTE_APPENDS_")}

    states = _emitted("state")
    kinds = _emitted("kind")

    assert states == {
        "DAILY_NOTE_APPENDS_GREEN", "DAILY_NOTE_APPENDS_LOST",
        "DAILY_NOTE_APPENDS_NOTHING", "DAILY_NOTE_APPENDS_UNREADABLE"}, (
        "the leg's verdict vocabulary changed shape: "
        f"{sorted(states)} — #1799 ruled on 2026-10-20 that exactly these four "
        "states exist and `line-lost` is the only failure state, so adding a fifth "
        "is a deliberate act that has to amend this node and that ruling, not just "
        "add a constant")
    assert sorted(getattr(shc, n) for n in states) == [
        "ledger-unreadable", "line-lost", "nothing-examined", "witnessed"], (
        "the four names no longer carry the four strings the prose quotes literally")
    assert kinds == {
        "DAILY_NOTE_APPENDS_KIND_LOST", "DAILY_NOTE_APPENDS_KIND_PROOF",
        "DAILY_NOTE_APPENDS_KIND_NOT_PROOF"}, (
        f"the `kind` axis changed shape too: {sorted(kinds)} — it is a separate axis "
        "from the verdict states and neither set may absorb the other")
    assert not (states & kinds), (
        f"the two axes share constant NAMES {sorted(states & kinds)}, so the "
        "disjointness this node exists to hold is gone")
    assert "not-a-proof" not in {getattr(shc, n) for n in states}, (
        "a kind value is now reachable as a verdict state: the axes have collapsed")


def test_a_lost_row_still_prints_its_sha_and_its_note_and_no_cause(witness):
    """Clause 5: the prose moved; the line a person reads did not.

    Pinned against the composed string rather than substrings of it, because "printed
    shape unchanged" is only checkable if the shape is written out: field order, the
    `sha256=` prefix, the parenthetical's three parts. A lost row whose report gained
    a cause would still print the sha and the path and pass a substring check, and a
    cause is exactly what #1799's ruling forbids.
    """
    # The note has to EXIST after the loss, holding body text and not the line: the
    # helper's first-append-of-the-day path deletes the file instead, and that row's
    # `why` is a FileNotFoundError — a read failure, not the sha-mismatch reading
    # whose printed shape this clause is about.
    note = witness["notes"] / f"{_today()}.md"
    note.write_text(f"# {_today()}\n\n- body written before the alert\n",
                    encoding="utf-8")
    note, lost_row, _ = _confirm_an_append_then_clobber(witness)
    assert note.exists(), "the note must survive with its body for this shape"
    result = shc.check_daily_note_appends(ledger=witness["ledger"])
    assert result["state"] == shc.DAILY_NOTE_APPENDS_LOST, result
    reason = shc.daily_note_appends_reason(result)

    assert f'line sha256={lost_row["line_sha256"]} in {note}' in reason, (
        "the loss report's shape changed: it must open a lost row with "
        "`line sha256=<sha> in <note path> (written <ts>, <why>, prefix <prefix>)` "
        "and nothing else — got " + reason)
    assert (f"(written {lost_row['ts']}, no line of the note hashes to this sha, "
            f"prefix {lost_row['entry_prefix']!r})") in reason, (
        "the parenthetical lost one of its three parts or rewrote the neutral `why`, "
        "so the reader can no longer tell when the row was written or which alert it "
        "witnessed: " + reason)
    assert reason.startswith("1 confirmed daily-note alert line is no longer in "
                            "its note \u2014 "), (
        "the headline changed shape: " + reason)

    for cause in ("deleted", "reflow", "sync-side", "sync ", "obsidian", "tamper",
                  "editor", "rewrote", "clobber", "because"):
        assert cause not in reason.lower(), (
            f"the loss report now names a cause ({cause!r}); #1799's ruling is that "
            "a missing line is evidence of LOSS only — the note has several mutators "
            "and the leg cannot tell them apart: " + reason)


# ── #4658: the leg re-lands a line that was confirmed and then rewritten away ─

#: The 2026-11-26 loss that started this: confirmed at 00:54 PST by a read-back that
#: said True, one row booked, and gone from `memory/2026-11-26.md` within the day — the
#: line appears in NO committed blob of that note, so the eraser ran BEFORE a commit and
#: the commit hid the erasure. 28 autonomy run records name `line-lost`, task 76 daily
#: from 2026-11-20 through 2026-11-27, and no route anywhere put a line back.
_RELAND_TEXT = ('- 00:54 PST — **Scheduler alert not delivered** '
                "(discord.home_channel is unset; the alert exists only in this log line)")

_RELAND_HEAD = "---\ntype: note\n---\n\n# 2026-11-27\n\n- 06:00 PST — pre-existing\n"


def _reland_fixture(root: Path):
    """A daily note, its ledger, and the line that was confirmed into it.

    Returns (notes dir, ledger path, note path). Callers append `_RELAND_TEXT` to the
    note, witness it, and then rewrite the whole file to simulate the eraser.
    """
    notes = root / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    ledger = root / "alerts" / "daily-note-appends.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    note = notes / "2026-11-27.md"
    note.write_text(_RELAND_HEAD, encoding="utf-8")
    return notes, ledger, note


def _witness_reland(ledger: Path, note: Path, text: str, **extra):
    """Book one append witness row for `text`, in the shape the writer books it."""
    row = {"ts": datetime.now(timezone.utc).isoformat(), "note_path": str(note),
           "line_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
           "entry_prefix": text[:80], "line": text}
    row.update(extra)
    with open(ledger, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")
    return row


def _ledger_rows(ledger: Path):
    return [json.loads(ln) for ln in
            (ledger.read_text(encoding="utf-8").splitlines() if ledger.exists() else [])
            if ln.strip()]


def test_reland_puts_a_rewritten_away_line_back_verbatim(tmp_path, monkeypatch):
    """Clause 2: an in-window row whose sha matches no line of its note, and which
    carries `line`, has that stored line appended back VERBATIM, and the next run over
    the same fixture no longer counts it lost.

    This is the shape the real loss takes: a whole-file rewrite composed from a stale
    snapshot, which is what the 2026-11-25 note's committed sizes say (26 -> 32 -> 42 ->
    38 -> 60 -> 26 lines) and why the guardian's section refresh was ruled out as the
    eraser. The re-land must be append-only, and the line's own `- 00:54 PST` stamp must
    survive: re-stamping from now would hash to a different sha and leave THIS row lost
    forever, manufacturing the very verdict the repair exists to clear.
    """
    notes, ledger, note = _reland_fixture(Path(tmp_path))
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(notes))
    monkeypatch.setenv("LLOYD_DAILY_NOTE_APPEND_LEDGER", str(ledger))
    note.write_text(_RELAND_HEAD + "\n" + _RELAND_TEXT + "\n", encoding="utf-8")
    _witness_reland(ledger, note, _RELAND_TEXT)
    assert shc.check_daily_note_appends(ledger=ledger)["state"] \
        == shc.DAILY_NOTE_APPENDS_GREEN

    note.write_text(_RELAND_HEAD, encoding="utf-8")      # the whole-file eraser
    result = shc.check_daily_note_appends(ledger=ledger)
    assert result["rows_lost"] == 1, result
    assert result["rows_relanded"] == 1, result
    assert result["rows_unrelandable"] == 0, result["unrelandable"]
    assert result["rows_reland_failed"] == 0, result["unrelandable"]
    assert _RELAND_TEXT in note.read_text(encoding="utf-8")
    # The rest of the note is byte-identical to what the eraser left: the repair appends.
    assert note.read_text(encoding="utf-8") == _RELAND_HEAD + "\n" + _RELAND_TEXT + "\n"
    # The stamp is the ORIGINAL hour, not the hour the repair ran.
    assert result["relanded"][0]["entry_prefix"] == _RELAND_TEXT[:80]
    assert result["relanded"][0]["line_sha256"] == \
        hashlib.sha256(_RELAND_TEXT.encode("utf-8")).hexdigest()

    again = shc.check_daily_note_appends(ledger=ledger)
    assert again["state"] == shc.DAILY_NOTE_APPENDS_GREEN, again
    assert again["rows_relanded"] == 0 and again["rows_lost"] == 0, again
    # The event row is the record of a repair, NOT an append: counting it as one would
    # raise the denominator for an alarm nobody raised.
    assert again["rows_examined"] == 1, again
    events = [r for r in _ledger_rows(ledger) if r.get("event") == "relanded"]
    assert len(events) == 1 and events[0]["line"] == _RELAND_TEXT, events
    assert events[0]["note_path"] == str(note) and events[0]["line_sha256"] == \
        result["relanded"][0]["line_sha256"], events[0]
    assert len(_ledger_rows(ledger)) == 2, "the append row is never rewritten in place"


def test_reland_fire_a_second_rewrite_and_it_is_detected_and_landed_again(tmp_path,
                                                                          monkeypatch):
    """Clause 4 (no-dedupe half): a SECOND simulated whole-file rewrite of the same note
    is detected afresh and re-landed again — one event per loss, never one event per
    line.

    This is the property #1727 bought at the cost of three duplicate ledger rows, and it
    is the property that makes a chronic eraser visible: a ledger that books a row every
    time says so in `grep -c '"event": "relanded"'`, where a ledger that folded a repeat
    into its first row would report one repair forever and hide that the note is being
    rewritten on a schedule.
    """
    notes, ledger, note = _reland_fixture(Path(tmp_path))
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(notes))
    monkeypatch.setenv("LLOYD_DAILY_NOTE_APPEND_LEDGER", str(ledger))
    note.write_text(_RELAND_HEAD + "\n" + _RELAND_TEXT + "\n", encoding="utf-8")
    _witness_reland(ledger, note, _RELAND_TEXT)

    for loss_no in (1, 2):
        note.write_text(_RELAND_HEAD, encoding="utf-8")   # the eraser, again
        result = shc.check_daily_note_appends(ledger=ledger)
        assert result["rows_lost"] == 1, (loss_no, result)
        assert result["rows_relanded"] == 1, (loss_no, result)
        assert _RELAND_TEXT in note.read_text(encoding="utf-8")
        events = [r for r in _ledger_rows(ledger) if r.get("event") == "relanded"]
        assert len(events) == loss_no, (loss_no, events)
    # Detection still precedes repair: after both the state is green with no new loss.
    quiet = shc.check_daily_note_appends(ledger=ledger)
    assert quiet["state"] == shc.DAILY_NOTE_APPENDS_GREEN and \
        quiet["rows_lost"] == 0 and quiet["rows_examined"] == 1, quiet


def test_reland_reports_both_counts_on_the_verdict_line(tmp_path, monkeypatch, capsys):
    """Clause 4 (print half): `--component daily_note_appends` prints `relanded N` BESIDE
    `lost N` on the verdict line when a line came back.

    Task #76's run record quotes the verdict line, not the detail beneath it — that
    quote is the only artefact the 2026-11-25 losses ever left. Two numbers that travel
    together have to PRINT together: `2 lost` alone reads as "2 missing right now", which
    after a repair is false, and a report that overstates what is missing trains a reader
    to skip the ERROR — the exact failure mode that left this finding unopened for eight
    days.
    """
    notes, ledger, note = _reland_fixture(Path(tmp_path))
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(notes))
    monkeypatch.setenv("LLOYD_DAILY_NOTE_APPEND_LEDGER", str(ledger))
    note.write_text(_RELAND_HEAD + "\n" + _RELAND_TEXT + "\n", encoding="utf-8")
    _witness_reland(ledger, note, _RELAND_TEXT)
    note.write_text(_RELAND_HEAD, encoding="utf-8")

    argv = [str(SCRIPT), "--component", "daily_note_appends"]
    monkeypatch.setattr(sys, "argv", argv)
    code = shc.main()
    out = capsys.readouterr().out
    assert code == 3, "a repaired loss still fails the box: the mutator is still there"
    verdict = [ln for ln in out.splitlines() if "daily_note_appends —" in ln]
    assert len(verdict) == 1, out
    assert "1 lost, 1 relanded, 0 unrelandable" in verdict[0], verdict[0]
    assert verdict[0].index("lost,") < verdict[0].index("relanded")
    assert "RELANDED line sha256=" in out and _RELAND_TEXT[:80] in out


def test_reland_never_rebuilds_a_lost_line_from_the_80_char_prefix(tmp_path, monkeypatch,
                                                       capsys):
    """Clause 3: a row whose sha is missing but which has NO `line` field is never written
    from `entry_prefix`. It is still counted lost, and reported `unrelandable N`.

    This is the majority of the real ledger, not an edge case: every row written before
    #4658 carries `{entry_prefix, line_sha256, note_path, ts}` and nothing else — all 134
    rows of the production file — and 4 of the 8 rows in the 2026-11-27 window have a
    prefix of EXACTLY 80 characters, cut off mid-word, against real alert lines that run
    to 477. Rebuilding from that hint would type a fabricated sentence into the one file a
    person reads, and a halt nobody wrote is worse than a halt that is missing.
    """
    notes, ledger, note = _reland_fixture(Path(tmp_path))
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(notes))
    monkeypatch.setenv("LLOYD_DAILY_NOTE_APPEND_LEDGER", str(ledger))
    full = ("- 06:03 PST — **Scheduler halt** — the over-cap halt was raised because "
            "the queue of pending jobs exceeded the ceiling for this window")
    assert len(full) == 134 and len(full) > A.WITNESS_ENTRY_PREFIX_CHARS, len(full)
    hint = full[:A.WITNESS_ENTRY_PREFIX_CHARS]
    assert len(hint) == 80 and hint[79].isalpha() and full[80].isalpha(), (
        f"{hint!r} is not cut mid-word: the point of this node is that the hint ends "
        "INSIDE a word, which is what 4 of the 8 rows in the 2026-11-27 window do")
    _witness_reland(ledger, note, full)
    row = _ledger_rows(ledger)[-1]
    del row["line"]                             # a pre-#4658 row: the hint is all it has
    row["entry_prefix"] = hint
    row["line_sha256"] = hashlib.sha256(full.encode("utf-8")).hexdigest()
    with open(ledger, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")
    before = note.read_text(encoding="utf-8")

    result = shc.check_daily_note_appends(ledger=ledger)
    assert result["rows_lost"] == 1 and result["rows_relanded"] == 0, result
    assert result["rows_unrelandable"] == 1, result
    assert result["unrelandable"][0]["why"] == shc.DAILY_NOTE_APPENDS_NO_FULL_TEXT
    assert note.read_text(encoding="utf-8") == before, "nothing was written from a hint"
    assert hint not in note.read_text(encoding="utf-8")
    assert "queue of pe" not in note.read_text(encoding="utf-8")
    assert len(_ledger_rows(ledger)) == 1, "no event row for a repair that did not happen"

    argv = [str(SCRIPT), "--component", "daily_note_appends"]
    monkeypatch.setattr(sys, "argv", argv)
    assert shc.main() == 3
    out = capsys.readouterr().out
    assert "0 lost" not in out and "0 relanded, 1 unrelandable" in out, out
    assert "UNRELANDABLE line sha256=" in out


def test_reland_only_when_the_ledger_variable_points_at_a_fixture_ledger(tmp_path,
                                                                         monkeypatch,
                                                                         capsys):
    """Clause 5 (#2213's one-pair rule, extended to a write path): `LLOYD_DAILY_NOTE_DIR`
    set with `LLOYD_DAILY_NOTE_APPEND_LEDGER` unset must write nothing into the real vault
    or the production ledger.

    Read-only, that combination was a self-check skip (#2213 made the WRITER refuse it:
    the leg resolves its ledger to the DEFAULT under exactly those two variables). Once
    the leg can WRITE it is worse than a skipped check, because the rows it reads under
    that configuration are the PRODUCTION rows and their `note_path`s name the real
    `~/obsidian/memory/*.md` notes — a run that believes it is pointed at a scratch
    directory would be appending into the live vault. So the re-land is refused there, and
    the refusal is PRINTED: #2213's own lesson was that a silent skip reads as a green
    probe, and a silent refusal-to-repair would read as one too.

    This test must not write either: it asserts against the real vault file and the real
    ledger instead, so if the guard ever regresses the failure names the damage.
    """
    notes, _, note = _reland_fixture(Path(tmp_path))
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(notes))
    monkeypatch.delenv("LLOYD_DAILY_NOTE_APPEND_LEDGER", raising=False)
    # The default is a literal `~/lloyd-data/...`, so the DEFAULT LOCATION is
    # re-pointed at a scratch stand-in rather than used: a test that appended a row to
    # the real ledger would be committing the very #2213 violation this family exists to
    # prevent — and it would then sit in the 48 h window as a permanent fake loss.
    # Production's path is still asserted, so the test describes the real seam.
    real_ledger = shc._daily_note_append_ledger()
    assert str(real_ledger) == "~/lloyd-data/alerts/daily-note-appends.jsonl" \
        or real_ledger == Path.home() / "lloyd-data/alerts/daily-note-appends.jsonl", \
        real_ledger
    real_before = real_ledger.read_bytes() if real_ledger.exists() else None
    production_ledger = tmp_path / "prod-default" / "daily-note-appends.jsonl"
    production_ledger.parent.mkdir()
    monkeypatch.setattr(shc, "DAILY_NOTE_APPEND_LEDGER_DEFAULT", str(production_ledger))

    # A row naming a note OUTSIDE the fixture dir: what a production row looks like.
    victim = tmp_path / "real-vault-note.md"
    victim.write_text(_RELAND_HEAD, encoding="utf-8")
    _witness_reland(production_ledger, victim, _RELAND_TEXT)
    before = production_ledger.read_text(encoding="utf-8")

    result = shc.check_daily_note_appends()          # no ledger= — the default resolution
    assert result["ledger"] == str(production_ledger), result["ledger"]
    assert result["rows_lost"] == 1, result
    assert result["rows_lost"] == 1, result
    assert result["rows_relanded"] == 0, result
    assert result["reland_skipped"] and "LLOYD_DAILY_NOTE_APPEND_LEDGER" \
        in result["reland_skipped"], result["reland_skipped"]
    assert _RELAND_TEXT not in victim.read_text(encoding="utf-8")
    assert production_ledger.read_text(encoding="utf-8") == before, \
        "the default ledger gained a row from a fixture run"
    if real_before is not None:
        assert real_ledger.read_bytes() == real_before, (
            "the PRODUCTION ledger changed during a fixture run — this is the damage "
            "the guard above exists to prevent, and the run that regresses it should "
            "say so by naming the file it wrote")

    argv = [str(SCRIPT), "--component", "daily_note_appends"]
    monkeypatch.setattr(sys, "argv", argv)
    assert shc.main() == 3
    out = capsys.readouterr().out
    assert "0 relanded" in out and "skipped" in out, out


def test_reland_opt_out_returns_the_read_only_leg(tmp_path, monkeypatch):
    """The operator's switch: `reland=False`, or `LLOYD_HEALTH_DAILY_NOTE_NO_RELAND`,
    reports the loss and touches nothing.

    Every other path in this file is read-only, so the one that is not needs a way back
    that does not require reading the code to find. The skip is reported rather than
    silent for #2213's reason: a refusal to repair that prints nothing reads as a green
    probe.
    """
    notes, ledger, note = _reland_fixture(Path(tmp_path))
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(notes))
    monkeypatch.setenv("LLOYD_DAILY_NOTE_APPEND_LEDGER", str(ledger))
    note.write_text(_RELAND_HEAD + "\n" + _RELAND_TEXT + "\n", encoding="utf-8")
    _witness_reland(ledger, note, _RELAND_TEXT)
    note.write_text(_RELAND_HEAD, encoding="utf-8")

    by_arg = shc.check_daily_note_appends(ledger=ledger, reland=False)
    assert by_arg["rows_lost"] == 1 and by_arg["rows_relanded"] == 0, by_arg
    assert by_arg["state"] == shc.DAILY_NOTE_APPENDS_LOST
    assert "disabled by request" in by_arg["reland_skipped"], by_arg["reland_skipped"]
    assert _RELAND_TEXT not in note.read_text(encoding="utf-8")

    monkeypatch.setenv("LLOYD_HEALTH_DAILY_NOTE_NO_RELAND", "1")
    by_env = shc.check_daily_note_appends(ledger=ledger)
    assert by_env["rows_relanded"] == 0 and by_env["reland_skipped"], by_env
    assert _RELAND_TEXT not in note.read_text(encoding="utf-8")


def test_a_confirmed_append_books_the_whole_line_it_wrote(witness):
    """Clause 1 (#4658): on a confirmed append the witness row carries the WHOLE line in
    a new `line` field, byte-identical to what is in the note, with `entry_prefix`,
    `line_sha256`, `note_path` and `ts` unchanged.

    This field is the difference between a repairable loss and a permanent one. The
    production ledger's 134 pre-#4658 rows hold those four keys and nothing else, and the
    2026-11-26 halt they witnessed is now unrecoverable on this box: 80 characters in the
    ledger, and `git log --all -S` finds the line in no committed blob of that note. A
    re-land needs the text, the text exists only in the writer's hand at the moment it
    confirms, and a row that cannot be re-landed is a row whose alert is gone the first
    time a stale-snapshot rewriter touches its note.

    The sha stays over `line` and `entry_prefix` stays a 80-char hint: this field is
    ADDITIVE, because a leg that hashed the new field instead would invalidate every row
    the ledger already holds, and a re-land must make the EXISTING row's sha match again.
    """
    note = witness["notes"] / f"{_today()}.md"
    assert A.append_daily_alert_line(
        "over-cap halt: 3 queued jobs refused this window") is True

    row = _rows(witness["ledger"])[-1]
    assert set(row) == {"ts", "note_path", "line_sha256", "entry_prefix", "line"}, row
    landed = _alert_lines(note)
    assert len(landed) == 1, landed
    assert row["line"] == landed[0], (
        f"the ledger holds {row['line']!r} but the note holds {landed[0]!r}: a re-land "
        "appends this field verbatim, so anything short of byte-identical puts a "
        "sentence into the daily note that its author never wrote")
    # The four pre-existing keys are untouched by the new one.
    assert row["entry_prefix"] == row["line"][:A.WITNESS_ENTRY_PREFIX_CHARS], row
    assert row["line_sha256"] == hashlib.sha256(
        row["line"].encode("utf-8")).hexdigest(), "the sha is still over the line"
    assert row["note_path"] == str(note), row
    # And the field is long enough to hold a real alert: the 2026-11-27 over-cap halt
    # line ran to 477 characters, five times the hint's ceiling.
    long_body = "cluster summary: " + ", ".join(f"suffix-{i}" for i in range(40))
    assert A.append_daily_alert_line(long_body) is True
    wide = _rows(witness["ledger"])[-1]
    assert len(wide["entry_prefix"]) == A.WITNESS_ENTRY_PREFIX_CHARS
    assert wide["line"] == wide["entry_prefix"] + wide["line"][
        A.WITNESS_ENTRY_PREFIX_CHARS:], "the hint is a cut, not the record"
    assert len(wide["line"]) > A.WITNESS_ENTRY_PREFIX_CHARS, wide


# ── #5181: the observation kind a clause carries has to arrive with the clause ──


def _knowledge_health_script():
    """The #60 instrument, loaded the way the scheduler runs it (a hyphenated script)."""
    spec = importlib.util.spec_from_file_location(
        "_khr_5181", Path(__file__).resolve().parents[1] / "scripts" / "memory" /
        "knowledge-health-report.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_report_hands_the_notify_route_every_kind_it_marked(tmp_path, monkeypatch):
    """#5181 clause 5, first leg: the #60 report's own emitter delivers a body in which
    every clause still carries its kind — and that route is where the clause's chain ends
    on an unconfigured box.

    The clause names the chain `knowledge-health-report.py::_alert` →
    `app.discord_notify._discord_notify_task_complete` → `app.autonomy.append_daily_alert_line`.
    The first arrow is real and is proven below. The second one does not exist here:
    `_discord_notify_task_complete` returns at its own `if not home_channel or not token:`
    guard (app/discord_notify.py:64-65) without the fall-through `discord_alert` has, and
    this box carries `discord.home_channel: null` and an empty token by Alan's ruling of
    2026-11-07. So the last assertion pins THAT — no note line — rather than letting the
    node read as if the note leg had run. The note leg is proven by the next node, over
    the transport alarms actually take, and #5181's item text carries the finding that the
    task-complete route drops an alarm instead of falling back.
    """
    from app.alarms import INSTANT, kind_of
    import app.discord_notify as discord_notify

    notes = tmp_path / "notes"
    notes.mkdir()
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(notes))
    monkeypatch.setenv(LEDGER_ENV, str(tmp_path / "alerts" / "appends.jsonl"))
    # The box's real state, pinned rather than assumed: no token means no post is
    # attempted and no network is touched, which is also how this box runs.
    monkeypatch.setattr(discord_notify, "_discord_token", lambda: None)

    khr = _knowledge_health_script()
    alarms = khr._alarms(
        {"edges_active": 10, "nodes_total": 1},
        {"contaminated_dirs": 3, "foreign_facts": 9,
         "untagged": {"over_floor": True, "facts": 500, "share_pct": 40,
                      "records": 1200, "dirs": 30, "floor_pct": 5},
         "ghost_rows": 90, "ghost_entities": 5, "ghost_rate": 0.0, "ghost_files": 0},
        3, 100, {"facts": 90, "entities": 90, "unregistered_dirs": 0})
    assert len(alarms) == 6, f"expected six clauses from the five inputs, got {alarms}"

    # The instrument's own emitter, run for real: `_alert` builds the body, imports the
    # notify function inside its own body and drives it with `asyncio.run`, so none of
    # that is reproduced here. The spy only watches what crossed the boundary.
    captured = []
    real = discord_notify._discord_notify_task_complete

    async def _spy(task_id, title, response_preview):
        captured.append((task_id, title, response_preview))
        return await real(task_id, title, response_preview)

    monkeypatch.setattr(discord_notify, "_discord_notify_task_complete", _spy)
    khr._alert(alarms, tmp_path / "knowledge-health-2026-12-13.json")

    assert len(captured) == 1, (
        f"`_alert` reached the notify route {len(captured)} times, so the body asserted "
        "below is not the one the shipped emitter builds")
    task_id, title, body = captured[0]
    assert (task_id, title) == (60, "Knowledge Health Report"), (task_id, title)
    marked = [kind_of(ln) for ln in body.splitlines() if kind_of(ln)]
    assert len(marked) == 6, (
        f"the join inside `_alert` arrived with {len(marked)} of six markers, so the kind "
        "is a property of the producer's list and not of the text a transport carries")
    assert all(k == {"kind": INSTANT, "hours": None} for k in marked), marked
    # The route's real end on this box: the task-complete notifier declines, and unlike
    # `discord_alert` it declines into nothing. Pinned because the item asserted the
    # opposite, and a reader who believed that would look for these six lines in a note.
    note = notes / f"{datetime.now().astimezone().date().isoformat()}.md"
    assert not note.exists(), (
        "the task-complete notify route wrote to the daily note, so the fall-through this "
        "node says it lacks now exists and #5181's finding about it is stale")


def test_a_marked_clause_over_the_alarm_transport_lands_with_its_kind(tmp_path,
                                                                      monkeypatch):
    """#5181 clause 5, the leg that does exist: a marked clause the worker fleet actually
    emits travels `workers.fleet_watchdog._alert` → `discord_alert` →
    `_survive_the_dropped_alert` → `append_daily_alert_line` and is still classifiable
    where a person reads.

    Both kinds are sent, because the two shapes are the whole vocabulary and the note has
    to carry each honestly: the `window` line is built by the shipped throughput emitter
    from a census over a real seeded `runs` store, so its hours are the store's own age
    rather than a literal in this file; the `instant` line is one of the #60 report's
    clauses, whose own notify route stops short of the note (the node above), sent here
    over the transport alarms take so the marker's survival is proven for both kinds.

    The kinds are read back FROM THE NOTE. Every hop rewrites the head of a line — the
    join puts a bullet before a clause, the fallback puts a bold delivery-failure sentence
    before the body — so a parser anchored at byte 0 would be unreadable on the one
    surface this change exists for.
    """
    import asyncio
    import sqlite3

    from app.alarms import INSTANT, kind_of, mark_clause
    import app.discord_notify as discord_notify
    import workers.fleet_watchdog as fw
    from workers.queue import WorkQueue

    notes = tmp_path / "notes"
    notes.mkdir()
    # The full trio (#2213 and the fold's own half of it): note dir, witness ledger and
    # fold state, so nothing here reaches the live note or suppresses a production alarm
    # off a synthetic day.
    monkeypatch.setenv("LLOYD_DAILY_NOTE_DIR", str(notes))
    monkeypatch.setenv(LEDGER_ENV, str(tmp_path / "alerts" / "appends.jsonl"))
    monkeypatch.setenv(discord_notify.DAILY_NOTE_FOLD_STATE_ENV,
                       str(tmp_path / "alerts" / "fold.json"))
    monkeypatch.setattr(discord_notify, "_discord_token", lambda: None)

    # A real store with two complete UTC days: 7 failures on the older day, 41 on the
    # newer, the 2026-10-16 shape this alarm was written for.
    today = datetime.now(timezone.utc).date()
    day = (today - timedelta(days=1)).isoformat()
    prev = (today - timedelta(days=2)).isoformat()
    db = tmp_path / "kind-note.db"
    WorkQueue(db)                                        # creates the schema
    conn = sqlite3.connect(str(db))
    rows = ([(f"{prev}T12:00:{n:02d}+00:00") for n in range(7)]
            + [f"{day}T00:{n // 60:02d}:{n % 60:02d}+00:00" for n in range(41)])
    for n, stamp in enumerate(rows):
        conn.execute(
            "INSERT INTO runs (run_id, queue_id, source, task_id, status,"
            " started_at, completed_at, summary) VALUES (?,?,?,?,?,?,?,?)",
            (f"run-{n}", None, "unit-test", None, "failed", stamp, stamp,
             f"run {n} failed: no structured answer"))
    conn.commit()
    conn.close()

    now = datetime.fromisoformat(f"{today.isoformat()}T00:05:00+00:00")
    census = fw._throughput_census(WorkQueue(db), now=now)
    assert census is not None, (
        "the census declined a store with two complete UTC days, so there is no shipped "
        "emitter here for the marker to travel on")
    window_line = fw._throughput_alert_message(census)
    assert kind_of(window_line) == census["observation_kind"], (
        "the emitted line does not carry the kind the census resolved")
    # 25 h 5 min of coverage on a two-day request: the oldest seeded row is 12:00Z on the
    # prior day and the clock is pinned to 00:05Z today, so a marker that printed the
    # REQUEST would say 48 and the store can only prove 25.08.
    assert kind_of(window_line)["hours"] < 48.0, (
        f"the marker printed the requested span ({kind_of(window_line)}) instead of the "
        "store's own coverage")

    instant_line = mark_clause(
        "90 facts_idx rows whose file_path the walk parsed no fact file for — above the "
        "60 floor", INSTANT)

    asyncio.run(fw._alert(window_line))
    asyncio.run(discord_notify.discord_alert(
        "Knowledge-graph health alarm:\n• " + instant_line,
        title="Knowledge Health Report"))

    note = notes / f"{datetime.now().astimezone().date().isoformat()}.md"
    assert note.is_file(), f"the fallback wrote no note at {note}"
    written = note.read_text(encoding="utf-8")
    landed = [kind_of(ln) for ln in written.splitlines() if kind_of(ln)]
    assert len(landed) == 2, (
        f"only {len(landed)} of the two clause kinds survived into the daily note, so a "
        f"responder cannot tell what each clause looked at: {written!r}")
    assert {"kind": INSTANT, "hours": None} in landed, landed
    assert landed.count(census["observation_kind"]) == 1, landed
    assert "**Scheduler alert not delivered**" in written, (
        "the fallback's own sentence is gone from the note, so this run did not travel "
        "the route the claim is about")


def test_marking_a_folded_alarm_is_refused_so_the_fold_cannot_be_un_folded():
    """#5181 clause 5, the guard half: a clause whose head is one of the DECLARED fold
    families cannot be marked, because the fold matches at `^` and a prefix would split
    one finding back into a line per fire.

    The fixtures are read out of `app.discord_notify._ALARM_FAMILIES` itself rather than
    typed from memory, and the node asserts it covered EVERY declared family: a family
    added later without a fixture here is a family this guard has silently stopped
    weighing. Both `queue-age` heads are checked, because #2692 is the reason that family
    has two spellings and a guard that knew only one would un-fold the alternating alarm
    the fold was widened to catch, and both `research-untracked-loss` heads (#5328 clause 5)
    for that same reason, because that builder counts its cohort in its head too, so a guard
    that knew only one spelling would un-fold the alarm across the count-of-one boundary.
    """
    from app.alarms import INSTANT, AlarmKindError, mark_clause
    import app.discord_notify as discord_notify

    heads = {
        "queue-age": ["autonomy scheduler may be stalled: the oldest claimable queue item "
                      "is 240 min old",
                      "queue behind higher-priority work: the oldest claimable queue item "
                      "is 240 min old"],
        "past-next-run": ["13 draft/up_next task(s) more than one period past their own "
                          "next_run — 3 of them more than two periods"],
        # #5328: the two research arms, with both heads of the family that spells its
        # count two ways. The real bodies are multi-paragraph, but the guard weighs the
        # HEAD alone — the fold matches with `re.match` — so this is what a marker would
        # have to displace to un-fold them.
        "research-untracked-loss": [
            "Research note deleted from the vault with no git trace",
            "3 research notes deleted from the vault with no git trace"],
        "research-registry-missing": [
            "Research registry: notes missing from disk rose from 1 to 3 since the last "
            "check"],
    }
    assert {f.name for f in discord_notify._ALARM_FAMILIES} == set(heads), (
        f"the fold declares {[f.name for f in discord_notify._ALARM_FAMILIES]}, this node "
        f"weighs {sorted(heads)}: a family nobody weighs is a family a marker can break")

    for name, fixtures in heads.items():
        for head in fixtures:
            assert discord_notify._alarm_family(head) is not None, (
                f"{head[:60]!r} is no longer a folded alarm, so the check below passes "
                "vacuously and the guard it is supposed to weigh may be gone")
            with pytest.raises(AlarmKindError) as refused:
                mark_clause(head, INSTANT)
            assert "fold" in str(refused.value), refused.value
            assert name in str(refused.value), (
                f"the refusal does not name the family it protected ({name}): a reader "
                "cannot act on a refusal that does not say what would have broken")

    # And the clause this round DOES mark must be one the fold ignores, before and after:
    # if that ever stops being true, the mark has to move off the head or be refused.
    plain = ("worker pool failure throughput: 45 failed runs on UTC 2026-12-12 against 7 "
             "on UTC 2026-12-11")
    marked = mark_clause(plain, "instant")
    assert (discord_notify._alarm_family(plain)
            is discord_notify._alarm_family(marked) is None), (
        "the throughput alarm became a fold family, so marking its head now un-folds it")
