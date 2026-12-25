"""Re-anchor `path:NNN` line citations after a code change, deterministically.

The architecture docs and a family of tests cite source by line number: a path
with `:<N>` or `:<N>-<M>` after it, a bare `` `:<N>` `` continuing the last path
named, a markdown link ending `#L<N>`, and in test code a `("<path>", <N>, <M>)`
tuple.
Inserting three lines into a module moves every citation below the insert, and the
doc-claims rails then fail the round's `tests` rung 25 minutes later. A round's
author cannot chase those numbers by hand inside a 60-minute turn; this module does
it from the diff alone (`architecture/testing.md`, "Re-anchoring line citations").

    python -m scripts.automod.reanchor [--base <sha>] [--head <sha>] [--apply] [--check] [--json]

* `--base` defaults to `git merge-base HEAD main`, the round's fork point.
* Without `--head` the head is the working tree (staged and unstaged edits both).
* The default is a dry run: it prints every rewrite it would make and every
  citation it could not map. `--apply` rewrites the files in the working tree.
  `--check` is the dry run with exit status 1 when anything is stale.

What is mapped. For every file `git diff --name-status base head` reports as
modified, the old-line -> new-line map comes from the diff's hunks: a line outside
every hunk moves by the net size of the hunks above it; a line inside a hunk was
deleted or rewritten and is NOT mapped (it is reported with its old text and the
hunk's new text, never guessed) unless its exact text, non-trivial, occurs once on
each side of that hunk. A renamed or deleted file's citations are reported, not
rewritten. A file the diff did not change is never touched.

Which citations are rewritten. Only those whose text is unchanged since `base` in
the citing file: a citation on a line the change itself wrote or edited is taken to
be written against the new tree already. That is what makes the tool idempotent —
a rewritten citation no longer matches `base` — and safe when `base` is an
ancestor reached through several merged branches: the source map is the net tree
diff, whatever path history took.

Two exceptions, both found on the first evening the `static` rung enforced this
(2026-12-24, round SM_20261225_012135). A citation an EARLIER COMMIT of the same
change already moved is put where the code is now: a round re-anchors, is refused,
moves its code again, and the numbers the first run wrote are then wrong by the
difference while reading as "written by this change". It is recognised exactly —
the line differs from base only in its citation numbers, and the number is what the
map at one of the change's own commits gives — so a number typed by hand is still
left as written. And a FROZEN citation (`FROZEN_CITATIONS`) never moves: its number
is the record, not an address, and one the change re-pointed is put back.
"""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import fnmatch
import json
import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path

#: The files whose citations are read, as `fnmatch` patterns over repo-relative
#: paths (`*` crosses `/` here). Source modules are read too: their comments cite
#: each other (`protected_paths.py`'s mover block cites `backlog.py`), and a rail
#: pins some of those — which `in_scope` decides is the only part that moves.
CITING_GLOBS = ("architecture/*.md", "CLAUDE.md", "tests/*.py", "tests/*.md", "*.py")

#: Citations whose NUMBER is the content rather than an address, as
#: `(citing file pattern, cited file, line)`: a dated entry that records a line as it
#: was that day, or a rail that names a retired number so it cannot come back. Moving
#: one with the code manufactures a history that never happened, and the rails that
#: pin it are rewritten in lockstep, so no test fails — only a reviewer notices. The
#: `static` rung asked a round for exactly that (the first row below, 2026-12-24)
#: while the `review` rung refused it, and the round could satisfy neither. A frozen
#: citation is never rewritten and never reported stale; one a change re-pointed is
#: restored. Add a row when a test pins a literal as "what was true then". The rows
#: are themselves read as citations of this file (`is_frozen` covers that), so
#: `--scope all` cannot re-point the registry.
FROZEN_CITATIONS: tuple[tuple[str, str, int], ...] = (
    # The 2026-09-12 §Review log entry records the WRONG line the doc cited that day
    # (`test_the_dated_review_log_entry_keeps_what_was_true_that_day`), and the rail
    # bans the same literal from current prose.
    ("architecture/autonomy-jobs.md", "app/autonomy.py", 710),
    ("tests/test_autonomy_jobs_doc_claims.py", "app/autonomy.py", 710),
    # "...the frozenset it meant was at [that line] then": the same node's own history.
    ("tests/test_autonomy_jobs_doc_claims.py", "app/autonomy.py", 2104),
    # B8's controls column must not cite `redact` at its old line again.
    ("tests/test_architecture_coverage_doc_claims.py", "app/harness/outbound_content.py", 526),
)

#: How many of the change's own commits are read for the numbers an earlier run of
#: this tool wrote (newest first).
HISTORY_COMMITS = 40

#: A line this short (stripped) is never matched by text inside a hunk: `)`,
#: `"""` and blank lines recur too often for an exact match to mean "same line".
MIN_MATCH_TEXT = 8

#: A rewritten hunk larger than this many characters on either side is aligned
#: line by line only, never character by character (SequenceMatcher is quadratic).
CHAR_ALIGN_LIMIT = 20_000

_EXT = r"[A-Za-z][A-Za-z0-9]{0,5}"
#: `path.ext:N`, `path.ext:N-M`, `path.ext#LN`, `path.ext#LN-LM`. The look-behind
#: keeps the whole path: `x/app/paths.py:3` is never read as `app/paths.py:3`.
_PATH_CITE = re.compile(
    r"(?<![\w/.~$-])(?P<path>(?:\.{1,2}/|~/|/)?(?:[\w.-]+/)*[\w-][\w.-]*\." + _EXT + r")"
    r"(?P<sep>:|#L)(?P<a>\d+)"
    r"(?:(?P<dash>-L|-|–)(?P<b>\d+))?(?![\d\w])")
