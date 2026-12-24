"""#1488 — the loaded-memory rationale ledger's coverage report.

`scripts/memory/memory_ledger.py status` is the deterministic half of the
proposed nightly curation: which loaded lines have no ledger row, which rows
name a line no longer loaded, and whether the file is inside its curation
margin. Read-only by design — the loaded files are written only through tools
that enforce the ceiling.

Run: .venvs/lloyd/bin/python -m pytest tests/test_memory_ledger.py
"""
import ast
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location("memory_ledger", ROOT / "scripts/memory/memory_ledger.py")
ml = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ml)

USER = """---
segment: lloyd
---

# User

> **Ceiling**: a header rule about the file itself, carries no row.

## operational
- **Scope**: agent memory, knowledge and research notes go in `~/obsidian/`, NEVER `~/lloyd/`.
- **Two daily-note paths** — per-day session notes are FLAT.
- Direct, terse communication; no sycophantic language.
"""


def _dir(tmp_path, user=USER, ledger=None):
    d = tmp_path / "lloyd"
    (d / "memory").mkdir(parents=True)
    (d / "USER.md").write_text(user, encoding="utf-8")
    if ledger is not None:
        (d / "memory" / "user-md-ledger.md").write_text(ledger, encoding="utf-8")
    return d


def test_every_bullet_needs_a_row_and_the_header_needs_none(tmp_path):
    rep = ml.status(_dir(tmp_path))["USER.md"]
    assert rep["entries"] == 3 and rep["rows"] == 0
    assert len(rep["without_row"]) == 3
    assert all(not a.startswith("**Ceiling") for a in rep["without_row"])


def test_a_row_covers_its_line_and_an_edited_line_orphans_its_row(tmp_path):
    scope = ml.anchor_of("- **Scope**: agent memory, knowledge and research notes go in `~/obsidian/`")
    ledger = (f"- anchor: `{scope}` | why: keeps notes out of the code tree | origin: USER.md | "
              "retire_when: never | check: `true` | checked: 2026-09-20\n"
              "- anchor: `A line that was removed from the file` | why: x | checked: 2026-09-01\n")
    rep = ml.status(_dir(tmp_path, ledger=ledger))["USER.md"]
    assert rep["rows"] == 2
    assert scope not in rep["without_row"] and len(rep["without_row"]) == 2
    assert rep["orphan_rows"] == ["A line that was removed from the file"]
    assert rep["stalest_checked"] == [scope]


def test_a_row_written_through_memory_add_is_read(tmp_path):
    """memory_add prepends `[project] (date) ` to a topic entry."""
    scope = ml.anchor_of("- Direct, terse communication; no sycophantic language.")
    ledger = f"- [project] (2026-09-25) anchor: `{scope}` | why: tone | checked: 2026-09-25\n"
    rep = ml.status(_dir(tmp_path, ledger=ledger))["USER.md"]
    assert rep["rows"] == 1 and scope not in rep["without_row"]


def test_the_anchor_survives_an_edit_to_the_end_of_a_line():
    a = ml.anchor_of("- **Two daily-note paths** — per-day session notes are FLAT `~/obsidian/memory/`.")
    b = ml.anchor_of("- **Two daily-note paths** — per-day session notes are FLAT `~/obsidian/memory/YYYY`.")
    assert a == b and len(a) <= ml.ANCHOR_CHARS and a == a.strip()


def test_curate_flag_is_the_tight_limit_minus_the_margin(tmp_path):
    """#1895 moved the trigger from `ceiling - HEADROOM_BYTES` down to
    `tight_limit - HEADROOM_BYTES` — 12,083 B for USER.md, 19,456 B for MEMORY.md.

    The two assertions this node carried before #1895 are kept verbatim: a file at
    the OLD trigger point still prints the marker, which is exactly clause 4's
    "no file that prints CURATE today stops printing it" leg. What changed is where
    the marker starts, so the new assertions are the new boundary and its −1."""
    ceiling = 16_384
    assert ml.tight_limit("USER.md") == int(0.8 * ceiling) == 13_107
    pad = "x" * (ceiling - ml.HEADROOM_BYTES - len(USER.encode()) + 1)
    rep = ml.status(_dir(tmp_path, user=USER + pad))["USER.md"]
    assert rep["ceiling"] == ceiling and rep["curate"] is True
    rep2 = ml.status(_dir(tmp_path / "b", user=USER))["USER.md"]
    assert rep2["curate"] is False and rep2["headroom"] == ceiling - len(USER.encode())

    on = "x" * (13_107 - ml.HEADROOM_BYTES - len(USER.encode()))
    assert ml.status(_dir(tmp_path / "c", user=USER + on))["USER.md"]["curate"] is False
    over = "x" * (13_107 - ml.HEADROOM_BYTES - len(USER.encode()) + 1)
    assert ml.status(_dir(tmp_path / "d", user=USER + over))["USER.md"]["curate"] is True


def test_status_writes_nothing(tmp_path):
    d = _dir(tmp_path)
    before = {p: p.read_bytes() for p in d.rglob("*") if p.is_file()}
    ml.status(d)
    after = {p: p.read_bytes() for p in d.rglob("*") if p.is_file()}
    assert before == after


# ── #1730 — the anchor field is delimited by ` | `, not by backticks ───────
#
# Both loaded files are written with code spans, so the 60-char span
# `anchor_of()` cuts routinely contains a backtick: 19 of the 54 loaded USER.md
# lines and 24 of the 85 loaded MEMORY.md lines on 2026-09-28. While the row
# grammar was backtick-delimited those lines could never be joined to a row at
# all, and a row written in good faith from `anchor_of()`'s own output came back
# truncated and read as a permanent orphan.

BACKTICK_LINE = ("- **Two daily-note paths** — per-day session notes are FLAT "
                 "`~/obsidian/memory/`, never in a per-month folder.")
# Same shape, but the 60-char span ENDS on the code-span backtick — the case
# where the legacy wrapper's closing backtick was the anchor's own last char.
ENDS_ON_BACKTICK = ("- **Render shaping is FIXED** (`agent-services/tts/shaping/x/`"
                    " — shipped; corrections go to the voice note)")
# A span containing the field delimiter cannot be written into a row at all.
PIPE_LINE = ("- **Two engines answer one queue** — primary | secondary, "
             "never both at once.")
# And a span that opens AND closes on a backtick is indistinguishable from the
# legacy wrapped form, so no reader can tell the wrapper from the anchor.
WRAP_LINE = ("- `djev` is the local decision engine on GPU 2 (`djev_decide` "
             "— its labels are code spans)")
CLEAN = "- Direct, terse communication; no sycophantic language."


def _user_with(entry: str) -> str:
    """The USER.md fixture with its third entry replaced by `entry`."""
    return USER.replace(CLEAN + "\n", entry + "\n")


def _row(anchor: str, checked: str = "2026-09-28") -> str:
    """A row as the 2a-ter template writes one: fields separated by ` | `, the
    anchor written verbatim and unwrapped."""
    return (f"- anchor: {anchor} | why: keeps behaviour pointed at one note | "
            f"origin: #1488 | retire_when: never | check: `true` | checked: {checked}\n")


def test_an_anchor_containing_a_backtick_round_trips_through_a_row():
    """Clause 1: anchor_of(line) → row → ledger_rows() is a round-trip even when
    the anchor crosses a code span. Under the backtick-delimited grammar every
    one of these came back shorter than it went in."""
    for line in (BACKTICK_LINE, ENDS_ON_BACKTICK):
        anchor = ml.anchor_of(line)
        assert "`" in anchor and ml.representable(anchor), anchor
        rows = ml.ledger_rows(_row(anchor))
        assert len(rows) == 1, rows
        assert rows[0]["anchor"] == anchor, (rows[0]["anchor"], anchor)
        assert rows[0]["checked"] == "2026-09-28"


def test_a_backtick_anchor_with_its_row_is_neither_uncovered_nor_orphaned(tmp_path):
    """Clause 2: `status` no longer reports a line that HAS a correct row as
    backfill owed, nor that row as an orphan."""
    anchor = ml.anchor_of(BACKTICK_LINE)
    rep = ml.status(_dir(tmp_path, user=_user_with(BACKTICK_LINE),
                        ledger=_row(anchor)))["USER.md"]
    assert rep["rows"] == 1 and rep["entries"] == 3
    assert anchor not in rep["without_row"], rep["without_row"]
    assert len(rep["without_row"]) == 2
    assert rep["orphan_rows"] == []
    assert rep["unrepresentable"] == []


def test_a_legacy_wrapped_row_still_covers_a_backtick_anchor():
    """The rows already in the vault's ledger were written wrapped in backticks
    — 5 of USER.md's 6 orphans on 2026-09-28 are exactly those rows — so the
    wrapped form has to keep parsing, including the anchor whose own last
    character IS a backtick, where a non-greedy strip would eat that too."""
    for line in (BACKTICK_LINE, ENDS_ON_BACKTICK):
        anchor = ml.anchor_of(line)
        wrapped = f"- anchor: `{anchor}` | why: written before #1730 | checked: 2026-09-20\n"
        rows = ml.ledger_rows(wrapped)
        assert len(rows) == 1 and rows[0]["anchor"] == anchor, (rows, anchor)


