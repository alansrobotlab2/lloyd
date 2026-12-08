"""Every vault front matter block that `yaml.safe_load` cannot parse is counted and named.

Backlog #4982. The #4941 class shipped because *no instrument anywhere* parses the
front matter of artifacts under `backlog/data/`: `segment_scan.py` and `validate_okf.py`
both walk through `validate_okf.iter_md`, and `iter_md` applies that module's
`EXCLUDE_PATHS`, whose first entry is `backlog/data/` — #1934's open-set ruling, left
untouched here on purpose. Measured at triage 2026-12-08: `iter_md("~/obsidian", None)`
yields 10,663 files and 0 of the 149 `backlog/data/*.md`, so the parse-and-catch at
`segment_scan.py:100-101` never sees that subtree. The only guard that existed was
#4941's own per-emitter fix (`merge_risk_replay.py`'s `front_matter()`), which guards
one writer and leaves every other artifact-minter unguarded — the census is what catches
the class from any emitter, present or future, at n=1.

Everything here runs on `tmp_path` fixtures, never on `~/obsidian`. A node over the live
vault would carry the `live_vault` mark and the automod gate runs `-m "not live_vault"`
(`pytest.ini`), so it would pin nothing — the trap #4941's round hit. The live-tree
numbers (total 10,933 / parsed 10,815 / unfenced 117 / FAILED 1, the one failure the
#4941 artifact) are the owed attended run's to measure, not a node's.
"""

from __future__ import annotations

import subprocess
import sys
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.vault import frontmatter_parse_census as census  # noqa: E402

SCRIPT = ROOT / "scripts" / "vault" / "frontmatter_parse_census.py"

# The #4941 defect verbatim: a single-quoted scalar with prose after it on the same
# line. `yaml.safe_load` fails on it ("scalar value after single-quoted scalar" inside
# a block mapping), while every line-based reader — grep, `segment:`'s text test, a
# human — reads the key perfectly. That is why the class survived to ship.
BROKEN_4941_SHAPE = (
    "---\n"
    "type: note\n"
    "producing_script: 'scripts/maintenance/merge_risk_replay.py' (the file's own "
    "source is embedded below, so the artifact re-derives without the repo)\n"
    "---\n\nbody\n"
)
GOOD = "---\ntype: note\ntitle: parses\n---\n\nbody\n"
# Fewer than two fence lines is the `unfenced` bucket, not a parse failure: these files
# are the ruled-out classes (memory topic files, plan bodies, plain prose notes) and
# naming them would be noise. One fence and no fences at all belong to it together.
LONE_FENCE = "---\ntype: note\ntitle: never closes\n"
NO_FENCE = "# A heading\n\nno front matter anywhere\n"


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _tree(root: Path) -> Path:
    """Six files: two parse, two are unfenced, two fail to parse."""
    _write(root, "knowledge/good-one.md", GOOD)
    _write(root, "backlog/data/good-two.md", GOOD)
    _write(root, "plans/lone-fence.md", LONE_FENCE)
    _write(root, "lloyd/memory/no-fence.md", NO_FENCE)
    _write(root, "backlog/data/broken-one.md", BROKEN_4941_SHAPE)
    _write(root, "knowledge/broken-two.md", BROKEN_4941_SHAPE.replace("type: note\n", "type: note\nnote: 'a' trailing prose\n"))
    return root