#: `` `:N` `` / `` `:N-M` `` — a continuation of the last source path named before it.
_BARE_SPAN = re.compile(r"`:(?P<a>\d+)(?:(?P<dash>-|–)(?P<b>\d+))?`")
#: The tokens a continuation may bind to, as `tests/test_architecture_coverage_doc_claims.py`
#: binds them (`_SOURCE_TOKEN`): a backticked source path, numbered or not.
_SOURCE_TOKEN = re.compile(r"`([\w./-]+\.(?:py|sh|ts|tsx|js|mjs|sql))(?::(\d+))?`")
#: The same veto the rail runs: a `:NNNN` on a line about an endpoint is a port.
_ENDPOINT_HINT = re.compile(
    r"://|localhost|127\.0\.0\.1|0\.0\.0\.0|\bports?\b|\bhttps?\b|\bapis?\b|"
    r"websocket|unix:|\bendpoints?\b|\blisten\b|\bv?llm\b|"
    r"\.(?:service|timer|socket|mount|conf|db|json|ya?ml|sqlite3?|log)\b", re.I)
_PARAGRAPH = re.compile(r"\n[ \t]*(?:#:?[ \t]*)?\n")
#: Test code pins lines as tuples: `("app/paths.py", 100, 121)`, `("x.py", 300, "why")`.
_TUPLE_CITE = re.compile(
    r"(?P<q>[\"'])(?P<path>[\w./-]+\." + _EXT + r")(?P=q)\s*,\s*(?P<a>\d+)"
    r"(?:(?P<mid>\s*,\s*)(?P<b>\d+))?(?=\s*[,)\]])")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class ReanchorError(RuntimeError):
    """A git or argument failure the CLI reports and exits 2 on."""


# --------------------------------------------------------------------------- #
# git
# --------------------------------------------------------------------------- #

def _git(root: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", *args], cwd=root,
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise ReanchorError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout


def repo_root(start: Path) -> Path:
    return Path(_git(start, "rev-parse", "--show-toplevel").strip())


def _diff_range(base: str, head: str | None) -> list[str]:
    return [base] if head is None else [base, head]


def _show(root: Path, rev: str, path: str) -> str | None:
    proc = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=root,
                          capture_output=True)
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def _read_tree_texts(root: Path, rev: str, paths: list[str]) -> dict[str, str]:
    """`{path: text}` for every path at `rev`, read through one `git cat-file --batch`."""
    if not paths:
        return {}
    listing = _git(root, "ls-tree", "-r", "-z", rev, "--", *paths)
    want: list[tuple[str, str]] = []
    for entry in listing.split("\0"):
        if not entry:
            continue
        meta, _, path = entry.partition("\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == "blob":
            want.append((path, parts[2]))
    if not want:
        return {}
    proc = subprocess.run(["git", "cat-file", "--batch"], cwd=root, capture_output=True,
                          input="".join(sha + "\n" for _p, sha in want).encode())
    if proc.returncode != 0:
        raise ReanchorError(f"git cat-file --batch: {proc.stderr.decode(errors='replace')}")
    out: dict[str, str] = {}
    buf, pos = proc.stdout, 0
    for path, _sha in want:
        nl = buf.index(b"\n", pos)
        header = buf[pos:nl].split()
        pos = nl + 1
        if len(header) < 3 or header[1] == b"missing":
            continue
        size = int(header[2])
        out[path] = buf[pos:pos + size].decode("utf-8", errors="replace")
        pos += size + 1
    return out


def _read_texts(root: Path, head: str | None, paths: list[str]) -> dict[str, str]:
    """The citing files' text at `head`, or on disk when the head is the working tree."""
    if head is not None:
        return _read_tree_texts(root, head, paths)
    out: dict[str, str] = {}
    for path in paths:
        try:
            out[path] = (root / path).read_text(encoding="utf-8", errors="replace")
        except (OSError, UnicodeError):
            continue
    return out


# --------------------------------------------------------------------------- #
# hunks and the line map
# --------------------------------------------------------------------------- #

@dataclasses.dataclass
class Hunk:
    a: int            # first old line (or the line after which lines were added, b == 0)
    b: int            # old line count
    c: int
    d: int
    old: list[str]
    new: list[str]


def _file_hunks(root: Path, base: str, head: str | None, path: str) -> list[Hunk]:
    out = _git(root, "diff", "--no-ext-diff", "--no-color", "-U0",
               "--diff-algorithm=histogram", *_diff_range(base, head), "--", path)
    return parse_hunks(out)


def parse_hunks(diff_text: str) -> list[Hunk]:
    """Hunks read by their counts, so a body line starting `---`/`+++` is kept."""
    hunks: list[Hunk] = []
    lines = diff_text.split("\n")
    i = 0
    while i < len(lines):
        m = _HUNK.match(lines[i])
        i += 1
        if not m:
            continue
        h = Hunk(int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1),
                 int(m.group(3)), int(m.group(4) if m.group(4) is not None else 1), [], [])
        while (len(h.old) < h.b or len(h.new) < h.d) and i < len(lines):
            body = lines[i]
            i += 1
            if body.startswith("\\"):
                continue                      # "\ No newline at end of file"
            if body.startswith("-") and len(h.old) < h.b:
                h.old.append(body[1:])
            elif body.startswith("+") and len(h.new) < h.d:
                h.new.append(body[1:])
        hunks.append(h)
    return hunks


