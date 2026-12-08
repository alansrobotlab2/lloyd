#!/usr/bin/env python3
"""frontmatter_parse_census.py — which vault front matter blocks `yaml.safe_load` cannot parse (#4982).

Report-only. This writes nothing it scans: no repair, no normalising, no cache file
besides what the interpreter itself leaves open.

Why a separate instrument. Every existing vault check walks `validate_okf.iter_md`, and
that walk applies `validate_okf.EXCLUDE_PATHS`, whose first entry is `backlog/data/` —
#1934's open-set ruling, which stays in force and untouched. So the artifact directory
that #4941's defect actually shipped into is invisible to both `validate_okf.py` and
`segment_scan.py` (which imports the same `iter_md` and does the same
`yaml.safe_load` / `except yaml.YAMLError` at :100-101, over a stream that never names
one of those files). Measured at triage 2026-12-08: `iter_md("~/obsidian", None)` yields
10,663 files and 0 of the 149 `backlog/data/*.md`. The only guard that existed after
#4941 was #4941's own emitter fix, `merge_risk_replay.py`'s `front_matter()` — one writer
guarded, every other artifact-minter free to repeat the shape. A census that parses
everything covers all of them, present and future, at n=1.

The defect it exists to catch (#4941) is a quoted scalar with prose after it on the same
line — `producing_script: 'x.py' (the file's own source is embedded below, so the
artifact re-derives without the repo)`. Every line-based reader, grep included, reads
that key fine; only a YAML parser objects, which is why the class reached an artifact and
nobody noticed. The buckets therefore separate the two ways a file can be "not parsed":
fewer than two fence lines is `unfenced` (the ruled-out classes: memory topic files, plan
bodies, plain prose notes), and a block between two fences that raises is `FAILED`.
Folding the first into the second would bury the number that matters.

Deliberately NOT here:
  * `validate_okf.EXCLUDE_PATHS`. Its exclusions are #1934's ruling and this census
    walks straight across them; narrowing them was never the ask.
  * A repair. The one file grandfathered below is grandfathered because #4941 ruled it
    will not be repaired, and an instrument that edits what it finds cannot be trusted
    to report it.
  * Grandfather growth. One path, named below; every addition is a ruling, and it comes
    back to `tests/test_vault_frontmatter_parse_census.py` as a decision.

Read-only by construction: the only handles opened are for reading, and
`tests/test_vault_frontmatter_parse_census.py` digests the whole scanned tree before and
after a run to keep that claim true rather than intended.

Usage:
    python scripts/vault/frontmatter_parse_census.py [--root PATH] [--quiet]

Exit 0 while every failing path is inside KNOWN_UNPARSEABLE, 1 as soon as one is not.
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from app.paths import VAULT_ROOT  # noqa: E402

# A fence line, matched with MULTILINE so the walk is one regex over the text rather
# than a line loop. The class is the whitespace characters POSIX `[[:space:]]` holds
# MINUS the newline, spelled out rather than written `\s`: `\s` would also match `\n`,
# so `^---\s*$` can swallow a blank line and lean on the next fence, which makes the
# count depend on backtracking. The three ordinary ones are space, tab and CR — CR
# because a CRLF note's closing fence is `---\r\n`, and the grep that triaged this class
# (`^---[[:space:]]*$`) counts that as a fence while a `[ \t]`-only pattern would call
# the file `unfenced`. `\f` and `\v` are in POSIX's class and so in this one: they are
# never seen in a note, but leaving them out would let one such file read as `unfenced`
# here and as fenced to the grep, and the two instruments must not disagree about a
# count. Trailing spaces are allowed because `---   ` is the same fence.
FENCE_RE = re.compile(r"^---[ \t\f\r\v]*$", re.M)

# The two trees under a vault root that are not notes. `.git/` holds a repository's own
# objects, hooks and docs; `.obsidian/` holds the editor's workspace state. Matched per
# path COMPONENT rather than as a prefix, so a nested `.git` inside a note directory is
# skipped too, and a directory actually named `git` (no dot) is not.
SKIP_DIRS = frozenset({".git", ".obsidian"})

# The one artifact this census is expected to fail on, and will not be repaired.
# #4941: `backlog/data/2026-12-06.4933-merge-risk-replay.md` carries the defect that
# class is named for — a single-quoted `producing_script` scalar with a parenthetical
# after it on the same line, which `yaml.safe_load` refuses. #4941 fixed the EMITTER
# (quote the scalar) and ruled the already-published artifact stays as written: it is a
# measurement record whose provenance is its own bytes, so editing it to satisfy a
# parser would rewrite a shipped result to make a check pass. Every other path that
# fails is therefore a REGRESSION, and fails this script.
KNOWN_UNPARSEABLE = (
    "backlog/data/2026-12-06.4933-merge-risk-replay.md",
)

# The single path above, exposed for callers and tests that must name it rather than
# index the tuple.
GRANDFATHERED_PATH = KNOWN_UNPARSEABLE[0]


@dataclass
class Census:
    """Counts over one walk. `total` is the denominator the other three read against.

    The four buckets partition the walk — total == parsed + unfenced + len(failures) —
    which is what makes `FAILED: 0` mean "every block that could be parsed was parsed"
    and not "most files were never opened". An unreadable file lands in `failures`:
    nothing that cannot be read can prove it parses, and dropping it would shrink the
    denominator silently, the exact blind spot `EXCLUDE_PATHS` created for this subtree.
    """

    root: str = ""
    total: int = 0
    parsed: int = 0
    unfenced: int = 0
    failures: list[str] = field(default_factory=list)

    @property
    def failed(self) -> int:
        return len(self.failures)

    def outside(self, known: tuple[str, ...] = KNOWN_UNPARSEABLE) -> list[str]:
        """Failing paths that are NOT grandfathered — the regressions."""
        return [rel for rel in self.failures if rel not in known]


def iter_md(root: Path):
    """Every `.md` under `root`, skipping `.git/` and `.obsidian/`, sorted."""
    for p in sorted(root.rglob("*.md")):
        if not p.is_file():
            continue
        if SKIP_DIRS.intersection(p.relative_to(root).parts):
            continue
        yield p


def classify(path: Path) -> str:
    """`"parsed"`, `"unfenced"` or `"failed"` for one file.

    `unfenced` is fewer than two lines matching FENCE_RE — no opening fence at all, or
    one that never closes. `failed` is the block between the FIRST two fences raising
    `yaml.YAMLError`, or the file being unreadable. A block that parses to something
    other than a mapping (empty, or a scalar) counts as parsed: this instrument asks
    whether a YAML reader chokes, not whether the note is conformant, and OKF shape is
    `validate_okf.py`'s job.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "failed"
    marks = list(FENCE_RE.finditer(text))
    if len(marks) < 2:
        return "unfenced"
    block = text[marks[0].end():marks[1].start()]
    try:
        yaml.safe_load(block)
    except yaml.YAMLError:
        return "failed"
    return "parsed"