def _digests(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_the_four_counts_and_every_failing_path_come_from_one_tree(tmp_path, capsys):
    """Clause 1: four counts over a tree, and each failing file named by path.

    The fixture tree has six `.md` files: two parse, two have fewer than two fence
    lines, two raise. So total (6) is parsed (2) + unfenced (2) + FAILED (2) — the
    buckets partition the walk, which is what makes `FAILED: 0` mean "everything
    that could be parsed did" rather than "most files were never opened".
    """
    _tree(tmp_path)
    assert census.main(["--root", str(tmp_path)]) == 1  # one failure sits outside the list
    out = capsys.readouterr().out
    assert "total: 6" in out
    assert "parsed: 2" in out
    assert "unfenced: 2" in out
    assert "FAILED: 2" in out
    # Every failure, not the first one: a report that truncates the list hides the
    # second regression behind the first.
    assert "backlog/data/broken-one.md" in out
    assert "knowledge/broken-two.md" in out


def test_a_quoted_scalar_followed_by_prose_fails_while_a_lone_fence_does_not(tmp_path, capsys):
    """Clause 2: the #4941 shape is FAILED, a file with no second fence is `unfenced`.

    The distinction is the whole instrument. A missing closing fence is a ruled-out
    class (#1934), so counting it as a parse failure would bury the one number that
    matters; a block that *looks* well-formed and raises is the defect, and must be
    named even when its neighbours are unfenced.
    """
    _write(tmp_path, "backlog/data/shipping-note.md", BROKEN_4941_SHAPE)
    _write(tmp_path, "plans/never-closes.md", LONE_FENCE)
    assert census.main(["--root", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "total: 2" in out
    assert "parsed: 0" in out
    assert "unfenced: 1" in out
    assert "FAILED: 1" in out
    assert "backlog/data/shipping-note.md" in out
    assert "plans/never-closes.md" not in out


def test_exit_status_is_zero_while_failures_stay_inside_the_grandfather_list(tmp_path, capsys):
    """Clause 3: exit 0 while every failure is grandfathered, non-zero as soon as one is not.

    The grandfathered fixture stands in for the real artifact by *path* — it is the
    same relative path under the scanned root, with the #4941 shape in it. The real
    `backlog/data/2026-12-06.4933-merge-risk-replay.md` lives in the live vault, which
    no node reads. This is the property that lets the census ride as a report line:
    the known, ruled defect does not redden anything, and a new one does.
    """
    _write(tmp_path, "knowledge/fine.md", GOOD)
    _write(tmp_path, census.GRANDFATHERED_PATH, BROKEN_4941_SHAPE)
    assert census.main(["--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "FAILED: 1" in out
    assert census.GRANDFATHERED_PATH in out

    _write(tmp_path, "backlog/data/a-new-one.md", BROKEN_4941_SHAPE)
    assert census.main(["--root", str(tmp_path)]) != 0
    assert "backlog/data/a-new-one.md" in capsys.readouterr().out


def test_a_clean_tree_exits_zero_with_no_failures_named(tmp_path, capsys):
    """The zero case of clause 3, stated apart from the grandfathered one.

    Without this node an implementation that always returned 0, or that returned 0
    whenever anything was grandfathered, would pass the exit-code clause above.
    """
    _write(tmp_path, "knowledge/fine.md", GOOD)
    _write(tmp_path, "plans/lone.md", LONE_FENCE)
    assert census.main(["--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "total: 2" in out
    assert "parsed: 1" in out
    assert "unfenced: 1" in out
    assert "FAILED: 0" in out


def test_the_grandfather_list_is_one_entry_and_its_source_names_4941():
    """Clause 4: exactly the #4941 artifact is grandfathered, and why is in the source.

    Exactly one entry, not "one or fewer": the list growing by accretion is how a
    grandfather list turns the instrument off, and every added path has to come back
    here as a decision. And the reason travels with the path — a bare path in a tuple
    tells the next reader nothing about who ruled it.
    """
    assert census.GRANDFATHERED_PATH == "backlog/data/2026-12-06.4933-merge-risk-replay.md"
    assert census.KNOWN_UNPARSEABLE == (census.GRANDFATHERED_PATH,)

    block = _grandfather_block(Path(census.__file__).read_text(encoding="utf-8"))
    assert "#4941" in block
    assert census.GRANDFATHERED_PATH in block


def _grandfather_block(source: str) -> str:
    """The `KNOWN_UNPARSEABLE` assignment plus the comment block directly above it."""
    lines = source.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("KNOWN_UNPARSEABLE"))
    end = next(i for i in range(start, len(lines)) if lines[i].strip() == ")")
    first = start
    while first - 1 >= 0 and lines[first - 1].lstrip().startswith("#"):
        first -= 1
    return "\n".join(lines[first:end + 1])


def test_the_scanned_tree_is_left_byte_identical(tmp_path, capsys):
    """Clause 5 of the item: a census, not a repairer — no file created, changed or removed.

    Digests of every file under the root, before and after, including the grandfathered
    path, whose temptation is exactly the point: the one file the census names as broken
    is the one a helper that "just re-quotes the scalar" would edit. Ruling #4941 says
    it will not be repaired, and an instrument that fixes what it finds cannot be
    trusted to report it.
    """
    _tree(tmp_path)
    before = _digests(tmp_path)
    assert census.main(["--root", str(tmp_path)]) == 1
    capsys.readouterr()
    assert _digests(tmp_path) == before


def test_the_real_command_line_reports_and_exits_the_same_way(tmp_path):
    """The CLI seam: `python scripts/vault/frontmatter_parse_census.py --root DIR`.

    `main()`'s return value is not what the nightly fold consumes — the gate and a
    report grab the process exit status and stdout through `sys.exit(main())`, so an
    inverted or swallowed code there is invisible to every in-process node. Runs the
    shipped file as a subprocess: non-zero and the path named while a failure is
    unaccounted, then exit 0 on the grandfathered tree, which is the state the live
    vault is in today.
    """
    unaccounted = tmp_path / "unaccounted"
    _write(unaccounted, "backlog/data/new-regression.md", BROKEN_4941_SHAPE)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(unaccounted)],
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "FAILED: 1" in proc.stdout
    assert "backlog/data/new-regression.md" in proc.stdout

    grandfathered = tmp_path / "grandfathered"
    _write(grandfathered, census.GRANDFATHERED_PATH, BROKEN_4941_SHAPE)
    before = _digests(grandfathered)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(grandfathered)],
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "FAILED: 1" in proc.stdout
    assert census.GRANDFATHERED_PATH in proc.stdout
    assert _digests(grandfathered) == before


def test_dot_git_and_dot_obsidian_trees_are_never_walked(tmp_path, capsys):
    """The walk's two skips, pinned: repository and editor state are not notes.

    A `*.md` under `.git/` is a git object's loose file or a hook's doc, and
    `.obsidian/` is workspace state; both hold markdown that no vault author wrote, so
    a census that counts them reports a defect the vault does not have. The skip is by
    path component, so a nested `.git` inside a note directory is skipped too.
    """
    _write(tmp_path, "knowledge/fine.md", GOOD)
    _write(tmp_path, ".git/hooks/broken.md", BROKEN_4941_SHAPE)
    _write(tmp_path, ".obsidian/plugins/broken.md", BROKEN_4941_SHAPE)
    _write(tmp_path, "knowledge/sub/.git/broken.md", BROKEN_4941_SHAPE)
    assert census.main(["--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "total: 1" in out
    assert "parsed: 1" in out
    assert "FAILED: 0" in out


def test_a_crlf_note_is_counted_by_its_fences_like_a_grep_would(tmp_path, capsys):
    """The fence pattern's whitespace class, pinned on the shape that distinguishes it.

    A CRLF note's fences are `---\\r\\n`, which the POSIX `^---[[:space:]]*$` grep that
    triaged this class counts as fenced, and a `[ \\t]`-only pattern calls `unfenced`. The
    two instruments have to agree on the denominator, so the CR is in the class here; a
    `[ \\t]` pattern would move this file out of `parsed` and into `unfenced` while
    leaving `FAILED` alone, which is exactly the silent bucket shift this census exists
    to prevent.
    """
    _write(tmp_path, "knowledge/crlf.md", "---\r\na: 1\r\nb: two\r\n---\r\n\r\nbody\r\n")
    assert census.main(["--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "total: 1" in out
    assert "parsed: 1" in out
    assert "unfenced: 0" in out


def test_an_unreadable_file_is_a_failure_and_not_a_silent_skip(tmp_path, capsys):
    """A file the census cannot read is named as FAILED, never dropped from the walk.

    Total is the denominator the other three buckets are read against; a skip that
    reduces it silently is the same blind spot `EXCLUDE_PATHS` created for
    `backlog/data/`, which is the whole reason this instrument exists. Non-UTF-8 bytes
    are a real shape here — an emitter that wrote a Latin-1 apostrophe would fail the
    read before it ever failed the parse.
    """
    p = _write(tmp_path, "backlog/data/latin1.md", "---\ntype: note\nx: ")
    p.write_bytes("---\ntype: note\nx: caf\xe9\n---\nbody\n".encode("latin-1"))
    assert census.main(["--root", str(tmp_path)]) != 0
    out = capsys.readouterr().out
    assert "total: 1" in out
    assert "FAILED: 1" in out
    assert "backlog/data/latin1.md" in out