@dataclasses.dataclass
class Unmapped:
    reason: str
    old_text: str = ""
    new_text: str = ""
    #: True when the tool could not have acted on it and the change did not cause
    #: it — a number already past the file's end at base, or a bare file name more
    #: than one file carries. Reported, and never makes `--check` fail.
    advisory: bool = False


class LineMap:
    """Old line -> new line for one modified file, from its `-U0` hunks."""

    def __init__(self, hunks: list[Hunk], old_len: int):
        self.hunks = sorted(hunks, key=lambda h: h.a)
        self.old_len = old_len

    def map(self, n: int) -> int | Unmapped:
        if n < 1 or n > self.old_len:
            return Unmapped(f"line {n} is past the end of the file at base "
                            f"({self.old_len} lines): the citation was already stale",
                            advisory=True)
        delta = 0
        for h in self.hunks:
            if h.b == 0:
                if h.a < n:
                    delta += h.d
                    continue
                break
            last = h.a + h.b - 1
            if last < n:
                delta += h.d - h.b
                continue
            if h.a <= n <= last:
                text = h.old[n - h.a]
                key = text.strip()
                if (len(key) >= MIN_MATCH_TEXT
                        and sum(1 for t in h.old if t == text) == 1
                        and sum(1 for t in h.new if t == text) == 1):
                    return h.c + h.new.index(text)
                return Unmapped(
                    "the cited line was deleted or rewritten",
                    old_text=text,
                    new_text="\n".join(h.new[:4]) if h.new else "(deleted, nothing added)")
            break
        return n + delta


# --------------------------------------------------------------------------- #
# which characters of the citing file are unchanged since base
# --------------------------------------------------------------------------- #

def _line_offsets(text: str) -> list[int]:
    offs = [0]
    for i, ch in enumerate(text):
        if ch == "\n":
            offs.append(i + 1)
    return offs


class EqualRegions:
    """The character ranges of the head text that are identical, in place, to base."""

    def __init__(self, base_text: str | None, head_text: str, hunks: list[Hunk] | None):
        self.ranges: list[tuple[int, int]] = []
        if base_text is None:
            return
        offs = _line_offsets(head_text)
        nlines = len(offs)

        def line_start(k: int) -> int:        # 1-based head line -> offset
            return offs[k - 1] if k - 1 < nlines else len(head_text)

        cursor = 1                             # next head line not yet classified
        for h in sorted(hunks or [], key=lambda x: x.c):
            first_new = h.c if h.d else h.c + 1
            if first_new > cursor:
                self.ranges.append((line_start(cursor), line_start(first_new)))
            if h.d:
                start = line_start(h.c)
                self._align(h.old, h.new, start)
                cursor = h.c + h.d
            else:
                cursor = first_new
        if cursor <= nlines:
            self.ranges.append((line_start(cursor), len(head_text)))

    def _align(self, old: list[str], new: list[str], new_start: int) -> None:
        old_s, new_s = "\n".join(old), "\n".join(new)
        if not old or not new:
            return
        if len(old_s) <= CHAR_ALIGN_LIMIT and len(new_s) <= CHAR_ALIGN_LIMIT:
            sm = difflib.SequenceMatcher(None, old_s, new_s, autojunk=False)
            for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
                if tag == "equal":
                    self.ranges.append((new_start + j1, new_start + j2))
            return
        sm = difflib.SequenceMatcher(None, old, new, autojunk=False)
        new_offs = [0]
        for ln in new:
            new_offs.append(new_offs[-1] + len(ln) + 1)
        for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                self.ranges.append((new_start + new_offs[j1], new_start + new_offs[j2]))

    def contains(self, s: int, e: int) -> bool:
        return any(lo <= s and e <= hi for lo, hi in self.ranges)


# --------------------------------------------------------------------------- #
# citations
# --------------------------------------------------------------------------- #

@dataclasses.dataclass
class Citation:
    citing: str          # repo-relative citing file
    lineno: int          # line of the citing file
    start: int           # offset of the whole citation span
    end: int
    target: str          # repo-relative cited file
    a: int
    b: int | None
    a_span: tuple[int, int]
    b_span: tuple[int, int] | None
    text: str            # the span as written
    form: str            # path | continuation | tuple | basename


@dataclasses.dataclass
class Rewrite:
    citation: Citation
    new_a: int
    new_b: int | None
    #: "" for a citation still at its base number; "renumbered" for one an earlier
    #: commit of this change moved, whose line has moved again since; "frozen" for a
    #: frozen citation the change re-pointed, being put back.
    why: str = ""

    def new_text(self, head_text: str) -> str:
        c = self.citation
        out = head_text[c.start:c.end]
        rel = [(c.a_span, self.new_a)] + ([(c.b_span, self.new_b)] if c.b_span else [])
        for (s, e), val in sorted(rel, key=lambda x: -x[0][0]):
            out = out[:s - c.start] + str(val) + out[e - c.start:]
        return out


@dataclasses.dataclass
class Problem:
    citation: Citation
    detail: Unmapped


#: This module, as a citing file: `FROZEN_CITATIONS`' rows parse as tuple citations.
REGISTRY_FILE = "scripts/automod/reanchor.py"


def is_frozen(c: Citation) -> bool:
    """Is this citation's number a record that must not follow the code?"""
    return any(c.target == target and c.a == line
               and (c.citing == REGISTRY_FILE or fnmatch.fnmatchcase(c.citing, pat))
               for pat, target, line in FROZEN_CITATIONS)