def run_census(root: Path) -> Census:
    """Walk `root` once and bucket every `.md` file it finds."""
    out = Census(root=str(root))
    for p in iter_md(root):
        out.total += 1
        verdict = classify(p)
        if verdict == "parsed":
            out.parsed += 1
        elif verdict == "unfenced":
            out.unfenced += 1
        else:
            out.failures.append(p.relative_to(root).as_posix())
    return out


def report(census: Census, known: tuple[str, ...] = KNOWN_UNPARSEABLE) -> list[str]:
    """The lines to print: the four counts, then every failing path, regressions first."""
    outside = census.outside(known)
    lines = [
        f"[frontmatter_parse_census] {census.root}",
        f"  total: {census.total}",
        f"  parsed: {census.parsed}",
        f"  unfenced: {census.unfenced}  (fewer than two fence lines; #1934's ruled-out classes)",
        f"  FAILED: {census.failed}  (block between the first two fences will not parse)",
    ]
    if census.failures:
        lines.append("  failing paths:")
        for rel in census.failures:
            tag = "REGRESSION" if rel in outside else "grandfathered: #4941"
            lines.append(f"    {rel}  ({tag})")
    lines.append(
        "  unaccounted: "
        f"{len(outside)}  (failures outside KNOWN_UNPARSEABLE, {len(known)} entry/entries grandfathered)"
    )
    # The one count line, for a caller that folds this run into a report and keeps only
    # a line: `grep '^frontmatter_parse_census:'`. The detail above says WHICH.
    lines.append(
        f"frontmatter_parse_census: total={census.total} parsed={census.parsed} "
        f"unfenced={census.unfenced} FAILED={census.failed} unaccounted={len(outside)}"
    )
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Count vault front matter blocks that will not parse.")
    ap.add_argument("--root", default=None, help="vault root (default: the live vault)")
    ap.add_argument("--quiet", action="store_true",
                    help="print only the one count line, not the per-bucket detail")
    args = ap.parse_args(argv)
    root = Path(args.root).expanduser() if args.root else VAULT_ROOT
    if not root.is_dir():
        print(f"[frontmatter_parse_census] no such directory: {root}", file=sys.stderr)
        return 2

    census = run_census(root)
    outside = census.outside()
    lines = [
        ln for ln in report(census)
        if not args.quiet or ln.startswith("frontmatter_parse_census:") or "REGRESSION" in ln
    ]
    print("\n".join(lines))
    return 1 if outside else 0


if __name__ == "__main__":
    sys.exit(main())