def test_status_separates_unrepresentable_lines_from_the_backlog(tmp_path, capsys):
    """Clause 3: a line no row can carry is not curator backlog — in the report,
    in --json, and on the printed line beside `without a row`."""
    pipe = ml.anchor_of(PIPE_LINE)
    assert "|" in pipe and not ml.representable(pipe)
    d = _dir(tmp_path, user=_user_with(PIPE_LINE))
    rep = ml.status(d)["USER.md"]
    assert rep["unrepresentable"] == [pipe]
    assert pipe not in rep["without_row"] and len(rep["without_row"]) == 2
    assert len(rep["without_row"]) + len(rep["unrepresentable"]) == rep["entries"]

    assert ml.main(["status", "--memories-dir", str(d), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["USER.md"]["unrepresentable"] == [pipe]
    assert len(out["USER.md"]["without_row"]) == 2

    assert ml.main(["status", "--memories-dir", str(d)]) == 0
    printed = capsys.readouterr().out
    assert "unrepresentable: 1" in printed and "without a row: 2" in printed
    assert f"    unrepresentable: {pipe}" in printed


def test_an_anchor_that_opens_and_closes_on_a_backtick_is_unrepresentable(tmp_path):
    """The other shape no row can carry: opening and closing on a backtick is
    indistinguishable from the legacy wrapped form, so the parser could not tell
    the anchor from its wrapper even in principle."""
    anchor = ml.anchor_of(WRAP_LINE)
    assert anchor.startswith("`") and anchor.endswith("`"), anchor   # fixture guard
    rep = ml.status(_dir(tmp_path, user=_user_with(WRAP_LINE)))["USER.md"]
    assert rep["unrepresentable"] == [anchor]
    assert anchor not in rep["without_row"]


def test_the_60_char_anchor_rule_survives_the_delimiter_change(tmp_path):
    """Clause 5: #1730 moved the row delimiter and nothing else. The anchor is
    still the first ANCHOR_CHARS normalised characters, so a span with no
    backtick still covers its line in the unwrapped form and in the legacy
    wrapped one, and the span still reaches past an edit at the end of the line
    — the behaviour `test_the_anchor_survives_an_edit_to_the_end_of_a_line`
    pins."""
    a = ml.anchor_of("- **Two daily-note paths** — per-day session notes are FLAT `~/obsidian/memory/`.")
    b = ml.anchor_of("- **Two daily-note paths** — per-day session notes are FLAT `~/obsidian/memory/YYYY`.")
    assert a == b and len(a) <= ml.ANCHOR_CHARS
    clean = ml.anchor_of(CLEAN)
    assert "`" not in clean and ml.representable(clean)
    rows = ml.ledger_rows(_row(clean) + f"- anchor: `{clean}` | why: tone | checked: 2026-09-20\n")
    assert [r["anchor"] for r in rows] == [clean, clean]
    rep = ml.status(_dir(tmp_path, ledger=_row(clean)))["USER.md"]
    assert rep["rows"] == 1 and clean not in rep["without_row"]
    assert rep["orphan_rows"] == []


SKILL = (Path.home() / "obsidian" / "skills" / "nightly-reflection-knowledge-write"
         / "step-2a-ter-curation.md")


def _skill_row_templates() -> list[str]:
    """Every row template the 2a-ter skill shows the nightly, with markdown's
    inline-code escaping undone. The nightly copies what this file literally
    shows into `lloyd/memory/user-md-ledger.md` and a separate process parses it
    back, so the document is the seam — and the vault is a live tree the same way
    the other tests that read `Path.home() / "obsidian"` treat it."""
    text = SKILL.read_text(encoding="utf-8").replace("\\`", "`")
    out = []
    for line in text.splitlines():
        s = line.strip().strip("`").strip().rstrip(".").strip()
        if re.match(r"^- (?:\[[a-z]+\] )?(?:\(\d{4}-\d{2}-\d{2}\) )?anchor:", s):
            out.append(s)
    return out


def test_the_curation_skill_writes_a_row_the_parser_reads():
    """Clause 4: a row built verbatim from the skill's own template, for an entry
    whose anchor contains a backtick, reads back with the whole anchor. The
    template must also not wrap the anchor: the legacy unwrapper would quietly
    repair a re-wrapped template for every anchor EXCEPT a hazard one, so a
    round-trip alone could not tell the two grammars apart."""
    templates = _skill_row_templates()
    assert templates, f"no `- anchor: …` row template found in {SKILL}"
    anchor = ml.anchor_of(BACKTICK_LINE)
    assert "`" in anchor and ml.representable(anchor), anchor
    for tmpl in templates:
        field = tmpl.split("anchor:", 1)[1].split("|", 1)[0].strip()
        assert not field.startswith("`"), f"the skill wraps its anchor again: {tmpl}"
        row = re.sub(r"<[^>]*>", lambda _: anchor, tmpl, count=1)
        rows = ml.ledger_rows(row + "\n")
        assert len(rows) == 1 and rows[0]["anchor"] == anchor, (row, rows)


# ── #1895: the CURATE trigger sits under the TIGHT limit, not the ceiling ────
#
# `status` printed the marker at `ceiling - 1 KiB` (24,576 B for MEMORY.md) while
# the index went red at 20,480 B and the write guard now refuses growth there.
# Live on 2026-09-30: `MEMORY.md: 19918 / 25600 B (headroom 5682)` printed with no
# marker at all, 562 B — under one night's ~870 B append — from a validator nobody
# was being told to fix. The trigger moved down to `tight_limit - 1 KiB`; it can
# only ever widen who is asked, never silence a file that was already asking.

MEMORY_HEAD = "---\ntype: note\n---\n# Lloyd Long-Term Memory\n\n## Section\n"


def _memories_with(tmp_path, memory_bytes: int):
    """A memories dir whose MEMORY.md is exactly `memory_bytes` of short bullets."""
    d = _dir(tmp_path)
    text = MEMORY_HEAD
    line = "- [project] filler entry that is comfortably short\n"
    while len(text.encode()) + len(line.encode()) < memory_bytes:
        text += line
    rem = memory_bytes - len(text.encode())
    if rem:
        text += "#" * (rem - 1) + "\n"
    assert len(text.encode()) == memory_bytes, "fixture is not the size asked for"
    (d / "MEMORY.md").write_text(text, encoding="utf-8")
    return d


def test_curate_fires_for_the_live_index_at_its_current_size(tmp_path):
    """Clause 4: MEMORY.md at its live 19,918 B is 5,682 B inside its ceiling and
    562 B from the 20,480 B tight limit, so it must print CURATE now — the old
    trigger (24,576 B) is the reason it did not, and the assertion that it would
    not is what makes this node pin the change and not the status quo."""
    live_size = 19_918
    rep = ml.status(_memories_with(tmp_path, live_size))["MEMORY.md"]
    assert rep["ceiling"] == 25_600 and rep["tight_limit"] == 20_480
    assert rep["tight_limit"] - ml.HEADROOM_BYTES == 19_456 < live_size
    assert rep["curate"] is True
    assert live_size <= rep["ceiling"] - ml.HEADROOM_BYTES, \
        "the fixture moved inside the OLD trigger, so this node proves nothing"


def test_status_prints_the_marker_for_the_index_and_shows_the_limit(capsys, tmp_path):
    """What the nightly reads, not just the field: the §2a-ter step opens on the
    printed `-> CURATE`, and the number it is measured against is printed beside
    it so a run cannot read the marker and then re-derive the trigger by hand."""
    d = _memories_with(tmp_path, 19_918)
    assert ml.main(["status", "--memories-dir", str(d)]) == 0
    line = [ln for ln in capsys.readouterr().out.splitlines()
            if ln.startswith("MEMORY.md:")][0]
    assert line.startswith("MEMORY.md: 19918 / 25600 B"), line
    assert "tight limit 20480" in line and line.endswith("-> CURATE"), line


def test_the_marker_only_widens_and_never_silences(tmp_path):
    """A file one byte past the OLD trigger keeps the marker, and so does USER.md
    at its live 16,373 B — 4,299 B under its own ceiling, over its own tight limit,
    and the file §2a-ter exists to make the curator act on."""
    old_trigger = 25_600 - ml.HEADROOM_BYTES
    rep = ml.status(_memories_with(tmp_path / "a", old_trigger + 1))["MEMORY.md"]
    assert rep["bytes"] == old_trigger + 1 and rep["curate"] is True

    pad = "x" * (16_373 - len(USER.encode()))
    user_rep = ml.status(_dir(tmp_path / "b", user=USER + pad))["USER.md"]
    assert user_rep["bytes"] == 16_373 and user_rep["curate"] is True


def test_curate_stays_off_while_the_index_has_room_to_append(tmp_path):
    """The other side of the tripwire: at 19,456 B — the trigger itself — the
    marker is still off, so the nightly is not called every hour, and the file it
    calls it has room left in it (one night's ~870 B median append) before the
    write guard starts refusing."""
    rep = ml.status(_memories_with(tmp_path / "q", 20_480 - ml.HEADROOM_BYTES))["MEMORY.md"]
    assert rep["curate"] is False
    rep2 = ml.status(_memories_with(tmp_path / "w", 20_480 - ml.HEADROOM_BYTES + 1))["MEMORY.md"]
    assert rep2["curate"] is True


# ── #1996 — the retire step: bounded by lifecycle, never a way to make room ──
#
# "The ceiling unmoved" was this heading until #2212 moved the number for the two
# live ledgers: `retire` still archives a row whose line is no longer loaded — the
# one retirement that needs no judgement — into `lloyd/reviews/`, and it is still
# never a way to make room (#1881). What #2212 did is change the bound the room is
# measured against. Before it, a ledger was an ordinary topic file and its only
# bound was the 32,768 B write refusal; since it, `memory-md-ledger` and
# `user-md-ledger` are measured at `ledger_ceiling()` — `LEDGER_MULTIPLIER` x the
# ceiling of the file each audits — 5 x MEMORY.md's 25,600 B and 5 x USER.md's
# 16,384 B since #4881 raised the multiple, after #3015's raise to 4 fired #2212's
# trigger — while every other topic file keeps the shared 32,768 B. The node that pins
# "never a way to make room" below therefore refuses an oversized write against the
# `user-md-ledger` bound, and the finding is unchanged:
# archivable rows in the file buy a write nothing.

GONE = "**A line that was retired** — it is no longer in USER.md at all"


def _retire_dir(tmp_path):
    anchors = [ml.anchor_of(e) for e in ml.loaded_entries(USER)]
    ledger = ("# topics/user-md-ledger\n\n"
              + _row(anchors[0]) + _row(GONE[:ml.ANCHOR_CHARS].rstrip())
              + _row(anchors[1]) + "a note that is not a row\n")
    return _dir(tmp_path, ledger=ledger), anchors


def test_retire_moves_an_orphan_row_into_reviews_and_prints_each_move(tmp_path, capsys):
    """Clause 1, through the CLI against a temporary memory dir."""
    d, _ = _retire_dir(tmp_path)
    ledger = d / "memory" / "user-md-ledger.md"
    orphan = _row(GONE[:ml.ANCHOR_CHARS].rstrip())
    assert orphan in ledger.read_text(encoding="utf-8")

    assert ml.main(["retire", "--memories-dir", str(d), "--force"]) == 0
    out = capsys.readouterr().out

    archive = d / "reviews" / "user-md-ledger-archive.md"
    assert archive.is_file() and archive.parent.name == "reviews"
    assert orphan in archive.read_text(encoding="utf-8"), "the row is archived verbatim"
    assert orphan not in ledger.read_text(encoding="utf-8")
    moves = [ln for ln in out.splitlines() if ": archived -> " in ln]
    assert len(moves) == 1 and ml._norm(GONE[:ml.ANCHOR_CHARS]) in moves[0], out
    assert str(archive) in moves[0]
    assert "USER.md: 1 row(s) archived, 2 kept" in out, out
    # The archive is outside the topic directory, so nothing reads it as a ledger
    # and the topic ceiling does not apply to it.
    assert not list((d / "memory").glob("*archive*"))


def test_retire_keeps_a_row_whose_anchor_still_joins_a_loaded_line(tmp_path, capsys):
    """Clause 2: the live rows' bytes are unchanged, and they are reported kept."""
    d, anchors = _retire_dir(tmp_path)
    ledger = d / "memory" / "user-md-ledger.md"
    before = ledger.read_text(encoding="utf-8")

    rep = ml.retire(d, force=True)

    after = ledger.read_text(encoding="utf-8")
    assert rep["USER.md"]["kept"] == 2 and len(rep["USER.md"]["moved"]) == 1
    for a in anchors[:2]:
        assert _row(a) in after
    assert after == before.replace(_row(GONE[:ml.ANCHOR_CHARS].rstrip()), ""), (
        "everything but the orphan row is byte-identical, heading and notes included")
    # A second run finds nothing, moves nothing and does not grow the archive.
    archive = (d / "reviews" / "user-md-ledger-archive.md").read_bytes()
    again = ml.retire(d)
    assert again["USER.md"]["moved"] == [] and again["USER.md"]["kept"] == 2
    assert ledger.read_text(encoding="utf-8") == after
    assert (d / "reviews" / "user-md-ledger-archive.md").read_bytes() == archive


def test_a_ledger_with_no_orphan_is_left_alone_and_no_archive_appears(tmp_path):
    anchors = [ml.anchor_of(e) for e in ml.loaded_entries(USER)]
    d = _dir(tmp_path, ledger="".join(_row(a) for a in anchors))
    before = {p: p.read_bytes() for p in d.rglob("*") if p.is_file()}
    rep = ml.retire(d)
    assert rep["USER.md"]["moved"] == [] and rep["USER.md"]["kept"] == 3
    assert {p: p.read_bytes() for p in d.rglob("*") if p.is_file()} == before
    assert not (d / "reviews").exists()


def test_a_dry_run_prints_the_move_and_writes_nothing(tmp_path, capsys):
    d, _ = _retire_dir(tmp_path)
    before = {p: p.read_bytes() for p in d.rglob("*") if p.is_file()}
    assert ml.main(["retire", "--memories-dir", str(d), "--dry-run", "--force"]) == 0
    assert "would archive" in capsys.readouterr().out
    assert {p: p.read_bytes() for p in d.rglob("*") if p.is_file()} == before


def test_status_reads_one_live_ledger_and_agrees_before_and_after_a_retire(tmp_path):
    """Clause 3: `LEDGERS` is unchanged, every non-retired row counts as it did, and
    the archived row is neither covered nor orphaned afterwards."""
    assert ml.LEDGERS == {"USER.md": "user-md-ledger.md", "MEMORY.md": "memory-md-ledger.md"}
    d, anchors = _retire_dir(tmp_path)
    gone = ml._norm(GONE[:ml.ANCHOR_CHARS])

    before = ml.status(d)["USER.md"]
    assert before["orphan_rows"] == [gone] and before["rows"] == 3
    ml.retire(d, force=True)
    after = ml.status(d)["USER.md"]

    assert after["orphan_rows"] == [], "an archived row is not an orphan"
    assert after["rows"] == 2, "and it is not a row status reads at all"
    for key in ("without_row", "unrepresentable", "stalest_checked",
                "duplicate_anchors", "entries", "bytes", "curate", "ledger"):
        assert after[key] == before[key], key
    assert gone not in after["stalest_checked"] and gone not in after["without_row"]


def test_retire_is_never_a_way_to_make_room(tmp_path, monkeypatch):
    """Clause 4 (#1996), re-pointed by #2212 at the number the ledger is measured by
    now. The behaviour this node exists to pin is untouched — a ledger write that
    would cross the file's bound is refused while archivable rows sit in it, and the
    retire step has no flag that could be used to fit a row — but the bound is no
    longer the shared topic ceiling: `user-md-ledger` is measured at 5 x USER.md's
    16,384 B = 81,920 B (3 x until #3015 and 4 x until #4881, each of which moved the
    multiple and this number with it). The shared constant is asserted to stay 32,768 two
    lines below, which is the
    half neither change must move."""
    import inspect

    from agent_mcp import session
    from app import memory_ceiling as ceiling

    assert ceiling.TOPIC_FILE_CEILING_BYTES == 32_768

    d, _ = _retire_dir(tmp_path)
    monkeypatch.setattr(session, "MEMORIES_ROOT", d)
    monkeypatch.setattr(ceiling, "MEMORIES_DIR", d)
    ledger = d / "memory" / "user-md-ledger.md"
    before = ledger.read_bytes()
    assert ml.status(d)["USER.md"]["orphan_rows"], "the fixture holds an archivable row"

    ledger_bound = ceiling.topic_ceiling("topics/user-md-ledger")
    assert ledger_bound == 81_920, "the derived ledger bound moved"
    res = session._memory_add({"file": "topics/user-md-ledger",
                               "entry": "- anchor: " + "y" * (ledger_bound + 1)})

    assert res.get("code") == "INVALID_PARAM", res
    assert "81,920" in res["error"], res
    assert "32,768" not in res["error"], res
    assert ledger.read_bytes() == before, "the refused write retired nothing to fit"
    assert not (d / "reviews").exists(), "and archived nothing"

    # No size, target or until-it-fits parameter exists to be misused later...
    # #2540 widened this set by exactly one name, `force`, which overrides the #2415
    # orphan refusal and carries no size in any sense. The equality is the point: a
    # second new name has to be argued for here. The ban below is the property this
    # node exists for, kept whole rather than relaxed to accommodate the flag.
    params = set(inspect.signature(ml.retire).parameters)
    assert params == {"memories_dir", "dry_run", "force", "today"}, params
    # The signature equality above is what holds this ban, and a set-intersection
    # assertion under it could never fail, so it is not here. The surface a size flag
    # would actually arrive on is argparse — a `--max-bytes` could be added without
    # touching `retire`'s signature at all — and that surface is pinned by
    # `test_the_retire_cli_offers_exactly_the_flags_it_is_allowed` below.
    # ...no write path calls the step...
    # (`app/memory_ceiling.py` names `memory_ledger.py status` in a docstring; what
    # it must not do is import the module or call its retire step.)
    for rel in ("agent_mcp/session.py", "app/memory_ceiling.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "import memory_ledger" not in src and "retire(" not in src, rel
    # ...and the module says why, by name.
    doc = " ".join((ml.__doc__ or "").split())
    assert "#1881" in doc and "never make room" in doc
    # ...and the CLI refuses a size flag it does not have: argparse exits on the
    # unknown option before `retire` is reached, so the route cannot be handed a byte
    # count by a caller that read §5's 24,576 B trigger as a `retire` argument.
    with pytest.raises(SystemExit):
        ml.main(["retire", "--memories-dir", "/nonexistent-dir-for-this-assert",
                 "--max-bytes", "24576"])


# ── #2415 made mechanical: retire refuses an undispositioned orphan row (#2540) ──
#
# §5 of the curator skill has ordered disposition before retire since #2415, and for
# all that time `retire` has done its own anchor arithmetic and moved whatever
# disagreed with it. The row that leaves by that door is the row that documented a
# line nobody can now name — dispositioned by nobody, reported as `archived`. The
# nodes below are the gate: refusal by default, `--force` for a run that actually
# read the rows, and ONE measurement — `status`'s own `orphan_rows` — behind both the
# guard and the number it prints.
#
# Every node above that exercises the archive route now passes the override. That is
# not a softening: `retire`'s movable set IS `status`'s orphan set (both are ledger
# rows minus loaded lines), so a ledger with anything to move is a ledger with
# something to refuse, and the only honest way to test the archiver is to say the
# override out loud. `test_a_ledger_with_no_orphan_is_left_alone_and_no_archive_appears`
# stays on the default path, because it has nothing to refuse.


def _orphans(n: int) -> str:
    """N rows whose anchors join no line of USER.md. Distinct anchors, so `status`'s
    count of orphan ANCHORS and `retire`'s count of moved ROWS are the same number
    and a node can say which of the two it is asserting."""
    return "".join(_row(f"**A loaded line that is gone {i}** — no bullet carries it"
                        [:ml.ANCHOR_CHARS].rstrip()) for i in range(1, n + 1))


def _refused_dir(tmp_path, orphans: int = 1):
    """A memories dir whose USER ledger holds `orphans` undispositioned rows beside
    one row whose line is still loaded, so it is a real ledger and not a pile of
    orphans, and `kept` is a real number."""
    anchors = [ml.anchor_of(e) for e in ml.loaded_entries(USER)]
    ledger = ("# topics/user-md-ledger\n\n" + _orphans(orphans)
              + _row(anchors[0]) + "a note that is not a row\n")
    return _dir(tmp_path, ledger=ledger)


def test_one_undispositioned_orphan_row_refuses_the_whole_ledger(tmp_path, capsys):
    """Clause 1: one orphan row, and `retire` moves nothing for that file, writes no
    `reviews/<ledger>-archive.md`, and prints the refusal IN PLACE of the tally.

    The byte size of this fixture is decoration, not a condition. Triage measured
    `user-md-ledger.md` live at 28,157 B on 2026-10-11 — past §5's 24,576 B trigger
    to run `retire` at all — with 0 orphan rows that day, so the file is one reworded
    index line away from exactly this shape. The guard cannot see a byte: #1881 bans
    this route making room, which is what `test_retire_is_never_a_way_to_make_room`
    is for, and the pair below pins the claim rather than asserting it.
    """
    d = _refused_dir(tmp_path)
    ledger = d / "memory" / "user-md-ledger.md"
    before = ledger.read_bytes()

    assert ml.main(["retire", "--memories-dir", str(d)]) == 0
    out = capsys.readouterr().out

    assert "USER.md: refused, 1 orphan row(s) undispositioned (#2415) — " \
           "disposition first, or --force" in out, out
    assert "row(s) archived" not in out, f"the tally was followed, not replaced: {out}"
    assert "MEMORY.md: nothing retired (no loaded file)" in out, out
    assert ledger.read_bytes() == before, "not one byte moved, kept rows included"
    assert not (d / "reviews").exists(), "a refused ledger creates no archive at all"


def test_the_refusal_says_the_number_status_says(tmp_path, capsys, monkeypatch):
    """Clause 2: the N in the refusal is the length of that file's `orphan_rows` in
    the `status` report over the same fixture, and it comes from that call rather
    than from arithmetic the guard repeats. Two measurements of one fact is how a
    green gate and a green report come to disagree; one measurement cannot."""
    d = _refused_dir(tmp_path, orphans=3)
    reported = ml.status(d)["USER.md"]["orphan_rows"]
    assert len(reported) == 3, "the fixture is the denominator this node is about"

    assert ml.main(["retire", "--memories-dir", str(d), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["USER.md"]["refused"] == 3

    # The number travels with `status`: doctor its orphan set and the refusal follows
    # it, even though the ledger's own rows would have supported 3.
    real = ml.status

    def doctored(md):
        rep = real(md)
        rep["USER.md"]["orphan_rows"] = ["fabricated"] * 7
        return rep

    monkeypatch.setattr(ml, "status", doctored)
    assert ml.main(["retire", "--memories-dir", str(d)]) == 0
    out = capsys.readouterr().out
    assert "USER.md: refused, 7 orphan row(s) undispositioned (#2415)" in out, out


def test_force_moves_the_rows_the_refusal_withheld_and_says_the_count(tmp_path, capsys):
    """Clause 3: the same fixture with `--force` archives exactly the refused rows
    and prints the override count. The flag is §5's route for a run that read every
    orphan row and chose the archive over hand disposition — and the number is
    printed because an override that does not say what it overrode is the forgotten
    sentence again, one flag closer."""
    d = _refused_dir(tmp_path, orphans=2)
    ledger = d / "memory" / "user-md-ledger.md"
    rows = _orphans(2)
    assert rows in ledger.read_text(encoding="utf-8")

    assert ml.main(["retire", "--memories-dir", str(d), "--force"]) == 0
    out = capsys.readouterr().out

    archive = d / "reviews" / "user-md-ledger-archive.md"
    assert archive.is_file()
    assert rows in archive.read_text(encoding="utf-8"), "both refused rows, verbatim"
    assert rows not in ledger.read_text(encoding="utf-8")
    assert "USER.md: 2 row(s) archived, 1 kept (line still loaded)" in out, out
    assert "USER.md: --force override: 2 orphan row(s) archived undispositioned " \
           "(#2415)" in out, out
    assert "refused," not in out, "an override is not also a refusal"


def test_a_ledger_with_nothing_to_refuse_prints_the_tally_it_always_printed(tmp_path,
                                                                           capsys):
    """Clause 4: the guard is a refusal, not a re-format. With 0 orphan rows the line
    is byte for byte the one #1488 pinned — `0 row(s) archived, N kept (line still
    loaded)` — with no refusal and no override anywhere in the output, so the curator
    greps for the tally survives this change unchanged."""
    anchors = [ml.anchor_of(e) for e in ml.loaded_entries(USER)]
    d = _dir(tmp_path, ledger="# topics/user-md-ledger\n\n"
                              + _row(anchors[0]) + _row(anchors[1]))

    assert ml.main(["retire", "--memories-dir", str(d)]) == 0
    out = capsys.readouterr().out
    assert "USER.md: 0 row(s) archived, 2 kept (line still loaded)" in out, out
    assert "refused" not in out and "override" not in out and "--force" not in out, out
    assert not (d / "reviews").exists()


def test_the_retire_cli_offers_exactly_the_flags_it_is_allowed(tmp_path, capsys):
    """#2540's ban, held on the surface a size flag would arrive on.

    A `--max-bytes` can be added to the subparser without touching `retire`'s
    signature, so the signature equality in
    `test_retire_is_never_a_way_to_make_room` cannot see the change. This asks argparse
    what the verb accepts. `--force` is the one name #2540 added, and it is here because
    it overrides the #2415 disposition refusal and carries no size in any sense.
    """
    with pytest.raises(SystemExit) as caught:
        ml.main(["retire", "--help"])
    out = capsys.readouterr().out
    assert caught.value.code == 0, out
    options = set(re.findall(r"--[a-z][a-z-]*", out))
    assert options == {"--help", "--memories-dir", "--dry-run", "--json", "--force"}, out


def test_the_script_run_as_a_subprocess_prints_the_refusal_it_promises(tmp_path):
    """The boundary §5 actually crosses: the curator runs this file as a program, not as
    an import, so the contract is argv bytes in and stdout bytes out. Calling
    `ml.main([...])` shares an interpreter with the code under test and would miss a
    parser that only breaks when the shell hands it real strings, or a refusal that
    never reaches the pipe a nightly run captures.
    """
    script = ROOT / "scripts" / "memory" / "memory_ledger.py"
    d = _refused_dir(tmp_path)
    argv = [sys.executable, str(script), "retire", "--memories-dir", str(d)]

    refused = subprocess.run(argv, capture_output=True, text=True)
    assert refused.returncode == 0, refused.stderr
    assert "USER.md: refused, 1 orphan row(s) undispositioned (#2415) — " \
           "disposition first, or --force" in refused.stdout, refused.stdout
    assert not (d / "reviews").exists(), "the refusal over the pipe moved nothing either"

    forced = subprocess.run(argv + ["--force"], capture_output=True, text=True)
    assert forced.returncode == 0, forced.stderr
    assert "USER.md: --force override: 1 orphan row(s) archived undispositioned " \
           "(#2415)" in forced.stdout, forced.stdout
    assert (d / "reviews" / "user-md-ledger-archive.md").is_file()


def test_the_guard_reads_the_orphan_count_and_never_the_byte_count(tmp_path, capsys):
    """The acceptance says the refusal keys off the orphan count ALONE, and the pair
    that proves it is one ledger with an orphan under §5's 24,576 B run trigger and
    one with no orphan past it. If a size ever joins the condition, one half of this
    node stops refusing or the other starts, and the node says which."""
    small = _refused_dir(tmp_path / "small")
    assert len((small / "memory" / "user-md-ledger.md").read_bytes()) < 24_576
    assert ml.main(["retire", "--memories-dir", str(small)]) == 0
    out = capsys.readouterr().out
    assert "USER.md: refused, 1 orphan row(s) undispositioned (#2415)" in out, out

    anchors = [ml.anchor_of(e) for e in ml.loaded_entries(USER)]
    fat = _dir(tmp_path / "fat",
               ledger="# topics/user-md-ledger\n\n" + _row(anchors[0])
                      + "padding note that is not a row\n" * 1200)
    lpath = fat / "memory" / "user-md-ledger.md"
    assert len(lpath.read_bytes()) > 24_576, "past §5's run trigger, deliberately"
    assert ml.status(fat)["USER.md"]["orphan_rows"] == []
    assert ml.main(["retire", "--memories-dir", str(fat)]) == 0
    out = capsys.readouterr().out
    assert "USER.md: 0 row(s) archived, 1 kept (line still loaded)" in out, out
    assert "refused" not in out, "a big ledger with nothing to refuse is not refused"


# ── #2425 — the archive is a vault file, and the vault-wide OKF gate scans it ──
#
# `lloyd/reviews/` is not excluded from `scripts/vault/validate_okf.py`: its
# `EXCLUDE_PATHS` is `("backlog/data/", "lloyd/memory/", "plans/")`. The archive
# this step writes therefore needs the `---` block every sibling in that directory
# carries, and until #2425 the writer emitted only a `# <stem> — retired rows`
# heading. The copy #2415's curator hand-wrote in that shape is what held the
# whole-vault gate red (`scanned 6945 concept files / VIOLATIONS : 1`), which is
# the state in which an unrelated fresh violation is unreadable.
#
# The seam is two processes: `retire` writes bytes into the vault tree, and a
# separate `python -m scripts.vault.validate_okf` run — weekly, and on every
# promotion — reads them. `_run_okf` crosses it by invoking the gate's own
# `main()` over a fixture tree, so the writer is graded by the reader's real
# detectors (offset-0 `STRICT_FM_RE`, the YAML parse, the non-empty `type`, the
# stranded-body scan) rather than by a copy of any of them.


def _run_okf(monkeypatch, capsys, root: Path, only_dir: str) -> tuple[int, str]:
    """The real OKF gate over `root`/`only_dir`, as the weekly job runs it."""
    from scripts.vault import validate_okf

    monkeypatch.setattr(sys, "argv", ["validate_okf", "--root", str(root),
                                      "--dir", only_dir])
    rc = validate_okf.main()
    return rc, capsys.readouterr().out


def test_a_newly_created_archive_passes_the_real_okf_gate(tmp_path, monkeypatch,
                                                          capsys):
    """Clause 2, creation edge: the archive `retire` creates is accepted by the
    gate that flagged the unfenced one, and the same gate with the block stripped
    from those very bytes refuses them — so the passing half is a graded file, not
    a scan that found nothing to scan."""
    import yaml

    from scripts.vault import validate_okf

    d, _ = _retire_dir(tmp_path)
    assert ml.main(["retire", "--memories-dir", str(d), "--force"]) == 0
    archive = d / "reviews" / "user-md-ledger-archive.md"
    text = archive.read_text(encoding="utf-8")

    rc, out = _run_okf(monkeypatch, capsys, d, "reviews")
    assert rc == 0 and "VIOLATIONS : 0" in out and "scanned 1 concept file" in out, out

    m = validate_okf.STRICT_FM_RE.match(text)
    assert m, f"the created file must open with the gate's fence, got: {text[:80]!r}"
    fm = yaml.safe_load(m.group(1))
    assert fm["type"] == ml.ARCHIVE_TYPE, fm
    # The gate only WARNS on an off-set type, so the test is the only thing that
    # would catch `ARCHIVE_TYPE` being changed to something outside the taxonomy.
    assert ml.ARCHIVE_TYPE in validate_okf.KNOWN_TYPES, "type must be in the taxonomy"
    assert fm["segment"] == "lloyd", "the segment memories_dir itself declares"
    assert "retired-rows" in fm["tags"], fm
    assert isinstance(fm["timestamp"], str), "quoted, or PyYAML resolves a date object"
    assert "# user-md-ledger — retired rows" in text[m.end():], "title follows the fence"
    assert validate_okf.find_stranded_frontmatter(text) == [], "no block stranded in the body"

    # Control: the bytes minus the block are exactly what the writer used to emit,
    # and what this gate exists to catch.
    archive.write_text(text[text.index("\n---\n") + len("\n---\n"):], encoding="utf-8")
    rc, out = _run_okf(monkeypatch, capsys, d, "reviews")
    assert rc == 1, "the unfenced shape must still be refused, or the pass above proves nothing"
    assert "user-md-ledger-archive.md: no parseable frontmatter block" in out, out


def test_appending_to_an_existing_archive_writes_no_second_header(tmp_path, monkeypatch,
                                                                  capsys):
    """Clause 2, append edge: the header belongs to creation only. A second
    `retire` that really moves a row appends under the block that is already
    there, so the file still passes the gate — whose own `find_stranded_frontmatter`
    is the detector that files a second `---` block in the body as a violation."""
    from scripts.vault import validate_okf

    d, anchors = _retire_dir(tmp_path)
    ml.retire(d, force=True)
    archive = d / "reviews" / "user-md-ledger-archive.md"
    first = archive.read_text(encoding="utf-8")

    # Make a second row an orphan by taking its line out of the loaded file, then
    # run the step again — this time the archive already exists.
    loaded = d / "USER.md"
    loaded.write_text("".join(ln for ln in loaded.read_text(encoding="utf-8")
                             .splitlines(True) if anchors[0][:20] not in ln),
                      encoding="utf-8")
    rep = ml.retire(d, force=True)

    assert rep["USER.md"]["moved"], "the second run must actually move a row"
    text = archive.read_text(encoding="utf-8")
    assert text.startswith(first), "the first run's bytes are a prefix, header included"
    assert len(re.findall(r"(?m)^## Retired \d{4}-\d{2}-\d{2}$", text)) == 2, (
        "and the append still produced its own dated section: the two runs are "
        "separate folds, not one duplicated header")
    assert validate_okf.find_stranded_frontmatter(text) == [], "no second fence in the body"
    rc, out = _run_okf(monkeypatch, capsys, d, "reviews")
    assert rc == 0 and "VIOLATIONS : 0" in out, out


def test_the_curation_skill_tells_a_run_to_fence_an_archive_it_creates():
    """Clause 3: the step that hand-creates a `lloyd/reviews/` archive now carries
    the fence rule in §3 itself — the route that produced the unfenced #2415 file
    is closed by instruction, not by a back-fill after the gate flags it. The vault
    is a live tree, read here the way `_skill_row_templates` already reads it."""
    text = SKILL.read_text(encoding="utf-8")
    parts = text.split("## 3. Archive", 1)
    assert len(parts) == 2, "the §3 heading is the anchor this node reads"
    rule = parts[1].split("## 4.", 1)[0]

    m = re.search(r"A file you \*create\* under `lloyd/reviews/`[^\n]*", rule)
    assert m, "§3 must state the rule for a file the run CREATES, not only for appends"
    assert f"type: {ml.ARCHIVE_TYPE}" in m.group(0), "the prose names the key the writer emits"
    assert "segment: lloyd" in m.group(0), m.group(0)
    assert "`---`" in rule, "and names the fence itself"
    assert "validate_okf" in rule, "naming the gate that scans the directory"
    assert "back-fill" in rule, "fence at creation, never repair after the gate flags"


@pytest.mark.live_vault
def test_the_landed_memory_ledger_archive_is_fenced_on_the_live_vault():
    """Clause 1's reporting pin: the file #2415 wrote unfenced (vault `972e265e`,
    back-filled by vault `5c6793be`) opens with the block on the tree the gate
    actually scans. Marked `live_vault` because no round controls `~/obsidian`
    (pytest.ini), and pinned to the ONE file this item back-filled — not the
    whole-vault count — so another author's offender can never fail this node.
    The whole-vault `VIOLATIONS : 0` at rc=0 is asserted by the promotion route
    that owns that tree, which is why it is the item's post-landing owed check."""
    import yaml

    from scripts.vault import validate_okf

    target = Path.home() / "obsidian" / "lloyd/reviews/memory-md-ledger-archive.md"
    assert target.is_file(), f"{target} is not on the live vault"
    text = target.read_text(encoding="utf-8")

    m = validate_okf.STRICT_FM_RE.match(text)
    assert m, f"the live archive opens with: {text[:60]!r}"
    fm = yaml.safe_load(m.group(1))
    assert fm["type"] in validate_okf.KNOWN_TYPES and fm["segment"] == "lloyd", fm
    assert text.startswith("---\ntype: note\nsegment: lloyd\n"), "the siblings' key order"
    assert "# memory-md-ledger — retired rows" in text[m.end():], "title follows the fence"


# ── #3629: the line names the bound the write guard enforces on THAT file ──────
#
# `status` printed `tight limit NNNN` and `-> CURATE` for both loaded files, and the
# nightly chain read that pairing as "growth past this number is being refused" — which
# is what `signals-latest.md`'s Explicit #3 published as a premise on 2026-10-31. For
# `USER.md` it is false: `app/memory_ceiling.py` gates every tight bound behind
# `INDEX_MEMORY_FILE`, so that file's only refusal is the ceiling one, and its CURATE
# (trigger 12,083 B) has been lit continuously since the file first crossed it — the
# vault's own history byte-counts it at 16,178 B on 2026-10-08. So the marker carries no
# bits for `USER.md` and the instrument has to add information to the line. Re-tuning is
# not on the table: #1895's rule is that the trigger only ever widens who is asked, and
# `test_the_marker_only_widens_and_never_silences` is the pin. This section keeps it.


def _user_dir_at(tmp_path, user_bytes: int) -> Path:
    """A memories dir whose `USER.md` is exactly `user_bytes`.

    `USER` plus a padding line, the construction
    `test_the_marker_only_widens_and_never_silences` already uses: the pad is not a
    bullet, so the entry count stays 3 and only the byte figure moves.
    """
    return _dir(tmp_path, user=USER + "x" * (user_bytes - len(USER.encode("utf-8"))))


def test_the_status_line_names_the_bound_that_bites_on_that_file(capsys, tmp_path):
    """Clause 1: each line prints the bound `memory_write_error` enforces for it.

    Both fixtures sit in the band where the two instruments disagree, so the label is
    the only information that separates them: `USER.md` at 13,600 B is 493 B over its
    13,107 B tight limit and 2,784 B short of its 16,384 B ceiling, while `MEMORY.md` at
    19,918 B is 562 B short of its own 20,480 B limit. `status` prints CURATE for both
    off identical arithmetic; only `MEMORY.md` has a writer that is refused for crossing
    the number printed beside its marker.
    """
    d = _memories_with(tmp_path, 19_918)
    (d / "USER.md").write_text(USER + "x" * (13_600 - len(USER.encode("utf-8"))),
                               encoding="utf-8")
    assert ml.main(["status", "--memories-dir", str(d)]) == 0
    got = {ln.split(":")[0]: ln
           for ln in capsys.readouterr().out.splitlines()
           if ln.startswith(("USER.md:", "MEMORY.md:"))}
    user, mem = got["USER.md"], got["MEMORY.md"]

    assert user.startswith("USER.md: 13600 / 16384 B"), user
    assert "tight limit 13107 not enforced" in user, user
    assert "16384 B ceiling" in user, user
    assert user.endswith("-> CURATE"), user

    assert mem.startswith("MEMORY.md: 19918 / 25600 B"), mem
    assert "tight limit 20480 enforced on growth" in mem, mem
    assert "not enforced" not in mem, mem
    assert mem.endswith("-> CURATE"), mem


def test_the_bound_the_line_names_is_the_one_the_write_guard_refuses(tmp_path, monkeypatch):
    """The seam #3629 is about, crossed rather than asserted from a constant.

    `status()` takes the scope from `app.memory_ceiling.index_bounds_apply` — the same
    predicate `memory_write_error` branches on — so a report cannot call a bound enforced
    that the guard does not apply. And the guard is asked the same question here: a
    `USER.md` growth write across its 13,107 B tight limit is ADMITTED (the item's probe,
    reproduced), while the same file grown past its 16,384 B ceiling is refused by the
    ceiling text alone. "Alone" is the second half of the clause: the tight-limit
    sentence must not appear in a `USER.md` refusal at all, because its advice — "Do not
    trim or shorten another entry" — is the opposite of the ceiling refusal's.
    """
    from app import memory_ceiling as ceiling

    d = _user_dir_at(tmp_path, 13_600)
    monkeypatch.setattr(ceiling, "MEMORIES_DIR", d)
    rep = ml.status(d)["USER.md"]
    assert rep["tight_enforced"] is False, rep
    assert rep["enforced_write_bound"] == "ceiling 16384", rep
    assert ceiling.index_bounds_apply("USER.md") is False
    assert ceiling.index_bounds_apply("MEMORY.md") is True

    user = (d / "USER.md").read_text(encoding="utf-8")
    grown = user + "- [user] " + "u" * 400 + "\n"
    assert ceiling.tight_limit("USER.md") < len(grown.encode()) \
        < ceiling.memory_ceiling("USER.md"), len(grown.encode())
    assert ceiling.memory_write_error(d / "USER.md", grown) is None, (
        "the line prints USER.md's tight limit as unenforced, and the guard refused a "
        "growth write across it: instrument and guard disagree about the same write")

    over = grown + "- [user] " + "z" * (16_384 - len(grown.encode()) + 40) + "\n"
    msg = ceiling.memory_write_error(d / "USER.md", over)
    assert msg is not None and "ceiling" in msg, msg
    assert "tight limit" not in msg, msg


def test_user_md_curate_trigger_is_untouched_on_both_sides_of_its_threshold(tmp_path):
    """Clause 2: this round adds a label and moves no threshold.

    `USER.md` at `tight_limit("USER.md") - HEADROOM_BYTES` = 12,083 B prints no marker
    and one byte more prints it, so the trigger is still #1895's arithmetic on the tight
    limit and not on the ceiling. Whether §2a-ter should keep opening on a marker that
    has been lit since 2026-10-08 is the ruling this round is forbidden to make — it is
    owed to the owed-check job, and a clause here would be a threshold move wearing a
    label.
    """
    threshold = ml.tight_limit("USER.md") - ml.HEADROOM_BYTES
    assert threshold == 12_083, (
        "the trigger moved, so the two assertions below grade the wrong arm")
    off = ml.status(_user_dir_at(tmp_path / "off", threshold))["USER.md"]
    on = ml.status(_user_dir_at(tmp_path / "on", threshold + 1))["USER.md"]
    assert off["curate"] is False, off
    assert on["curate"] is True, on
    assert off["tight_enforced"] is False and on["tight_enforced"] is False


# ── #3674 — a row is its whole bullet, and `checked:` is read across it ──────
#
# `ledger_rows` matched `_ROW` line by line and then searched `_CHECKED` inside
# `m.group("rest")` — only the text sitting on the ANCHOR line after the first
# `|`. The other shape these ledgers actually hold, `- anchor: …` followed by
# indented `why:` / `origin:` / `retire_when:` / `check:` / `checked:` lines,
# therefore parsed to `{"checked": None}` even when the row carried a dated stamp
# two lines below its anchor. 4 of MEMORY.md's 87 rows are that shape
# (`lloyd/memory/memory-md-ledger.md:78`, `:84`, `:99`, `:104`, measured
# 2026-11-01), and their stamps sit at `:83`, `:89`, `:109` — plus one row that
# genuinely has none. Because `status` ranks staleness with
# `key=lambda r: r["checked"] or ""`, `None` sorted FIRST, so all four headed
# `stalest_checked` ahead of rows dated 2026-09-11 and older, and the curator
# spent its pruning pass (#47 §4) on the rows checked most recently. A second
# failure rode along: `_CHECKED` could not match a date opened by a code-span
# backtick, which is how both 2026-11-01 rows write their stamp.

_MULTI_TAIL = ("  why: the line keeps a class rule reachable from the loaded index\n"
               "  origin: 2026-10-25 nightly knowledge write #39, Step 2.5.\n"
               "  retire_when: dream-consolidation folds the pointer elsewhere.\n"
               "  check: `test -f lloyd/memory/a-truncated-listing-is-not-an-inventory.md`\n")


def _multi_row(anchor: str, checked: str | None = "2026-10-25 (row written at creation)") -> str:
    """One row in the SECOND shape the live ledgers hold: the anchor alone on its
    bullet, every later field on its own INDENTED line beneath it — byte-for-byte
    the shape of `lloyd/memory/memory-md-ledger.md:78-83` and `:84-89`. `checked`
    is appended verbatim after the `checked:` key, so a caller can wrap it in a
    code span the way the 2026-11-01 rows do, or pass None to write the row the
    item measured as having no stamp at all (`:99-103`)."""
    head = f"- anchor: {anchor}\n" + _MULTI_TAIL
    return head if checked is None else head + f"  checked: {checked}\n"


def test_a_checked_on_an_indented_continuation_line_parses_the_single_line_date():
    """Clause 1: the two shapes of one row report one date. Before the fix the
    multi-line arm parsed `checked: None`, because `_CHECKED` was searched only in
    the anchor line's `rest` — and this row's `rest` is nothing at all."""
    anchor = ml.anchor_of(CLEAN)
    single = ml.ledger_rows(_row(anchor, checked="2026-10-25 (row written at creation)"))
    multi = ml.ledger_rows(_multi_row(anchor, "2026-10-25 (row written at creation)"))
    assert len(single) == 1 and len(multi) == 1, (single, multi)
    assert single[0]["checked"] == "2026-10-25", single
    assert multi == single, (multi, single)


def test_a_code_span_wrapped_checked_stamp_parses_to_its_date():
    """Clause 2: `checked: `2026-11-01 12:49Z PASS (1) — …`` is a stamp, not an
    absence. Both 2026-11-01 rows in `memory-md-ledger.md` write it that way
    (`:109`, `:110`), so a parse that reached the continuation line but stopped at
    the backtick would still leave one of them heading `stalest_checked`."""
    anchor = ml.anchor_of(CLEAN)
    wrapped = ml.ledger_rows(
        _multi_row(anchor, "`2026-11-01 12:49Z PASS (1) — measured on the working tree`"))
    assert wrapped == [{"anchor": anchor, "checked": "2026-11-01"}], wrapped
    # The unwrapped spelling of the same row reads identically — the backtick is
    # decoration on the value, not a second grammar.
    assert ml.ledger_rows(_multi_row(anchor, "2026-11-01 12:49Z PASS (1)")) == wrapped
    # And the same holds inside the pipe-separated shape.
    assert ml.ledger_rows(
        _row(anchor, checked="`2026-11-01 12:49Z PASS (1)`")) == wrapped


def test_a_multi_line_row_with_no_checked_in_its_bullet_parses_to_none():
    """Clause 3: the bullet ends at the next `- `, so a row never inherits its
    successor's stamp. The fixture is the live adjacency — `:99-103`, which has no
    stamp of its own, followed by `:104-110`, whose SECOND `checked:` line is the
    `MASKED_BY_LAST_COMMAND` witness that belongs to the first row. A reader that
    ran past the next bullet would have made row one look checked on 2026-11-01
    and left row two holding a witness it never ran."""
    stranded = ml.anchor_of("- **A pipeline inside an `if` reads only the LAST "
                            "command** — the shape that hid a red suite.")
    holder = ml.anchor_of("- **A `vault_land` can be beaten to the commit** — read git.")
    text = (_multi_row(stranded, None)
            + _multi_row(holder, "2026-11-01 12:49Z PASS (1) — this row's own stamp")
            + "  checked: `2026-11-01T12:36:29Z — prints MASKED_BY_LAST_COMMAND`\n")
    rows = ml.ledger_rows(text)
    assert len(rows) == 2, rows
    assert rows[0] == {"anchor": stranded, "checked": None}, rows[0]
    assert rows[1] == {"anchor": holder, "checked": "2026-11-01"}, rows[1]


def test_a_row_stamped_2026_11_01_never_heads_stalest_checked_over_one_stamped_2026_09_11(tmp_path):
    """Clause 4, across the boundary the curator and this item's own check cross:
    the script run as a program and `status --json` piped into a JSON reader, not
    `ml.status` called inside the interpreter that holds the code under test.

    The ledger holds one row of each shape for two loaded lines: the multi-line
    one stamped 2026-11-01 in a code span, the single-line one stamped 2026-09-11.
    Before #3674 the ordered pair came out reversed — the fresh row led, because
    its date was invisible to the parser and `None` sorts first — which is exactly
    the reading dream-consolidation #47 §4 spends its pruning pass on."""
    fresh = ml.anchor_of(CLEAN)
    stale = ml.anchor_of("- **Two daily-note paths** — per-day session notes are FLAT.")
    ledger = (_multi_row(fresh, "`2026-11-01 12:49Z PASS (1) — re-ran this pass`")
              + _row(stale, checked="2026-09-11"))
    d = _dir(tmp_path, ledger=ledger)

    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "memory" / "memory_ledger.py"),
                           "status", "--memories-dir", str(d), "--json"],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    rep = json.loads(proc.stdout)["USER.md"]
    # Two rows, both joining a loaded line (`stalest_checked` only lists rows whose
    # anchor is live, so its holding both names is what says so), in date order.
    assert rep["rows"] == 2 and rep["orphan_rows"] == [], rep
    assert rep["stalest_checked"] == [stale, fresh], rep["stalest_checked"]


# ---------------------------------------------------------------------------
# #4775 — THE LEDGER'S OWN ROOM IS MEASURED, AND IT WARNED BEFORE THE REFUSAL.
#
# On 2026-12-05 `memory-md-ledger.md` sat at 102,305 B with 95 B left of its derived bound
# (`LEDGER_MULTIPLIER` was 4 x MEMORY.md's 25,600 B then, #2212): 95 B of headroom against a
# mean row of ~1,003 B, so the next row write was refused then. Nothing said so.
# `status` derived every figure from the LOADED file
# (`memory_ceiling(name)` / `tight_limit(name)`, scripts/memory/memory_ledger.py:240-266)
# and opened the ledger only for `ledger_rows()`, so its report ended with
# `MEMORY.md: 19319 / 25600 B … 102 ledger rows` and exit 0; and `memory_write_warning`
# answers None for a topic path by design ("Topic files and every other path answer
# None"), so the #4121 headroom rung cannot cover a ledger either. The refusal, when it
# came, arrived as `topic_size_error` inside whatever job needed the write.
#
# The five nodes below are the five clauses: the line, the derived threshold, the
# wording of the marker, its advisory exit code, and its coverage of every ledger.
# ---------------------------------------------------------------------------

PAD_LINE = "prose that is not a row, added to spend bytes: " + "z" * 80


def _ledger_dir(tmp_path, sizes: dict[str, int | None]):
    """A vault-shaped dir with one row-set per ledger, each sized to `sizes[stem]` bytes.

    A size of None leaves the ledger file absent. Row lines are `ml._row`-shaped and
    prose padding (never matched by `ledger_rows`) makes up the rest, so a caller can ask
    for a file just under whatever `topic_ceiling` derives for that stem without writing
    the bound — or any other bound — into this file.
    """
    d = tmp_path / "lloyd"
    (d / "memory").mkdir(parents=True)
    (d / "USER.md").write_text(USER, encoding="utf-8")
    (d / "MEMORY.md").write_text(MEMORY_HEAD, encoding="utf-8")
    for stem, size in sizes.items():
        if size is None:
            continue
        text = "".join(_row(f"#fix {stem} row {i}") for i in range(4))
        pad = PAD_LINE + "\n"
        while len(text.encode()) + len(pad) < size:
            text += pad
        pad_len = size - len(text.encode())
        assert pad_len >= 0, f"{stem}: cannot build a {size} B ledger from 4 rows"
        (d / "memory" / f"{stem}.md").write_text(text + pad[:pad_len], encoding="utf-8")
    return d


def _ledger_lines(text: str, stem: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.startswith(f"{stem}:")]


def test_status_reports_each_ledger_size_bound_and_remaining_bytes(tmp_path):
    """Clause 1, both halves: the line carries three figures, and none is a literal.

    The figures are the ledger's own bytes, the bound `memory_ceiling.topic_ceiling`
    derives for that stem, and the bytes between them — asserted against the function
    rather than against a number, because #2212's whole point is that the bound is
    derived (the multiple x MEMORY.md's ceiling), and a test that hardcoded the product
    would go green
    while the script drifted off that derivation.

    The second half is the mechanical form of "no byte literal for the ledger bound
    written into the script": the file is parsed and every NUMERIC literal in its code is
    collected, then compared against every bound the derivation can produce for a live
    ledger, the flat topic ceiling it must not be measured against, and the retired
    24,576 B trigger. Literals and not prose, because the file's comments may name a
    retired figure precisely to explain why it is retired — a prose grep would fault the
    very sentence that keeps the number from coming back. The forbidden set is computed
    from the constants, so it cannot silently age.
    """
    from app import memory_ceiling as mc
    from app.prompt_surface import MEMORY_MD_CEILING_BYTES
    d = _ledger_dir(tmp_path, {"memory-md-ledger": 4_000, "user-md-ledger": 2_000})

    rep = ml.status(d)[ml.LEDGERS_KEY]
    assert [e["ledger"] for e in rep] == list(mc.MEMORY_LEDGERS), rep
    for entry in rep:
        want_bound = mc.topic_ceiling(entry["ledger"])
        on_disk = len((d / "memory" / f"{entry['ledger']}.md").read_bytes())
        assert entry["bytes"] == on_disk, entry
        assert entry["bound"] == want_bound, entry
        assert entry["headroom"] == want_bound - on_disk, entry

    src = ast.parse((ROOT / "scripts" / "memory" / "memory_ledger.py").read_text())
    literals = {node.value for node in ast.walk(src)
                if isinstance(node, ast.Constant) and isinstance(node.value, int)
                and not isinstance(node.value, bool)}
    forbidden = {mc.TOPIC_FILE_CEILING_BYTES, 24_576, MEMORY_MD_CEILING_BYTES,
                 mc.LEDGER_MULTIPLIER * MEMORY_MD_CEILING_BYTES}
    forbidden |= {mc.topic_ceiling(stem) for stem in mc.MEMORY_LEDGERS}
    clash = sorted(literals & forbidden)
    assert not clash, (
        f"{clash} is written into memory_ledger.py as a numeric literal; a ledger's bound "
        "must come from `topic_ceiling(stem)`, which derives it as LEDGER_MULTIPLIER x "
        "MEMORY.md's ceiling — the flat TOPIC_FILE_CEILING_BYTES reads 3x too small for a "
        "ledger, and 24,576 is 24% of today's derived bound (#2212)")


def test_the_marker_fires_under_one_row_of_headroom_and_not_above(tmp_path, capsys):
    """Clause 2: the threshold is that ledger's OWN mean row size, both edges.

    Tight edge: a ledger with 4 rows and only 10 B of headroom against its derived
    bound. Its mean row is bound-scale, 10 B is under it, and the marker must fire —
    this is exactly the live `memory-md-ledger` shape (95 B free, ~1,003 B per row).

    Loose edge: the same bound, a small file, thousands of bytes free, no marker. One
    bound and one fixture helper for both, so the only variable is the headroom.

    The threshold is asserted as arithmetic against the published figures rather than
    against a constant, and the same run is checked in the printed report, because the
    item's complaint is about what a reader SEES, not about a dict field.
    """
    from app import memory_ceiling as mc
    bound = mc.topic_ceiling("memory-md-ledger")
    tight = _ledger_dir(tmp_path / "t", {"memory-md-ledger": bound - 10,
                                         "user-md-ledger": 2_000})
    rep = ml.status(tight)[ml.LEDGERS_KEY]
    near, roomy = rep[0], rep[1]
    assert near["headroom"] == 10 and near["rows"] == 4, near
    assert near["mean_row"] == round(near["bytes"] / near["rows"]), near
    assert near["tight"] is True, near
    assert roomy["headroom"] > roomy["mean_row"], roomy
    assert roomy["tight"] is False, roomy

    capsys.readouterr()
    assert ml.main(["status", "--memories-dir", str(tight)]) == 0
    printed = capsys.readouterr().out
    near_line = _ledger_lines(printed, "memory-md-ledger")
    assert len(near_line) == 1 and ml.LEDGER_MARKER in near_line[0], printed
    roomy_line = _ledger_lines(printed, "user-md-ledger")
    assert len(roomy_line) == 1 and ml.LEDGER_MARKER not in roomy_line[0], printed


def test_the_marker_text_names_the_route_and_the_refusal_and_never_a_split(tmp_path,
                                                                           capsys):
    """Clause 3: the marker points only at the actuator that exists.

    `memory_ceiling`'s own refusal message forbids splitting a live ledger, because
    `status()` reads exactly one ledger per loaded file — rows in a second live file
    would be invisible to `orphan rows` and `curate:` while both kept asking for them.
    So the marker must name retirement (rows whose loaded index line is gone, and the
    curator's `retire_when:` ruling) and the refusal it predicts, and must never tell
    the reader to split the file or open another one. Both the wording and the printed
    line are graded, and the forbidden wording is searched as stems ("split", "second",
    "another", "new") so a paraphrase cannot slip past a whole-phrase check.
    """
    from app import memory_ceiling as mc
    bound = mc.topic_ceiling("memory-md-ledger")
    d = _ledger_dir(tmp_path, {"memory-md-ledger": bound - 10, "user-md-ledger": 2_000})
    capsys.readouterr()
    assert ml.main(["status", "--memories-dir", str(d)]) == 0
    out = capsys.readouterr().out

    assert "retire" in ml.LEDGER_MARKER_WHY.lower(), ml.LEDGER_MARKER_WHY
    assert "index line is gone" in ml.LEDGER_MARKER_WHY, ml.LEDGER_MARKER_WHY
    assert "refus" in ml.LEDGER_MARKER_WHY.lower(), ml.LEDGER_MARKER_WHY
    lines = _ledger_lines(out, "memory-md-ledger")
    assert len(lines) == 1, out
    assert ml.LEDGER_MARKER in lines[0], lines
    why = [ln for ln in out.splitlines() if "memory-md-ledger" in ln
           and "retire" in ln.lower() and "index line" in ln]
    assert why, out
    for bad in ("split", "second", "another", "new ", "copy", "move the ledger"):
        assert bad not in (ml.LEDGER_MARKER_WHY.lower() + " " + " ".join(why).lower()), (
            f"the marker says `{bad}`, and that route does not exist: splitting a live "
            "ledger or opening a second one hides its rows from this very report")


# ── #5221: the fired hint must state what `retire` would actually do ──────────────
#
# `LEDGER_MARKER_WHY` used to be one constant printed verbatim, and it ended in an
# order the named command cannot carry out: `retire` moves (or refuses) exactly the
# orphan set `status` publishes, so the hint sent a starved writer to a route that
# archives nothing in either state. These nodes pin the hint to `status`'s own figures.

#: The imperative the fired hint must never print again, byte for byte — an unfired
#: command named as the way to free bytes. Checked as a substring of the printed line.
RETIRE_IMPERATIVE = "free it with `memory_ledger.py retire`"


def _hint_lines(text: str, stem: str) -> list[str]:
    """The hint line(s) printed UNDER a ledger line, which are indented `<stem>:`.

    `_ledger_lines` selects the measurement line (`<stem>: … B …`) and deliberately not
    the hint under it, so a node that means to grade the hint needs this selector — and
    needs it not to swallow the measurement line, which is what would let a marker-only
    change pass a hint-only clause.
    """
    return [ln for ln in text.splitlines() if ln.startswith(f"  {stem}:")]


def _ledger_dir_no_orphans(tmp_path, rows: int = 6, free: int = 10):
    """A firing `memory-md-ledger` where every row covers a line that is STILL loaded.

    This is #5221's zero-eligibility state and the ordinary state of a register whose
    index has not been edited since its rows were written: 0 of `rows` rows are
    eligible, `retire --dry-run` answers `0 row(s) would archive`, and the marker is
    firing anyway because the ledger's own bytes are near its derived bound. The rows
    are built from `anchor_of` over the bullets actually written to `MEMORY.md`, so the
    emptiness of `orphan_rows` is measured, not asserted by construction-by-luck.
    """
    from app import memory_ceiling as mc
    bound = mc.topic_ceiling("memory-md-ledger")
    d = tmp_path / "lloyd"
    (d / "memory").mkdir(parents=True)
    bullets = "".join(f"- [project] loaded line {i} has a row that still covers it\n"
                      for i in range(1, rows + 1))
    (d / "USER.md").write_text(USER, encoding="utf-8")
    (d / "MEMORY.md").write_text(MEMORY_HEAD + bullets, encoding="utf-8")
    text = "".join(_row(ml.anchor_of(ln)) for ln in bullets.splitlines())
    pad = PAD_LINE + "\n"
    while len(text.encode()) + len(pad) < bound - free:
        text += pad
    (d / "memory" / "memory-md-ledger.md").write_text(
        text + PAD_LINE[:bound - free - len(text.encode())], encoding="utf-8")
    return d


def test_the_fired_hint_carries_the_eligibility_figure_status_measured(tmp_path,
                                                                       capsys):
    """Clause 1: the hint line states `<n> of <rows> rows` from the report in hand.

    Two ledgers, both firing, on the same assertion: one whose every row is an orphan
    (90 rows in the fixture, all of them orphans because the fixture writes rows whose
    anchors no bullet carries) and one with no orphan at all. `n` and `rows` are read
    out of `status`'s own report and not written into this node, so a hint that printed
    a fixed number, or counted rows where it should count orphans, is red here.
    """
    from app import memory_ceiling as mc
    bound = mc.topic_ceiling("memory-md-ledger")
    fired = _ledger_dir_rows(tmp_path / "orphan",
                             {"memory-md-ledger": (bound - _ratio_rung(bound) + 1, 90),
                              "user-md-ledger": (2_000, 0)})
    clean = _ledger_dir_no_orphans(tmp_path / "clean")
    for d, want_eligible in ((fired, True), (clean, False)):
        rep = ml.status(d)
        entry = [e for e in rep[ml.LEDGERS_KEY]
                 if e["ledger"] == "memory-md-ledger"][0]
        assert entry["tight"] is True, entry
        n = len(rep[entry["loaded_file"]]["orphan_rows"])
        assert (n > 0) is want_eligible, (n, rep[entry["loaded_file"]]["orphan_rows"])
        capsys.readouterr()
        assert ml.main(["status", "--memories-dir", str(d)]) == 0
        hint = _hint_lines(capsys.readouterr().out, "memory-md-ledger")
        assert len(hint) == 1, hint
        assert f"{n} of {entry['rows']} rows" in hint[0], (hint[0], n, entry["rows"])


def test_the_hint_with_no_eligible_row_drops_the_retire_imperative(tmp_path, capsys):
    """Clause 2: at zero eligibility the hint names the curator, not `retire`.

    The live `memory-md-ledger` sits in exactly this state: `retire --dry-run` answers
    `0 row(s) would archive, 107 kept (line still loaded)` while the hint told the
    writer to run it. The node therefore asserts the imperative is GONE from the fired
    line — not merely softened — and that the route which can free a byte, the curator
    pass that rules each row's `retire_when:`, is the one named.
    """
    d = _ledger_dir_no_orphans(tmp_path)
    assert len(ml.status(d)["MEMORY.md"]["orphan_rows"]) == 0
    capsys.readouterr()
    assert ml.main(["status", "--memories-dir", str(d)]) == 0
    hint = " ".join(_hint_lines(capsys.readouterr().out, "memory-md-ledger"))
    assert RETIRE_IMPERATIVE not in hint, hint
    assert "curator" in hint and "retire_when:" in hint, hint
    assert "0 of 6 rows" in hint, hint


def test_the_hint_with_eligible_rows_says_2415_withholds_them(tmp_path, capsys):
    """Clause 3: at non-zero eligibility the hint says the rows are withheld.

    The other arm is no better: `retire` refuses the WHOLE ledger when an undispositioned
    orphan exists, so `N row(s) eligible, go run retire` would be the same lie wearing a
    count. The fired line must therefore say those rows are withheld until each is
    dispositioned, cite #2415, and still not print the imperative.
    """
    from app import memory_ceiling as mc
    bound = mc.topic_ceiling("memory-md-ledger")
    d = _ledger_dir_rows(tmp_path, {"memory-md-ledger": (bound - _ratio_rung(bound) + 1, 90),
                                    "user-md-ledger": (2_000, 0)})
    n = len(ml.status(d)["MEMORY.md"]["orphan_rows"])
    assert n == 90, n
    capsys.readouterr()
    assert ml.main(["status", "--memories-dir", str(d)]) == 0
    hint = " ".join(_hint_lines(capsys.readouterr().out, "memory-md-ledger"))
    assert RETIRE_IMPERATIVE not in hint, hint
    assert "withheld" in hint and "#2415" in hint and "disposition" in hint, hint
    assert f"{n} of 90 rows" in hint, hint
    assert "curator" in hint and "retire_when:" in hint, hint


def test_printing_status_never_calls_retire(tmp_path, monkeypatch, capsys):
    """Clause 4: the figure comes from the report, so `status` cannot recurse.

    `retire` calls `status` to get its orphan count, so a hint that asked `retire` what
    it would do would be unbounded — the trap the item's first implementation option
    offers. The stub below turns that recursion from a design argument into a failure a
    run can see: printing the report must still exit 0 and still print both the marker
    and the counted hint while `retire` raises the moment it is entered.
    """
    def _boom(*a, **k):
        raise AssertionError("status must not call retire to word its own hint")

    monkeypatch.setattr(ml, "retire", _boom)
    from app import memory_ceiling as mc
    bound = mc.topic_ceiling("memory-md-ledger")
    d = _ledger_dir_rows(tmp_path, {"memory-md-ledger": (bound - _ratio_rung(bound) + 1, 90),
                                    "user-md-ledger": (2_000, 0)})
    capsys.readouterr()
    assert ml.main(["status", "--memories-dir", str(d)]) == 0
    out = capsys.readouterr().out
    assert ml.LEDGER_MARKER in out, out
    assert "90 of 90 rows" in " ".join(_hint_lines(out, "memory-md-ledger")), out


def test_the_hint_change_is_wording_only_and_retires_surface_is_untouched(tmp_path,
                                                                         capsys):
    """Clause 5: both arms stay inside the old wording ban, and `retire` is unchanged.

    Three things are graded together because the item asks for a wording change and
    nothing else. (a) Neither arm of the hint — read from `ledger_marker_why` at both
    counts, so the ban is not merely sampled on the live state — may name a split, a
    second live file, a copy or a move of a live ledger, which would hide rows from this
    very report; the stems are searched, not the phrases. (b) `retire`'s CLI still
    offers exactly the four flags it offered before, so no new surface crept in beside
    the hint. (c) `retire`'s rules still fire: an orphan ledger still gets the #2415
    refusal byte for byte, and a ledger with no orphan still moves nothing.
    """
    for hint in (ml.ledger_marker_why(0, 107), ml.ledger_marker_why(3, 107)):
        low = hint.lower()
        assert RETIRE_IMPERATIVE not in hint, hint
        for bad in ("split", "second", "another", "new ", "copy", "move the ledger"):
            assert bad not in low, (f"the hint says `{bad}`", hint)

    with pytest.raises(SystemExit) as stop:
        ml.main(["retire", "--help"])
    assert stop.value.code == 0
    # `-h`/`--help` is argparse's own, offered for every command; anything else in this
    # set would be a new route that the item did not ask for and §5 does not document.
    assert set(re.findall(r"--[a-z][a-z-]*",
                          capsys.readouterr().out)) == {"--memories-dir", "--dry-run",
                                                        "--json", "--force", "--help"}

    capsys.readouterr()
    assert ml.main(["retire", "--memories-dir", str(_refused_dir(tmp_path)),
                    "--dry-run"]) == 0
    assert "USER.md: refused, 1 orphan row(s) undispositioned (#2415) — " \
           "disposition first, or --force" in capsys.readouterr().out

    clean = _ledger_dir_no_orphans(tmp_path / "clean")
    moved = ml.retire(clean, dry_run=True)["MEMORY.md"]
    assert moved["moved"] == [] and moved["kept"] == 6, moved


def test_status_exits_zero_while_a_ledger_marker_is_firing(tmp_path, capsys):
    """Clause 4: the marker is advisory, like CURATE, and never a failure.

    `status` is run by the job that has to decide what to free — the knowledge-write
    step and the nightly curation pass — so a non-zero exit for a file whose size the
    reader can already see would stop the pass that could fix it. The exit is asserted
    with the marker demonstrably on stdout and in the data, and again from a real
    subprocess, since "exit 0" is a claim about the process, not about a return value.
    """
    from app import memory_ceiling as mc
    bound = mc.topic_ceiling("memory-md-ledger")
    d = _ledger_dir(tmp_path, {"memory-md-ledger": bound - 10, "user-md-ledger": 2_000})
    rep = ml.status(d)[ml.LEDGERS_KEY]
    assert any(e["tight"] for e in rep), rep
    capsys.readouterr()
    assert ml.main(["status", "--memories-dir", str(d)]) == 0
    assert ml.LEDGER_MARKER in capsys.readouterr().out

    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "memory"
                                               / "memory_ledger.py"),
                           "status", "--memories-dir", str(d)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert ml.LEDGER_MARKER in proc.stdout, proc.stdout


def test_every_ledger_in_the_map_gets_its_own_line_and_its_own_marker(tmp_path,
                                                                      capsys):
    """Clause 5: coverage is the whole map, not the one file that hurt first.

    Two states of the same map are graded. With only `memory-md-ledger` near its bound,
    that stem's line carries the marker and `user-md-ledger`'s line does not — a report
    that printed one ledger line for both, or moved the marker onto the wrong file,
    fails here. With BOTH near their bounds, each gets its own line and its own marker,
    which is what `user-md-ledger` needs before it hits its own (different, because
    differently derived) wall.

    The count is asserted against `memory_ceiling.MEMORY_LEDGERS` rather than the two
    names, so a third ledger joining the map owes this line no edit: it is measured and
    reported by the same loop. An absent ledger is reported as missing rather than as a
    0-byte file with all its bound free.
    """
    from app import memory_ceiling as mc
    assert len(ml.LEDGERS) == len(mc.MEMORY_LEDGERS), (
        "`memory_ledger.LEDGERS` and `memory_ceiling.MEMORY_LEDGERS` disagree about the "
        "map, so the loop below grades a different surface than the guard enforces")

    one = _ledger_dir(tmp_path / "one", {"memory-md-ledger":
                                         mc.topic_ceiling("memory-md-ledger") - 10,
                                         "user-md-ledger": 2_000})
    capsys.readouterr()
    assert ml.main(["status", "--memories-dir", str(one)]) == 0
    out = capsys.readouterr().out
    assert len(_ledger_lines(out, "memory-md-ledger")) == 1, out
    assert len(_ledger_lines(out, "user-md-ledger")) == 1, out
    assert any(ml.LEDGER_MARKER in ln for ln in _ledger_lines(out, "memory-md-ledger"))
    assert not any(ml.LEDGER_MARKER in ln for ln in _ledger_lines(out, "user-md-ledger"))

    both = _ledger_dir(tmp_path / "both",
                       {stem: mc.topic_ceiling(stem) - 10 for stem in mc.MEMORY_LEDGERS})
    rep = ml.status(both)[ml.LEDGERS_KEY]
    assert len(rep) == len(mc.MEMORY_LEDGERS), rep
    assert [e["tight"] for e in rep] == [True] * len(rep), rep
    capsys.readouterr()
    assert ml.main(["status", "--memories-dir", str(both)]) == 0
    out2 = capsys.readouterr().out
    for stem in mc.MEMORY_LEDGERS:
        assert any(ml.LEDGER_MARKER in ln for ln in _ledger_lines(out2, stem)), (
            f"{stem} is at its bound and printed no marker")
    assert out2.count(ml.LEDGER_MARKER) == len(mc.MEMORY_LEDGERS), out2

    absent = _ledger_dir(tmp_path / "absent", {"memory-md-ledger": 2_000,
                                               "user-md-ledger": None})
    missing = [e for e in ml.status(absent)[ml.LEDGERS_KEY] if e["missing"]]
    assert [e["ledger"] for e in missing] == ["user-md-ledger"], missing
    assert missing[0]["bytes"] is None and missing[0]["tight"] is False, missing


# ---------------------------------------------------------------------------
# #4871 — the marker fires at a RATIO of the bound, not at one mean row.
#
# #4775 shipped `tight = headroom < mean_row`, and on the live `memory-md-ledger` that
# mean row is small next to the bound the file is measured against: `status` printed
# `97876 B of its derived bound (headroom 4524 …), 98 rows, one row is ~999 B` with no
# marker at all, because 4,524 B of free space is five rows' worth of room. The vault's own git
# says what one row of notice buys: `lloyd/memory/memory-md-ledger.md` measured 96,816
# B at e7d8d8f41 (2026-11-25) and 101,894 B at f39224e4d (2026-11-26) — one night, five
# mean rows — and the file reached 102,349 B (51 B of headroom) at b6d6bdab1 before a
# curator pass freed it. So the warning arrived the same night the write guard began
# refusing, which is the gap #4871 closes.
#
# The shipped trigger is `headroom < max(mean_row, int(bound * (1 -
# HEADROOM_WARNING_TIGHTNESS)))`: the ratio leg buys the nights, the mean row survives
# as the floor for a ledger holding a few very large rows.
#
# `_ledger_dir` cannot grade the ratio legs, so the nodes below use `_ledger_dir_rows`.
# That helper writes exactly four rows per ledger and pads the rest with prose, which
# makes its mean row bound-scale — ~23,000 B, some twenty times the live figure — and
# an inflated floor swallows any rung below it: the fixture meant to prove the marker
# HOLDS ITS PEACE at a comfortable headroom fires anyway, on the floor's account. Same
# defect the landed round's own review advisory named against `:1181`, whose both edges
# sat far from the boundary it claimed to walk.
# ---------------------------------------------------------------------------

def _ledger_dir_rows(tmp_path, sizes: dict[str, tuple[int, int]]):
    """`_ledger_dir` with the ROW COUNT — and so the mean row — under the caller's control.

    `sizes` maps a ledger stem to `(total bytes, row count)`; prose padding still makes
    up the difference, so no bound or rung is written into this file as a size the
    helper has to remember. A caller asking for ~90 rows in a ~90 KB file gets the live
    ~1,000 B mean row, and then headroom is the only variable a verdict turns on.
    """
    d = tmp_path / "lloyd"
    (d / "memory").mkdir(parents=True)
    (d / "USER.md").write_text(USER, encoding="utf-8")
    (d / "MEMORY.md").write_text(MEMORY_HEAD, encoding="utf-8")
    for stem, (size, rows) in sizes.items():
        text = "".join(_row(f"#fix {stem} row {i}") for i in range(rows))
        pad = PAD_LINE + "\n"
        while len(text.encode()) + len(pad) < size:
            text += pad
        pad_len = size - len(text.encode())
        assert pad_len >= 0, f"{stem}: {rows} rows already exceed {size} B"
        (d / "memory" / f"{stem}.md").write_text(text + pad[:pad_len], encoding="utf-8")
    return d


def _ratio_rung(bound: int) -> int:
    """The rung as the script computes it — one expression, so test and code cannot
    disagree by a byte over `1 - 0.90`'s float."""
    from app import memory_ceiling as mc
    return int(bound * (1 - mc.HEADROOM_WARNING_TIGHTNESS))


def test_the_tight_trigger_is_the_larger_of_the_ratio_rung_and_the_mean_row(tmp_path,
                                                                           monkeypatch):
    """Clause 1: the trigger's shape, derived off the imported constant, at both edges.

    The edges are the rung itself: a ledger with exactly `int(bound * (1 -
    HEADROOM_WARNING_TIGHTNESS))` bytes free is NOT tight (the comparison is strict),
    and one byte into it IS. Row counts are scaled (~90 rows in a ~116 KB file) so the
    mean row is the live ~1,300 B and sits under the rung in both fixtures — otherwise
    the floor, not the ratio, would be deciding the case being graded.

    That the rung comes from the imported constant rather than from a number typed into
    the script is proved by moving the constant: at tightness 0.99 the rung collapses
    under this fixture's own mean row and the marker goes silent, and at 0.5 it opens
    wide enough to catch a ledger that is roomy by any real ratio. A hardcoded byte
    figure could not answer to either edit. The same claim is then checked
    mechanically, against every NUMERIC literal in the shipped file.
    """
    from app import memory_ceiling as mc
    bound = mc.topic_ceiling("memory-md-ledger")
    rung = _ratio_rung(bound)
    assert ml.HEADROOM_WARNING_TIGHTNESS == mc.HEADROOM_WARNING_TIGHTNESS, (
        "`memory_ledger` does not carry `app.memory_ceiling`'s constant, so the ledger "
        "marker and the writer notice are no longer one dial")

    def entry(size):
        d = _ledger_dir_rows(tmp_path / f"e{size}",
                             {"memory-md-ledger": (size, 90),
                              "user-md-ledger": (2_000, 4)})
        return ml.status(d)[ml.LEDGERS_KEY][0]

    on_rung = entry(bound - rung)
    assert on_rung["headroom"] == rung, on_rung
    assert on_rung["mean_row"] < rung, (
        f"the fixture's mean row {on_rung['mean_row']} is not under the rung {rung}, so "
        "the floor would be deciding this edge and the ratio would go ungraded")
    assert on_rung["tight"] is False, on_rung
    over = entry(bound - rung + 1)
    assert over["headroom"] == rung - 1 and over["mean_row"] < rung, over
    assert over["tight"] is True, over

    fired = _ledger_dir_rows(tmp_path / "dial", {"memory-md-ledger": (bound - rung + 1, 90)})
    before = [e for e in ml.status(fired)[ml.LEDGERS_KEY]
              if e["ledger"] == "memory-md-ledger"][0]
    assert before["tight"] is True, before
    monkeypatch.setattr(ml, "HEADROOM_WARNING_TIGHTNESS", 0.99)
    after = [e for e in ml.status(fired)[ml.LEDGERS_KEY]
             if e["ledger"] == "memory-md-ledger"][0]
    assert after["tight"] is False, (
        "tightness 0.99 puts the rung under this ledger's mean row, so only a rung "
        f"hardcoded into the script could still fire here: {after}")
    monkeypatch.setattr(ml, "HEADROOM_WARNING_TIGHTNESS", 0.5)
    wide = [e for e in ml.status(fired)[ml.LEDGERS_KEY]
            if e["ledger"] == "memory-md-ledger"][0]
    assert wide["tight"] is True, wide

    src = ast.parse((ROOT / "scripts" / "memory" / "memory_ledger.py").read_text())
    literals = {node.value for node in ast.walk(src)
                if isinstance(node, ast.Constant) and isinstance(node.value, int)
                and not isinstance(node.value, bool)}
    rungs = {int(mc.topic_ceiling(stem) * (1 - mc.HEADROOM_WARNING_TIGHTNESS))
             for stem in mc.MEMORY_LEDGERS}
    clash = sorted(literals & rungs)
    assert not clash, (
        f"{clash} is written into memory_ledger.py as a numeric literal: the rung must "
        "be `int(topic_ceiling(stem) * (1 - HEADROOM_WARNING_TIGHTNESS))`, derived, or a "
        "retune of that dial leaves the ledger marker where the old number was")


def test_a_ledger_a_ratio_from_its_bound_carries_the_marker_and_one_further_off_does_not(
        tmp_path, capsys):
    """Clause 2: both edges of the rung, in the printed report as well as the data.

    The tight fixture sits one byte inside the strict 10 % rung, so the curator is asked
    for rows while less than ten percent remains writable. The roomy fixture sits one byte
    outside it, so nothing prints. Both derive from the live bound, carry ~90 rows each
    (mean row ~1,300 B, under the rung), and are graded in the printed line because
    #4775's complaint is about what a reader SEES.
    """
    from app import memory_ceiling as mc
    bound = mc.topic_ceiling("memory-md-ledger")
    rung = _ratio_rung(bound)
    tight_size = bound - rung + 1
    roomy_size = bound - rung - 1
    d = _ledger_dir_rows(tmp_path, {"memory-md-ledger": (tight_size, 90)})
    e = [x for x in ml.status(d)[ml.LEDGERS_KEY]
         if x["ledger"] == "memory-md-ledger"][0]
    assert e["headroom"] == bound - tight_size == rung - 1, e
    assert e["mean_row"] < e["headroom"] < rung, (
        f"mean row {e['mean_row']} and headroom {e['headroom']} must both sit under the "
        f"rung {rung}, with the headroom above the mean row, so the ratio and not the "
        "floor is what fired here")
    assert e["tight"] is True, e

    d2 = _ledger_dir_rows(tmp_path / "roomy", {"memory-md-ledger": (roomy_size, 90)})
    e2 = [x for x in ml.status(d2)[ml.LEDGERS_KEY]
          if x["ledger"] == "memory-md-ledger"][0]
    assert e2["headroom"] == bound - roomy_size == rung + 1, e2
    assert e2["mean_row"] < rung < e2["headroom"], e2
    assert e2["tight"] is False, e2

    capsys.readouterr()
    assert ml.main(["status", "--memories-dir", str(d)]) == 0
    line = _ledger_lines(capsys.readouterr().out, "memory-md-ledger")
    assert len(line) == 1 and ml.LEDGER_MARKER in line[0], line
    capsys.readouterr()
    assert ml.main(["status", "--memories-dir", str(d2)]) == 0
    line2 = _ledger_lines(capsys.readouterr().out, "memory-md-ledger")
    assert len(line2) == 1 and ml.LEDGER_MARKER not in line2[0], line2


def test_a_mean_row_above_the_rung_still_fires_the_marker(tmp_path, capsys):
    """Clause 3: the floor leg still decides for a ledger of a few very large rows.

    Four rows in a 108,000 B file is a 27,000 B mean row — above the 12,799 B rung —
    with 20,000 B free, which is ABOVE that rung. So the ratio leg alone would hold its
    peace here and only the mean row can call the ledger tight; a trigger that dropped
    the floor and kept the ratio fails this node. `user-md-ledger` in the same run is
    roomy on both legs and prints nothing, so the pass is not simply always-on.
    """
    from app import memory_ceiling as mc
    bound = mc.topic_ceiling("memory-md-ledger")
    rung = _ratio_rung(bound)
    d = _ledger_dir(tmp_path, {"memory-md-ledger": 108_000, "user-md-ledger": 2_000})
    rep = ml.status(d)[ml.LEDGERS_KEY]
    big, roomy = rep[0], rep[1]
    assert big["rows"] == 4 and big["mean_row"] == 27_000, big
    assert big["mean_row"] > rung, big
    assert big["headroom"] == bound - 108_000 > rung, (
        f"headroom {big['headroom']} must stay above the rung {rung}, or the ratio leg "
        "would fire and the floor would go ungraded")
    assert big["tight"] is True, big
    assert roomy["tight"] is False, roomy

    capsys.readouterr()
    assert ml.main(["status", "--memories-dir", str(d)]) == 0
    out = capsys.readouterr().out
    assert any(ml.LEDGER_MARKER in ln for ln in _ledger_lines(out, "memory-md-ledger")), out
    assert not any(ml.LEDGER_MARKER in ln for ln in _ledger_lines(out, "user-md-ledger")), out


def test_a_ratio_fired_marker_keeps_the_same_words_and_still_exits_zero(tmp_path,
                                                                        capsys):
    """Clause 4: moving the trigger moved nothing else — not the text, not the exit.

    The fixture is the ratio case (118,513 B, ~90 rows), so what is graded here is the
    posture of a marker that fires thousands of bytes before #4775's trigger would have
    said anything at all, not the same bound-minus-ten-rows fixture that file used.
    In-process and from a real subprocess: "exit 0" is a claim about the process. The
    wording still names the one actuator that exists — `memory_ledger.py retire`, which
    archives the rows whose loaded index line has gone, and the curator's `retire_when:`
    ruling — and never a split or a second live file, which would hide rows from this
    very report; the forbidden wording is searched as stems so a paraphrase cannot slip
    past.
    """
    assert ml.LEDGER_MARKER == "-> RETIRE ROWS", ml.LEDGER_MARKER
    d = _ledger_dir_rows(tmp_path, {"memory-md-ledger": (118_513, 90)})
    assert any(e["tight"] for e in ml.status(d)[ml.LEDGERS_KEY])
    capsys.readouterr()
    assert ml.main(["status", "--memories-dir", str(d)]) == 0
    out = capsys.readouterr().out
    assert ml.LEDGER_MARKER in out, out
    why = [ln for ln in out.splitlines() if "memory-md-ledger" in ln
           and "retire" in ln.lower()]
    assert why, out
    assert "index line is gone" in " ".join(why), why
    assert "retire" in ml.LEDGER_MARKER_WHY.lower(), ml.LEDGER_MARKER_WHY
    for bad in ("split", "second", "another", "new ", "copy", "move the ledger"):
        assert bad not in (ml.LEDGER_MARKER_WHY.lower() + " " + " ".join(why).lower()), (
            f"the marker says `{bad}`; splitting a live ledger or opening a second one "
            "hides its rows from this report while `curate:` keeps asking for them")

    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "memory"
                                               / "memory_ledger.py"),
                           "status", "--memories-dir", str(d)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert ml.LEDGER_MARKER in proc.stdout, proc.stdout