class Resolver:
    """Repo-relative path for a cited spelling, against the base tree's files."""

    def __init__(self, files: list[str], changed: set[str]):
        self.files = set(files)
        self.changed = changed
        self.by_base: dict[str, list[str]] = {}
        for f in files:
            self.by_base.setdefault(posixpath.basename(f), []).append(f)

    def path(self, spelled: str, citing: str) -> str | None:
        s = spelled
        for pre in ("~/lloyd/",):
            if s.startswith(pre):
                s = s[len(pre):]
        m = re.match(r"/home/[^/]+/lloyd/(.*)", s)
        if m:
            s = m.group(1)
        if s.startswith("./"):
            s = s[2:]
        if s in self.files:
            return s
        if s.startswith("../") or "/" in s:
            rel = posixpath.normpath(posixpath.join(posixpath.dirname(citing), s))
            if rel in self.files:
                return rel
        if "/" in s and not s.startswith(("/", "~", "..")):
            hits = [f for f in self.by_base.get(posixpath.basename(s), [])
                    if f.endswith("/" + s)]
            if len(hits) == 1:
                return hits[0]
        return None


def _paragraph_bounds(text: str, pos: int) -> tuple[int, int]:
    starts = [0] + [m.end() for m in _PARAGRAPH.finditer(text, 0, pos)]
    p_start = max(s for s in starts if s <= pos)
    m = _PARAGRAPH.search(text, pos)
    return p_start, (m.start() if m else len(text))


def find_citations(citing: str, text: str, resolver: Resolver,
                   wanted_bases: set[str]) -> tuple[list[Citation], list[Problem]]:
    """Every citation in `text` of a file in `resolver.changed`, plus the ones that
    name a changed file's basename but cannot be bound to one path."""
    cites: list[Citation] = []
    problems: list[Problem] = []
    offs = _line_offsets(text)

    def lineno(pos: int) -> int:
        lo, hi = 0, len(offs) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if offs[mid] <= pos:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1

    def add(target, m, form, a_g="a", b_g="b"):
        b = m.group(b_g)
        cites.append(Citation(
            citing=citing, lineno=lineno(m.start()), start=m.start(), end=m.end(),
            target=target, a=int(m.group(a_g)), b=int(b) if b else None,
            a_span=m.span(a_g), b_span=m.span(b_g) if b else None,
            text=m.group(0), form=form))

    for m in _PATH_CITE.finditer(text):
        spelled = m.group("path")
        base = posixpath.basename(spelled)
        if base not in wanted_bases:
            continue
        target = resolver.path(spelled, citing)
        if target is None and "/" not in spelled:
            target = _bind_basename(text, m.start(), base, resolver, citing)
            if target is None:
                if any(f in resolver.changed for f in resolver.by_base.get(base, [])):
                    tmp = Citation(citing, lineno(m.start()), m.start(), m.end(), base,
                                   int(m.group("a")), None, m.span("a"), None,
                                   m.group(0), "basename")
                    problems.append(Problem(tmp, Unmapped(
                        "a bare file name that more than one file in the tree carries, "
                        "and no full path in the citing file says which", advisory=True)))
                continue
            form = "basename"
        else:
            form = "path"
        if target in resolver.changed:
            add(target, m, form)

    for m in _TUPLE_CITE.finditer(text):
        base = posixpath.basename(m.group("path"))
        if base not in wanted_bases:
            continue
        target = resolver.path(m.group("path"), citing)
        if target in resolver.changed:
            add(target, m, "tuple")

    for m in _BARE_SPAN.finditer(text):
        target = _bind_continuation(text, m.start(), resolver, citing)
        if target in resolver.changed:
            add(target, m, "continuation")
    cites.sort(key=lambda c: c.start)
    return cites, problems


def _bind_basename(text: str, pos: int, base: str, resolver: Resolver,
                   citing: str) -> str | None:
    """The one repo path a bare `name.py:N` means: unique in the tree, or named in full
    in the same paragraph, or else in the citing file, as exactly one path."""
    cands = resolver.by_base.get(base, [])
    named_re = re.compile(r"(?<![\w.-])((?:[\w.-]+/)+" + re.escape(base) + r")(?![\w])")

    def named_in(chunk: str) -> set[str]:
        out = set()
        for m in named_re.finditer(chunk):
            hit = resolver.path(m.group(1), citing)
            if hit:
                out.add(hit)
        return out

    p_start, p_end = _paragraph_bounds(text, pos)
    for chunk in (text[p_start:p_end], text):
        hits = named_in(chunk)
        if len(hits) == 1:
            return hits.pop()
        if len(hits) > 1:
            return None
    if len(cands) == 1:
        return cands[0]
    return None


def _bind_continuation(text: str, pos: int, resolver: Resolver, citing: str) -> str | None:
    """The file a `` `:N` `` continues, by the rail's rule: the last backticked source
    path named before it in its paragraph, unless the line or the window between them
    reads as an endpoint."""
    p_start, _p_end = _paragraph_bounds(text, pos)
    line_start = text.rfind("\n", 0, pos) + 1
    line_end = text.find("\n", pos)
    line_end = len(text) if line_end < 0 else line_end
    if _ENDPOINT_HINT.search(text[line_start:line_end]):
        return None
    toks = list(_SOURCE_TOKEN.finditer(text, p_start, pos))
    if not toks:
        return None
    tok = toks[-1]
    if _ENDPOINT_HINT.search(text[tok.end():pos]):
        return None
    return resolver.path(tok.group(1), citing)


# --------------------------------------------------------------------------- #
# the run
# --------------------------------------------------------------------------- #

@dataclasses.dataclass
class Report:
    base: str
    head: str | None
    changed: list[str]
    rewrites: list[Rewrite]
    problems: list[Problem]
    skipped_authored: int
    renamed_or_deleted: list[str]
    left_out_of_scope: int = 0
    scope: str = "rails"
    files_written: list[str] = dataclasses.field(default_factory=list)
    #: Frozen citations of a changed file, left exactly as written.
    frozen: int = 0

    @property
    def blocking(self) -> list[Problem]:
        """Unmapped citations this change caused (not ones already stale at base)."""
        return [p for p in self.problems if not p.detail.advisory]

    def as_dict(self) -> dict:
        def cdict(c: Citation) -> dict:
            return {"citing": c.citing, "line": c.lineno, "target": c.target,
                    "text": c.text, "form": c.form}
        return {
            "base": self.base, "head": self.head or "working-tree",
            "changed_files": self.changed,
            "rewrites": [{**cdict(r.citation), "old": [r.citation.a, r.citation.b],
                          "new": [r.new_a, r.new_b], "why": r.why} for r in self.rewrites],
            "unmapped": [{**cdict(p.citation), "reason": p.detail.reason,
                          "old_text": p.detail.old_text, "new_text": p.detail.new_text,
                          "advisory": p.detail.advisory}
                         for p in self.problems],
            "skipped_authored": self.skipped_authored,
            "renamed_or_deleted": self.renamed_or_deleted,
            "scope": self.scope, "left_out_of_scope": self.left_out_of_scope,
            "files_written": self.files_written, "frozen": self.frozen,
        }


def _changed_files(root: Path, base: str, head: str | None) -> tuple[list[str], list[str]]:
    out = _git(root, "diff", "--no-ext-diff", "--name-status", "-M",
               *_diff_range(base, head))
    modified, gone = [], []
    for line in out.splitlines():
        parts = line.split("\t")
        if not parts or not parts[0]:
            continue
        st = parts[0][0]
        if st in ("M", "T"):
            modified.append(parts[1])
        elif st in ("R", "D"):
            gone.append(parts[1])
    return modified, gone


def _citing_files(root: Path, head: str | None) -> list[str]:
    if head is None:
        listing = _git(root, "ls-files", "-co", "--exclude-standard")
    else:
        listing = _git(root, "ls-tree", "-r", "--name-only", head)
    return sorted(f for f in listing.splitlines()
                  if any(fnmatch.fnmatchcase(f, g) for g in CITING_GLOBS))


#: Test files that are citation rails by `architecture/testing.md`'s own count
#: ("The citation rails, counted"): their pins move with the docs they pin.
RAIL_TEST_GLOBS = ("tests/*doc_claims*", "tests/*citation*", "tests/*cites*",
                   "tests/*doc_repoint*")


def in_scope(citing: str) -> bool:
    """Is every citation in this file re-anchored under the default `rails` scope?

    The docs and `CLAUDE.md` are graded whole by the span rail, and the rail tests pin
    their numbers, so both move. An ordinary test's comment citation is graded by no
    rail; most are already stale at base (78% of them would fail the pointer rail's
    re-point rule if re-typed, measured 2026-12-24), so rewriting them is churn in the
    round's diff that buys no rail a pass. The same holds for a source module's
    comments. Only the citations such a file shares with a doc or a rail test (a
    paired pin: same file, same old line) move under `rails`; `--scope all` moves the
    rest too.
    """
    if citing == "CLAUDE.md" or citing.startswith("architecture/"):
        return True
    return any(fnmatch.fnmatchcase(citing, g) for g in RAIL_TEST_GLOBS)


@dataclasses.dataclass
class _Context:
    base_sha: str
    head_sha: str | None
    modified: list[str]
    gone: list[str]
    resolver: Resolver
    wanted: set[str]
    maps: dict[str, LineMap]


def _context(root: Path, base: str, head: str | None) -> _Context:
    base_sha = _git(root, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
    head_sha = (_git(root, "rev-parse", "--verify", f"{head}^{{commit}}").strip()
                if head is not None else None)
    modified, gone = _changed_files(root, base_sha, head_sha)
    base_files = _git(root, "ls-tree", "-r", "--name-only", base_sha).splitlines()
    changed = set(modified) | set(gone)
    maps: dict[str, LineMap] = {}
    for f in modified:
        old = _show(root, base_sha, f) or ""
        n = old.count("\n") + (0 if old.endswith("\n") or not old else 1)
        maps[f] = LineMap(_file_hunks(root, base_sha, head_sha, f), n)
    return _Context(base_sha, head_sha, modified, gone, Resolver(base_files, changed),
                    {posixpath.basename(f) for f in changed}, maps)


def _map_citation(ctx: _Context, c: Citation) -> Rewrite | Problem | None:
    """The rewrite one citation needs, the reason it cannot have one, or None (unmoved)."""
    if is_frozen(c):
        return None
    if c.target in ctx.gone:
        return Problem(c, Unmapped("the cited file was renamed or deleted by the change"))
    lm = ctx.maps[c.target]
    na = lm.map(c.a)
    nb = lm.map(c.b) if c.b is not None else None
    bad = next((x for x in (na, nb) if isinstance(x, Unmapped)), None)
    if bad is not None:
        return Problem(c, bad)
    if na == c.a and nb == c.b:
        return None
    return Rewrite(c, na, nb)


def _mapped_at(ctx: _Context, c: Citation) -> tuple[int, int | None] | None:
    """Where `ctx`'s diff leaves a base citation's numbers; None when it cannot say."""
    if c.target not in ctx.maps and c.target not in ctx.gone:
        return c.a, c.b
    res = _map_citation(ctx, c)
    if isinstance(res, Problem):
        return None
    return (res.new_a, res.new_b) if isinstance(res, Rewrite) else (c.a, c.b)


def _earlier_contexts(root: Path, ctx: _Context) -> list[_Context]:
    """The same line maps at each commit of this change before its head, newest first."""
    out = _git(root, "rev-list", "--first-parent", f"--max-count={HISTORY_COMMITS}",
               f"{ctx.base_sha}..{ctx.head_sha or 'HEAD'}", check=False)
    found: list[_Context] = []
    for rev in out.split():
        if rev == ctx.head_sha:
            continue
        try:
            found.append(_context(root, ctx.base_sha, rev))
        except ReanchorError:
            continue
    return found


def _numbers_blanked(line: str, line_start: int, cites: list[Citation]) -> str | None:
    """The line with its citations' numbers blanked, or None if one runs past the line."""
    spans = [sp for c in cites for sp in (c.a_span, c.b_span) if sp]
    if any(s < line_start or e > line_start + len(line) for s, e in spans):
        return None
    for s, e in sorted(spans, reverse=True):
        line = line[:s - line_start] + "\0" + line[e - line_start:]
    return line


def _renumbered(ctx: _Context, citing: str, base_text: str, head_text: str,
                hunks: list[Hunk], earlier) -> tuple[list[Rewrite], list[Problem]]:
    """Citations whose NUMBER this change edited, on a line it otherwise left alone.

    `run` treats a citation on an edited line as written against the new tree, which
    is right for a sentence the change wrote and wrong for a number this tool wrote
    one commit ago: move the code again and that number is stale by the difference,
    with nothing left to say it was ever mechanical. So the base line is the record.
    A head line that equals its base line once the citation numbers are blanked is the
    same sentence, and its citation should sit where the diff leaves the BASE number:
    put back when it is frozen, re-pointed when the number it carries is what the map
    gave at one of the change's own earlier commits (`earlier`, read only when
    needed), and otherwise taken to be typed by hand and left, with a note.
    """
    base_cites, _ = find_citations(citing, base_text, ctx.resolver, ctx.wanted)
    head_cites, _ = find_citations(citing, head_text, ctx.resolver, ctx.wanted)
    if not base_cites or not head_cites:
        return [], []
    b_by: dict[int, list[Citation]] = {}
    h_by: dict[int, list[Citation]] = {}
    for c in base_cites:
        b_by.setdefault(c.lineno, []).append(c)
    for c in head_cites:
        h_by.setdefault(c.lineno, []).append(c)
    b_offs, h_offs = _line_offsets(base_text), _line_offsets(head_text)
    b_lines, h_lines = base_text.split("\n"), head_text.split("\n")
    fixes: list[Rewrite] = []
    notes: list[Problem] = []
    for h in hunks:
        if not h.b or not h.d:
            continue
        olds = [_numbers_blanked(b_lines[i - 1], b_offs[i - 1], b_by.get(i, []))
                for i in range(h.a, h.a + h.b)]
        news = [_numbers_blanked(h_lines[j - 1], h_offs[j - 1], h_by.get(j, []))
                for j in range(h.c, h.c + h.d)]
        sm = difflib.SequenceMatcher(None, olds, news, autojunk=False)
        for blk in sm.get_matching_blocks():
            for k in range(blk.size):
                i, j = h.a + blk.a + k, h.c + blk.b + k
                was, now = b_by.get(i, []), h_by.get(j, [])
                if (olds[blk.a + k] is None or not was or len(was) != len(now)
                        or any(b.target != n.target for b, n in zip(was, now))):
                    continue
                for cb, ch in zip(was, now):
                    if (ch.a, ch.b) == (cb.a, cb.b):
                        continue
                    want = _mapped_at(ctx, cb)
                    if want is None or (ch.a, ch.b) == want:
                        continue
                    if is_frozen(cb):
                        fixes.append(Rewrite(ch, want[0], want[1], why="frozen"))
                    elif any(_mapped_at(e, cb) == (ch.a, ch.b) for e in earlier()):
                        fixes.append(Rewrite(ch, want[0], want[1], why="renumbered"))
                    else:
                        notes.append(Problem(ch, Unmapped(
                            f"this change re-pointed it from {cb.a}, which the diff "
                            f"leaves at {want[0]}; taken as typed by hand and left",
                            advisory=True)))
    return fixes, notes


def _rewrite_text(text: str, rewrites: list[Rewrite]) -> str:
    out = text
    for r in sorted(rewrites, key=lambda r: -r.citation.start):
        out = out[:r.citation.start] + r.new_text(text) + out[r.citation.end:]
    return out


def run(root: Path, base: str, head: str | None = None, apply: bool = False,
        scope: str = "rails") -> Report:
    if scope not in ("rails", "all"):
        raise ReanchorError(f"--scope is rails or all, not {scope!r}")
    ctx = _context(root, base, head)
    if apply and ctx.head_sha is not None:
        if ctx.head_sha != _git(root, "rev-parse", "HEAD").strip():
            raise ReanchorError("--apply with --head needs --head to be HEAD: the "
                                "rewrite lands in the working tree")

    # First every candidate, file by file; the scope filter below needs the docs'
    # citations to recognise a paired pin in an ordinary test.
    found: dict[str, tuple[str, list[Rewrite], list[Problem]]] = {}
    problems: list[Problem] = []
    authored = 0
    frozen = 0
    repairs: dict[str, list[Rewrite]] = {}
    history: list[list[_Context]] = []

    def earlier() -> list[_Context]:
        if not history:
            history.append(_earlier_contexts(root, ctx))
        return history[0]
    citing_files = _citing_files(root, ctx.head_sha)
    texts = _read_texts(root, ctx.head_sha, citing_files)
    for citing in citing_files:
        text = texts.get(citing)
        if text is None or not any(b in text for b in ctx.wanted):
            continue
        cites, probs = find_citations(citing, text, ctx.resolver, ctx.wanted)
        problems.extend(probs)
        if not cites:
            continue
        base_text = _show(root, ctx.base_sha, citing)
        hunks = (_file_hunks(root, ctx.base_sha, ctx.head_sha, citing)
                 if base_text is not None and base_text != text else [])
        regions = EqualRegions(base_text, text, hunks)
        mine: list[Rewrite] = []
        mine_probs: list[Problem] = []
        for c in cites:
            if not regions.contains(c.start, c.end):
                authored += 1
                continue
            if is_frozen(c):
                frozen += 1
                continue
            res = _map_citation(ctx, c)
            if isinstance(res, Rewrite):
                mine.append(res)
            elif isinstance(res, Problem):
                mine_probs.append(res)
        found[citing] = (text, mine, mine_probs)
        if hunks:
            fixes, notes = _renumbered(ctx, citing, base_text or "", text, hunks, earlier)
            problems.extend(notes)
            if fixes:
                repairs[citing] = fixes
                authored -= len(fixes)

    doc_keys = {(c.target, c.a) for f, (_t, rws, prs) in found.items() if in_scope(f)
                for c in [r.citation for r in rws] + [p.citation for p in prs]}
    rewrites: list[Rewrite] = []
    left = 0
    per_file: dict[str, tuple[str, list[Rewrite]]] = {}
    for citing, (text, mine, mine_probs) in found.items():
        if scope == "all" or in_scope(citing):
            keep, keep_probs = mine, mine_probs
        else:
            keep = [r for r in mine if (r.citation.target, r.citation.a) in doc_keys]
            keep_probs = [p for p in mine_probs if (p.citation.target, p.citation.a) in doc_keys]
            left += len(mine) - len(keep)
            for p in mine_probs:
                if p not in keep_probs:
                    p.detail.advisory = True
                    keep_probs.append(p)
        problems.extend(keep_probs)
        # A number this change itself broke is repaired in every file, whatever the scope.
        keep = keep + repairs.get(citing, [])
        if keep:
            per_file[citing] = (text, keep)
            rewrites.extend(keep)

    for citing, (text, mine) in per_file.items():
        if citing.endswith(".py"):
            problems.extend(_bare_integer_pins(citing, text, mine))
    report = Report(ctx.base_sha, ctx.head_sha, sorted(set(ctx.modified) | set(ctx.gone)),
                    rewrites, problems, authored, sorted(ctx.gone), left_out_of_scope=left,
                    scope=scope, frozen=frozen)
    if apply:
        for citing, (text, mine) in per_file.items():
            path = root / citing
            if path.read_text(encoding="utf-8", errors="replace") != text:
                raise ReanchorError(f"{citing} changed while re-anchoring; rerun")
            path.write_text(_rewrite_text(text, mine), encoding="utf-8")
            report.files_written.append(citing)
    return report


#: A bare integer below this is never reported as a possible line pin: small numbers
#: are counts, indexes and sizes far more often than line numbers.
MIN_PIN_INTEGER = 100


def _bare_integer_pins(citing: str, text: str, rewrites: list[Rewrite]) -> list[Problem]:
    """Integers in test CODE that equal a line this run moves, inside the same function.

    A rail sometimes pins a line as a bare integer (`assert cited == [<N>]`,
    `lines[<N> - 1]`) beside the citation it checks. Nothing about a bare integer says
    it is a line number, so it is never rewritten; but when the same function also
    carries a citation of that number that this run moves, it is named — advisory —
    so the author can re-point it by hand instead of finding it 25 minutes into the
    suite.
    """
    import ast
    import io
    import tokenize
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    spans = [(n.lineno, n.end_lineno or n.lineno) for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]

    def scope_of(line: int) -> tuple[int, int] | None:
        inside = [sp for sp in spans if sp[0] <= line <= sp[1]]
        return min(inside, key=lambda sp: sp[1] - sp[0]) if inside else None

    moved: dict[tuple[tuple[int, int] | None, int], Rewrite] = {}
    for r in rewrites:
        for old, new in ((r.citation.a, r.new_a), (r.citation.b, r.new_b)):
            if old is not None and new != old and old >= MIN_PIN_INTEGER:
                moved[(scope_of(r.citation.lineno), old)] = r
    out: list[Problem] = []
    try:
        toks = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return []
    for tok in toks:
        if tok.type != tokenize.NUMBER or not tok.string.isdigit():
            continue
        line = tok.start[0]
        sc = scope_of(line)
        r = moved.get((sc, int(tok.string))) if sc is not None else None
        if r is None or r.citation.lineno == line:
            continue
        new = r.new_a if r.citation.a == int(tok.string) else r.new_b
        c = Citation(citing, line, 0, 0, r.citation.target, int(tok.string), None,
                     (0, 0), None, tok.line.strip()[:120], "integer")
        out.append(Problem(c, Unmapped(
            f"a bare integer in the same function as `{r.citation.text}`, which this run "
            f"moves to {new}; if it pins that line, re-point it by hand", advisory=True)))
    return out


def mechanical_lines(root: Path, base: str, head: str | None = None) -> dict[str, set[tuple[int, int]]]:
    """`{citing file: {(base line, head line)}}` for lines whose only change since `base`
    is their citations re-anchored to where the diff moved the cited lines.

    For a rail that grades the pointers a diff ADDS (`tests/test_skill_lint_size.py`'s
    authored-pointer node): a number this tool moved is the same claim about the same
    line it was at base, not one the round typed, so such a rail can tell the two apart
    — and keeps grading any number that does not match the map exactly. Every scope is
    considered: a line counts if it is what `--scope all` would have produced.
    """
    ctx = _context(root, base, head)
    out: dict[str, set[tuple[int, int]]] = {}
    if not ctx.modified:
        return out
    listing = _git(root, "diff", "--no-ext-diff", "--name-only", *_diff_range(ctx.base_sha, ctx.head_sha))
    for citing in listing.splitlines():
        if not any(fnmatch.fnmatchcase(citing, g) for g in CITING_GLOBS):
            continue
        base_text = _show(root, ctx.base_sha, citing)
        if base_text is None or not any(b in base_text for b in ctx.wanted):
            continue
        cites, _probs = find_citations(citing, base_text, ctx.resolver, ctx.wanted)
        rws = [r for r in (_map_citation(ctx, c) for c in cites) if isinstance(r, Rewrite)]
        if not rws:
            continue
        base_lines = base_text.split("\n")
        mapped_lines = _rewrite_text(base_text, rws).split("\n")
        pairs: set[tuple[int, int]] = set()
        for h in _file_hunks(root, ctx.base_sha, ctx.head_sha, citing):
            if not h.b or not h.d:
                continue
            old = base_lines[h.a - 1:h.a - 1 + h.b]
            mapped = mapped_lines[h.a - 1:h.a - 1 + h.b]
            sm = difflib.SequenceMatcher(None, mapped, h.new, autojunk=False)
            for blk in sm.get_matching_blocks():
                for k in range(blk.size):
                    i, j = blk.a + k, blk.b + k
                    if old[i] != mapped[i]:
                        pairs.add((h.a + i, h.c + j))
        if pairs:
            out[citing] = pairs
    return out


def format_report(rep: Report, applied: bool) -> str:
    lines = [f"reanchor: base {rep.base[:12]} -> {rep.head[:12] if rep.head else 'working tree'}; "
             f"{len(rep.changed)} changed file(s)"]
    verb = "rewrote" if applied else "would rewrite"
    for r in rep.rewrites:
        c = r.citation
        new = f"{r.new_a}" + (f"-{r.new_b}" if r.new_b is not None else "")
        old = f"{c.a}" + (f"-{c.b}" if c.b is not None else "")
        why = {"renumbered": "; an earlier commit of this change wrote that number and "
                             "the line has moved since",
               "frozen": "; frozen: the number is the record, so it goes back"}.get(r.why, "")
        lines.append(f"  {verb} {c.citing}:{c.lineno}: {c.target}:{old} -> :{new} ({c.form}{why})")
    for p in rep.problems:
        c = p.citation
        tag = "note" if p.detail.advisory else "UNMAPPED"
        lines.append(f"  {tag} {c.citing}:{c.lineno}: `{c.text}` -> {c.target}: {p.detail.reason}")
        if p.detail.old_text:
            lines.append(f"      old line: {p.detail.old_text.strip()[:160]}")
        if p.detail.new_text:
            for ln in p.detail.new_text.split("\n")[:4]:
                lines.append(f"      new text: {ln.strip()[:160]}")
    lines.append(f"reanchor: {len(rep.rewrites)} citation(s) {verb.split()[-1] if applied else 'to rewrite'}, "
                 f"{len(rep.blocking)} unmapped (re-point those by hand), "
                 f"{len(rep.problems) - len(rep.blocking)} note(s), "
                 f"{rep.skipped_authored} on lines this change wrote (left as written)"
                 + (f", {rep.left_out_of_scope} stale in ordinary tests' or modules' prose "
                    f"(left; --scope all moves them)" if rep.left_out_of_scope else "")
                 + (f", {rep.frozen} frozen (never moved; FROZEN_CITATIONS)" if rep.frozen else ""))
    return "\n".join(lines)


def default_base(root: Path) -> str:
    for ref in ("main", "origin/main"):
        proc = subprocess.run(["git", "merge-base", "HEAD", ref], cwd=root,
                              capture_output=True, text=True)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    raise ReanchorError("no --base given and no merge-base with main")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m scripts.automod.reanchor",
        description="Re-point path:NNN line citations in architecture/*.md, CLAUDE.md "
                    "and tests/ after a code change, from the diff's hunks.")
    ap.add_argument("--base", help="the commit the citations were written against "
                                   "(default: git merge-base HEAD main)")
    ap.add_argument("--head", help="the commit to re-anchor to (default: the working tree)")
    ap.add_argument("--apply", action="store_true", help="rewrite the files")
    ap.add_argument("--check", action="store_true",
                    help="dry run; exit 1 when a citation is stale or this change "
                         "left one unmappable")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    ap.add_argument("--scope", choices=("rails", "all"), default="rails",
                    help="rails (default): docs, CLAUDE.md, citation-rail tests and the "
                         "pins other files share with them; all: every citation in tests/ "
                         "and in source comments too")
    ap.add_argument("--root", default=None, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    try:
        root = repo_root(Path(args.root or os.getcwd()))
        base = args.base or default_base(root)
        rep = run(root, base, args.head, apply=args.apply, scope=args.scope)
    except ReanchorError as exc:
        print(f"reanchor: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(rep.as_dict(), indent=1) if args.json
          else format_report(rep, args.apply))
    if args.check and (rep.rewrites or rep.blocking):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
