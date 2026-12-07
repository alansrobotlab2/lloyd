#!/usr/bin/env python3
"""The membership tables of `architecture/autonomy-jobs.md`, checked against the fleet.

Why this file exists as a module rather than as a test helper: the doc claims a job's
schedule lives in its task file and its *membership* lives in two hand-typed tables — §The
functions' `| Function | Jobs | What it is for |` and the write-authority tier table
`| Tier | Jobs | |`. Four automod rounds (#1102, #2630 with #2631, #2813, #2881) have been
spent repairing the disagreement between those tables and the task-file directory, and
every one of them was opened **after** a suite went red. The reason the class recurs is a
selection detail: the only two nodes that read both sides carry `@live_vault`, and the
gate's mark expression (`scripts/automod/gate.py`, `TESTS_MARK_EXPR = "not live_vault and
not fault_injection"`) deselects them — deliberately, because a nightly that files a task
must not redden an unrelated author's round. So the first thing in the loop that ever reads
both sides is the promotion gate's own suite run, hours after the file landed.

This moves the check to the moment the fact is knowable: a writer has just put `NN-slug.md`
on disk, the id it used is either in each table or it is not, and the doc is one read away.
It reports that and appends one row so the drift has a start date. **It never refuses
anything** — a guard that withheld a task file would be a worse failure than the drift, and
the writer is not the doc's owner.

Two rules carried over from `tests/test_autonomy_jobs_doc_claims.py`, which now delegates
here rather than owning them:

* The **directory is the source of truth**, because the directory is what dispatches: the
  scheduler lists `~/obsidian/autonomy/*.md` and nothing else. A table row with no file
  behind it cannot run; a file with no row runs unseen.
* The retired exception is **read off the row**, never typed into a list. `#36`'s group row
  says `| #36 | … Retired 2026-09-23 …` and its file sits in `_archived/`. An allowlist here
  would be the same hand-maintained roster this check exists to replace, and a ghost could
  buy its way back by editing a list in code instead of writing a task file.

Run by a human or a nightly, and by the two task-file writers (`app/routers/autonomy.py`,
`agent_mcp/autonomy.py`). Nothing under `scripts/automod/` imports it for a verdict: a doc
behind by a day has never been a reason to stop a landing, and reading the drift journal
from a promotion or rollback path would make documentation gate execution.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sys
# Run by path (`python …/scripts/autonomy/jobs_membership.py`), which puts this file's own directory on
# `sys.path[0]` and not the checkout: without the insertion below, `app.data_root`
# raises `ModuleNotFoundError` and the reader silently never runs. Same reason as
# `scripts/skill_lint.py`'s insertion. (#3403)
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from app.data_root import vault_root  # noqa: E402

#: The doc whose tables are reconciled. Two levels above `scripts/autonomy/`, so it
#: resolves to the tree that is *running* — the live checkout in production, a round's
#: worktree inside one. Same rule as `validate_tasks.py`'s `DEFAULT_CONFIG`.
JOBS_DOC = Path(__file__).resolve().parents[2] / "architecture" / "autonomy-jobs.md"

#: The directory the scheduler dispatches from, mirrored from `agent_mcp.autonomy`'s
#: `AUTONOMY_DIR`. A writer passes its own module attribute instead of this constant, so a
#: caller that redirects its dir is honoured rather than a second hard-coded path.
DEFAULT_TASK_DIR = vault_root() / "autonomy"

#: The two headers the membership tables sit under, paired with the name a report calls
#: each by. Spelled exactly as the doc writes them, because `lines.index(header)` is how a
#: table is located: a reworded header raises `UnreadableDoc` loudly rather than parsing an
#: empty table and reporting a clean bill for a doc nobody can read.
FUNCTIONS_HEADER = "| Function | Jobs | What it is for |"
TIERS_HEADER = "| Tier | Jobs | |"
#: The two tables, as a report names them. The second element of each pair is the header
#: line `table_rows` locates the table by, spelled exactly as the doc writes it: a reworded
#: header raises `UnreadableDoc` loudly rather than parsing an empty table and reporting a
#: clean bill for a doc nobody can read.
FUNCTIONS_TABLE = "the functions table (`## The functions`)"
TIERS_TABLE = "the write-authority tier table"
TABLES: tuple[tuple[str, str], ...] = (
    (FUNCTIONS_TABLE, FUNCTIONS_HEADER),
    (TIERS_TABLE, TIERS_HEADER),
)

#: `NN-slug.md` — the scheduler's own convention (`validate_tasks.py` mirrors it), and the
#: only thing that makes a file a fleet member. `glob` does not recurse, so `_archived/`
#: contributes nothing, which is correct: an archived task is not a fleet member.
TASK_FILE_NAME = re.compile(r"(\d+)-.*\.md$")

#: A membership row that discharges its own id: `| #36 | … Retired 2026-09-23 …`.
#: Case-sensitive on purpose — *retired* and *archived* recur in prose narrating other
#: jobs' histories, and a row that merely mentions a retirement is not that row's own.
RETIRED_MEMBERSHIP_ROW = re.compile(r"^\| #(\d+) \|.*\b(?:Retired|Archived)\b", re.M)


class UnreadableDoc(ValueError):
    """The doc text handed in holds neither table header.

    Raised rather than returning empty lists: an empty parse is indistinguishable from a doc
    that is perfectly in sync, and every check in here would then report clean. The writers
    catch it and mark their report `unchecked`, which is never read as a pass.
    """


class TaskFilePath(Path):
    """The task file a writer just wrote, carrying that write's membership `report`.

    A `Path` subclass rather than a tuple or a dataclass because both writers already return
    a `Path` and their callers use it as one — `tests/test_autonomy_failure_alert.py` reads
    `path.read_text(...)` off the MCP writer's return and hands the same object to
    `_parse_task_file`. Changing the returned type would have withheld a capability that the
    report is supposed to travel beside. `report` is `None` on an update: the tables were not
    asked about, because the id was already on the fleet.
    """

    report: dict | None = None

    def __hash__(self) -> int:                    # Path defines __eq__, so hash follows it
        return Path.__hash__(self)


def reported(path: Path, report: dict | None) -> TaskFilePath:
    """`path` as a `TaskFilePath` with `report` attached."""
    out = TaskFilePath(path)
    out.report = report
    return out


def job_ids(text: str) -> list[str]:
    """The `#NN` job ids in a table cell or a stretch of prose, in the order written."""
    return [f"#{n}" for n in re.findall(r"#(\d+)", text)]


def as_id(task_id: object) -> str:
    """`102`, `"102"`, `102` and `"#102"` all name job 102."""
    s = str(task_id).strip()
    return s if s.startswith("#") else f"#{s}"


def table_rows(doc_text: str, header: str) -> dict[str, tuple[list[str], str | None]]:
    """Rows under `header`: `{first cell: (job ids, trailing count cell or None)}`."""
    lines = doc_text.splitlines()
    try:
        i = lines.index(header)
    except ValueError as exc:
        raise UnreadableDoc(
            f"no {header!r} header in the doc text, so its membership cannot be read"
        ) from exc
    out: dict[str, tuple[list[str], str | None]] = {}
    for line in lines[i + 2:]:                        # header, then the |---|---| rule
        if not line.startswith("|"):
            break
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        count = cells[-1] if re.fullmatch(r"\d+", cells[-1]) else None
        out[cells[0]] = (job_ids(cells[1]), count)
    return out


def named_ids(doc_text: str, header: str) -> list[str]:
    """Every id one membership table names, flattened, duplicates kept in order."""
    return [j for ids, _ in table_rows(doc_text, header).values() for j in ids]


def task_file_ids(task_dir: Path) -> set[str]:
    """The fleet as ids, read off `task_dir`'s filenames: `{#24, …, #97}`."""
    return {f"#{m.group(1)}"
            for m in (TASK_FILE_NAME.match(p.name) for p in Path(task_dir).glob("*.md"))
            if m}


def retired_named_ids(doc_text: str) -> set[str]:
    """Ids the doc discharges by its own row: `{#36}` in today's document."""
    return {f"#{n}" for n in RETIRED_MEMBERSHIP_ROW.findall(doc_text)}


def _by_num(ids) -> list[str]:
    return sorted(set(ids), key=lambda j: int(j[1:]))


def table_drift(named: list[str], live: set[str],
                retired: set[str]) -> tuple[list[str], list[str], list[str]]:
    """`(ghosts, unlisted, duplicated)` for ONE table's ids against `live`.

    Three ways a hand-typed roster lies about the fleet, kept as three lists so a message
    can say which one happened:

    - **ghost** — the table names an id with no live task file behind it, and that id's own
      membership row does not say it is retired. (#87 #88 #89, 2026-10-12.)
    - **unlisted** — a live task file whose id the table never names. (#91–#97, which ran
      for two weeks while the doc claimed its membership was complete.)
    - **duplicate** — the id appears twice in the table, so the roster claims the job holds
      the group twice.
    """
    named_set = set(named)
    return (_by_num(named_set - live - retired),
            _by_num(live - named_set),
            _by_num(j for j in named if named.count(j) > 1))


def membership_drift(doc_text: str,
                     task_dir: Path) -> tuple[list[str], list[str], list[str]]:
    """`(ghosts, unlisted, duplicated)` for the whole doc against the dispatch directory.

    Aggregated over both membership tables by `table_drift`: an id is a ghost if EITHER
    table names it with no file behind it, unlisted if EITHER table omits a live file, and
    duplicated if it is listed twice within any one table. This is the doc-level question —
    "does `architecture/autonomy-jobs.md` describe the fleet that dispatches?" — and the
    per-table answer stays available as `table_drift`, which is what
    `tests/test_autonomy_jobs_doc_claims.py`'s `_membership_drift` delegates to so the
    nightly reconciler, the two writers and `validate_tasks.py` cannot each hold a version
    of the rule.
    """
    live = task_file_ids(task_dir)
    retired = retired_named_ids(doc_text)
    ghosts: list[str] = []
    unlisted: list[str] = []
    duplicated: list[str] = []
    for _, header in TABLES:
        g, u, d = table_drift(named_ids(doc_text, header), live, retired)
        ghosts += g
        unlisted += u
        duplicated += d
    return _by_num(ghosts), _by_num(unlisted), _by_num(duplicated)


def missing_tables(doc_text: str, task_id: object) -> list[str]:
    """Which membership tables do NOT name `task_id`, by the name a report calls them by.

    Empty means the id is in both, which is the state every filing since the class was found
    has been missing. Raises `UnreadableDoc` if the text holds no table to check.
    """
    tid = as_id(task_id)
    return [name for name, header in TABLES if tid not in named_ids(doc_text, header)]


def doc_short_sha(text: str) -> str:
    """First 12 hex of the doc's sha256 — which revision the report was made against.

    A report is a statement about a hand-typed file, and the file moves under it: #2881
    edited both tables by hand the same morning it was filed. Without the sha a later reader
    cannot tell "the table was missing the id" from "the table has named it since Tuesday".
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def journal_path() -> Path:
    """`~/lloyd-data/_pipeline/arch-review/membership-drift.jsonl`, resolved when called.

    Off `app.paths.PIPELINE_DIR`, the 2026-09-22 rule for runtime state: it hangs off
    `DATA_ROOT`, so a round's worktree writes into its own gitignored `.lloyd-data` instead of
    into a commit, and a `rm -r` aimed at a checkout cannot reach it. Same directory as
    `AUTONOMY_DESCRIPTION_LEDGER_PATH` one line above it — a guard's witness, append-only.

    The name is spelled here rather than added to `app/paths.py` for a reason specific to this
    doc's neighbourhood: `architecture/autonomy-jobs.md` cites `app/paths.py` line numbers for
    symbols near the end of that file, `tests/test_autonomy_jobs_doc_claims.py` checks those
    citations against the bytes, and this item's own bound is that the doc goes untouched. One
    constant inserted there would have moved those numbers and forced a doc edit to keep the
    suite green — exactly the coupling this round is not here to renegotiate. Resolved inside
    the call so a test can redirect the journal and so importing this module does not drag
    `app.paths`' data-root resolution along.
    """
    from app import paths

    return paths.PIPELINE_DIR / "arch-review" / "membership-drift.jsonl"


# ── What the doc's PROSE claims about each job's parent (#4095) ────────────────────
#
# The two membership tables above reconcile ids; this reconciles *dependency sentences*.
# The doc has no `Depends on` column — dependency statements are prose, in §The wiring
# and in per-job sentences — and until now nothing compared one to the file it describes.
# The gap is #4095: §Measure's #82 passage states "it declares no `depends_on`, so a late
# #81 does not hold it" while `82-nightly-retrieval-eval.md:17` has declared
# `depends_on: 81` since the vault commit `a01fa34f` (2026-10-29), which is the inverse of
# runtime behaviour — `app/autonomy.py` reads `task.get("depends_on")` into
# `_dependency_refusal` and holds the child fail-closed (#558). `WIRING_EDGES` — `TEN_EDGES`
# until #4094, which gave it twelve pairs and dropped the count from its name — and
# `_diagram_edges()` read only the fenced wiring block, so the diagram stayed green over
# the wrong sentence, and the reconciling nodes that could have seen it are `@live_vault`.
#
# Scope deliberately parsed: the two shapes the class was filed with — the doc claims a job
# declares NO parent beside a file that declares one, and the doc states a parent the file
# does not state. Not parsed, and said so rather than silently: a fleet-wide count ("41 of
# the 53 tasks declare no dependency at all") names no id to attribute to, and a claim about
# an id with no task file is unverifiable — the ghost half belongs to `membership_drift`.

#: Everything from this heading on narrates edits to the doc rather than jobs. The
#: 2026-11-12 review entry quotes "`depends_on: 106`" precisely to record that no row states
#: it; parsed as a job description, that correction would report itself as a contradiction.
REVIEW_LOG_HEADING = re.compile(r"^## Review log\b", re.M)

#: `**#82 must pass no flags.**` — a paragraph's run-in header names the job the WHOLE
#: passage describes. It is the only thing that can attribute a pronoun-led claim at all:
#: "it declares no `depends_on`" carries no id, and the nearest id in that sentence is the
#: PARENT's (`#81`), so nearest-id attribution would have checked #81's file — which indeed
#: declares nothing — and passed over the one wrong sentence this class was filed for.
PASSAGE_SUBJECT = re.compile(r"^\*\*\s*#(\d+)\b")

#: `| #98 | daily | #24 | … |` — a per-job table row's first cell is its subject. Preferred
#: over an in-sentence id for the same reason: #98's row says "its `depends_on: 24` is an
#: ordering *statement* only, since #24 runs six times a day" three clauses after naming
#: #60, and nearest-id would attribute the claim to #60.
ROW_SUBJECT = re.compile(r"^\|\s*#(\d+)\s*\|")

#: `depends_on: 81` — the value the doc claims. The colon is what keeps a count out of the
#: parse: #51's row holds "84 `depends_on`, 23 `derived_from`", a tally of fact-edge TYPES.
CLAIMS_PARENT = re.compile(r"`?depends_on:\s*(\d+)`?")

#: `#83's own is `58`` — the doc's shorthand for a parent, at §Measure. Requiring the word
#: `is` and the backtick is what keeps a tally out of it: "after 68 days in which its own
#: `depends_on: 58`" must not be read as "#83's own is 68", and the gap class excludes a
#: period but not the newline, because that sentence wraps inside it.
CLAIMS_OWN_PARENT = re.compile(r"#(\d+)'s own\b[^.`]{0,12}is\s+`(\d+)`")

#: The two ways the doc says a job has no parent. The object must be a dependency word:
#: "Task #91 declares no `acceptance.objective_checks`" is the same verb over another field,
#: and `no `depends_on`` carries a colon guard so a claimed VALUE never reads as its absence.
CLAIMS_NO_PARENT = re.compile(
    r"\bdeclar\w*\s+no\b[^.]{0,40}?\b(?:depends_on|dependenc\w+|parent)s?\b"
    r"|\bno\s+`depends_on`(?!\s*:)", re.I)

#: `#91–#97` — a span written as a range. Left unexpanded, the endpoints alone get checked,
#: which is how a drift in the MIDDLE of a roster would hide.
RANGE_IDS = re.compile(r"#(\d+)\s*[–—-]\s*#(\d+)")

#: A `depends_on:` key with a numeric value, read from a task file's own front matter. A
#: present-but-blank one (`depends_on:`) is the doc's own way of saying "no parent", so it
#: is deliberately NOT a match here.
DEPENDS_ON_FIELD = re.compile(r"^depends_on:\s*(\d+)\s*$", re.M)

#: A markdown heading — the hash(es) MUST be followed by a space. `#NN` alone is not one, and
#: a wrapped paragraph line may well begin with an id: §Measure's #82 passage has "#3454,
#: whose test now reads…" at column 0 three lines above the sentence this check exists to
#: catch, so a `startswith("#")` test cut the passage in half, lost its `**#82 …**` subject
#: and passed over the drift.
HEADING_LINE = re.compile(r"^#{1,6}\s")

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class DependencyClaimDrift:
    """One sentence in the doc that disagrees with the task file it describes.

    `doc_claim` is what the prose asserts, normalised into the doc's own shape
    ("declares no `depends_on`" / "declares `depends_on: 106`"); `file_declares` is what the
    front matter says ("depends_on: 81", or "no depends_on field"). Both are strings because
    the two states a reader must compare are "absent" and "a number", and an `int | None`
    would make the absence look like the finding's own missing data rather than the fleet's.
    """

    job: str
    doc_claim: str
    file_declares: str
    line: int
    file: str = ""

    def describe(self) -> str:
        """The linter's line, minus the id prefix the caller adds."""
        return (f"DOC_DEPENDS: line {self.line} says it {self.doc_claim}, but "
                f"{self.file} declares {self.file_declares}")


def _doc_body(text: str) -> str:
    """The doc up to `## Review log` — the part that describes jobs, not its own edits."""
    m = REVIEW_LOG_HEADING.search(text)
    return text[: m.start()] if m else text


def _prose_units(text: str) -> list[tuple[int, str | None, str]]:
    """`(first_line, subject_id, text)` blocks a claim can be attributed within.

    A block is one paragraph, or one table row (rows are the doc's per-job prose too, and
    #98's `depends_on: 24` lives in a row). Headings are skipped — `## Measure: #60, #82,
    #70 …` is a section roster, not a claim about any of them — and so is everything inside
    a fenced block, which is where the wiring diagram's `#38 ─► #42` arrows live.
    """
    out: list[tuple[int, str | None, str]] = []
    buf: list[str] = []
    start = 1
    fence = False

    def flush() -> None:
        if not buf:
            return
        text = "\n".join(buf)
        m = PASSAGE_SUBJECT.match(text)
        out.append((start, f"#{m.group(1)}" if m else None, text))
        buf.clear()

    for i, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("```"):
            flush()
            fence = not fence
            continue
        if fence:
            continue
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        if stripped.startswith("|"):
            flush()
            m = ROW_SUBJECT.match(stripped)
            out.append((i, f"#{m.group(1)}" if m else None, stripped))
            continue
        if HEADING_LINE.match(stripped):
            flush()
            continue
        if not buf:
            start = i
        buf.append(stripped)
    flush()
    return out


def _sentences(text: str) -> list[tuple[int, int]]:
    """`(start, end)` offsets of sentence-ish spans within one block's text.

    Split on sentence-final punctuation followed by whitespace, which is what a markdown
    paragraph written by hand actually uses. Imperfect on an abbreviation, and harmless: a
    spurious split only shrinks the window a subject may be found in, and the passage
    subject still covers a claim left on its own.
    """
    out: list[tuple[int, int]] = []
    start = 0
    for m in _SENTENCE_END.finditer(text):
        out.append((start, m.start()))
        start = m.end()
    if start < len(text):
        out.append((start, len(text)))
    return out


def _claim_ids(text: str) -> list[str]:
    """Every `#NN` in a stretch of prose, with `#91–#97` spans expanded."""
    out = [f"#{n}" for n in re.findall(r"#(\d+)", text)]
    for lo, hi in RANGE_IDS.findall(text):
        out += [f"#{n}" for n in range(int(lo), int(hi) + 1)]
    return out


def _front_matter(text: str) -> str:
    """The YAML block between a task file's two `---` fences, or the whole text."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return text
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "\n".join(lines[1:i])
    return "\n".join(lines[1:])


def declared_parents(task_dir: Path) -> dict[str, tuple[str, str | None]]:
    """`{#82: ("82-nightly-retrieval-eval.md", "81"), …}` over one task-file directory.

    Every `NN-*.md` is in the map, its parent either a digit string or None, because "the
    file declares no parent" is itself an answer the doc can contradict. A file that cannot
    be read is left out rather than guessed at: an unreadable file is the linter's
    `UNPARSEABLE` class, and inventing a parent here would report a doc drift over it too.
    """
    out: dict[str, tuple[str, str | None]] = {}
    for p in sorted(Path(task_dir).glob("*.md")):
        m = TASK_FILE_NAME.match(p.name)
        if not m:
            continue
        try:
            fm = _front_matter(p.read_text(encoding="utf-8"))
        except OSError:
            continue
        d = DEPENDS_ON_FIELD.search(fm)
        out[f"#{m.group(1)}"] = (p.name, d.group(1) if d else None)
    return out


def _claim_job(subject: str | None, sentence: str, block: str, sent_start: int,
               sent_pos: int) -> str | None:
    """Which job a claimed parent belongs to, or None when the text does not say.

    The block subject WINS, because #98's membership row reads "its `depends_on: 24` is an
    ordering *statement* only, since #24 runs six times a day" one clause after naming #60 —
    nearest-id would hand #98's parent to #60, whose file declares no parent, and report a
    drift that is a parsing error. With no subject it is the nearest `#NN` preceding the
    value inside the sentence, and failing that inside the block: §The wiring's "#98 is
    still the only one that declares a parent without being drawn: `depends_on: 24`" resolves
    from its own clause. Neither, and the claim is not this check's to make — a guess here
    would report drift the doc never stated.
    """
    if subject:
        return subject
    before = re.findall(r"#(\d+)", sentence[:sent_pos])
    if not before:
        before = re.findall(r"#(\d+)", block[:sent_start + sent_pos])
    return f"#{before[-1]}" if before else None


def dependency_claim_drift(doc_text: str, task_dir: Path) -> list[DependencyClaimDrift]:
    """Per-job `depends_on` sentences in the doc that the task files contradict.

    Pure over `(doc text, task directory)`: no journal, no vault constant, no network, so a
    fixture doc beside a fixture directory grades it inside the gate — the reason #2895's
    `membership_drift` was extracted the same way. Returns one entry per contradicting
    claim, sorted by job id, each naming the job, what the doc claims, what the file
    declares and the doc line to fix.

    Attribution, which is the whole design (see `PASSAGE_SUBJECT`): a block subject — a
    `**#82 …**` run-in or a `| #98 |` row — wins; then the nearest id preceding the claim
    inside its sentence; then the nearest anywhere before it in the block. A block with no
    subject and no preceding id yields no claim, because a guess here would report drift
    that is not there. An "absent" claim (`CLAIMS_NO_PARENT`) attributed to a block subject
    is checked against THAT job only, and one attributed to a sentence's ids skips any id the
    same sentence credits with a parent — §Measure's "#70's findings … reach #83 … there is
    no `depends_on` between them, and #83's own is `58`" must not accuse #83 of the absence
    its own clause denies.
    """
    declared = declared_parents(task_dir)
    findings: list[DependencyClaimDrift] = []
    for block_line, subject, block in _prose_units(_doc_body(doc_text)):
        for s, e in _sentences(block):
            sentence = block[s:e]
            credited: set[str] = set()

            for m in CLAIMS_PARENT.finditer(sentence):
                job = _claim_job(subject, sentence, block, s, m.start())
                if job is None or job not in declared:
                    continue
                credited.add(job)
                name, parent = declared[job]
                if parent != m.group(1):
                    findings.append(DependencyClaimDrift(
                        job=job,
                        doc_claim=f"declares `depends_on: {m.group(1)}`",
                        file_declares=(f"depends_on: {parent}" if parent
                                       else "no depends_on field"),
                        line=block_line + block.count("\n", 0, s + m.start()),
                        file=name))

            for m in CLAIMS_OWN_PARENT.finditer(sentence):
                job = f"#{m.group(1)}"
                credited.add(job)
                if job not in declared:
                    continue
                name, parent = declared[job]
                if parent != m.group(2):
                    findings.append(DependencyClaimDrift(
                        job=job,
                        doc_claim=f"declares `depends_on: {m.group(2)}`",
                        file_declares=(f"depends_on: {parent}" if parent
                                       else "no depends_on field"),
                        line=block_line + block.count("\n", 0, s + m.start()),
                        file=name))

            if not CLAIMS_NO_PARENT.search(sentence):
                continue
            # An absence is checked against the block's subject when it has one — the only
            # way to catch "it declares no `depends_on`", which names no id and whose
            # nearest preceding id is the PARENT's — and otherwise against every id the
            # sentence carries, except one the same sentence credits with a parent.
            absent = ([subject] if subject
                      else [j for j in dict.fromkeys(_claim_ids(sentence))
                            if j not in credited])
            for job in absent:
                if job is None or job not in declared:
                    continue
                name, parent = declared[job]
                if parent is None:
                    continue
                findings.append(DependencyClaimDrift(
                    job=job, doc_claim="declares no `depends_on`",
                    file_declares=f"depends_on: {parent}",
                    line=block_line + block.count("\n", 0, s), file=name))
    return sorted(findings, key=lambda f: (int(f.job[1:]), f.line))


def report_at_filing(task_id: object, *, task_dir: Path | None = None,
                     doc: Path | None = None, file_name: str = "",
                     journal: Path | None = None) -> dict:
    """What the two membership tables say about a task file that was just CREATED.

    Reads the doc once, names the tables that omit `task_id`, and — when there is one, which
    is every filing that has happened since the class was found — appends exactly ONE row to
    the drift journal, so the drift has a start date. A filing that both tables already name
    reports the emptiness and writes nothing: the journal's subject is drift, and a row per
    filing would make `wc -l` count filings instead of problems.

    It cannot refuse a write, and every failure inside it is a field in the returned dict:

    * `tables_missing` — the names from `TABLES` that do not list the id.
    * `unchecked` — present when the doc could not be read or holds no table, in which case
      `tables_missing` holds BOTH names. An unchecked value is never a passing value, so it
      is spelled out rather than reported as clean.
    * `journal` / `journal_error` — where the row went, or why it did not.
    """
    task_dir = Path(task_dir) if task_dir else DEFAULT_TASK_DIR
    doc_path = Path(doc) if doc else JOBS_DOC
    out: dict = {"task_id": as_id(task_id), "file": file_name,
                 "tables_missing": [], "row_written": False}

    try:
        text = doc_path.read_text(encoding="utf-8")
    except OSError as exc:
        out["tables_missing"] = [name for name, _ in TABLES]
        out["unchecked"] = f"{doc_path} unreadable: {type(exc).__name__}: {exc}"
        return out
    try:
        out["tables_missing"] = missing_tables(text, out["task_id"])
    except UnreadableDoc as exc:
        out["tables_missing"] = [name for name, _ in TABLES]
        out["unchecked"] = str(exc)
        return out

    out["doc_short_sha"] = doc_short_sha(text)
    if not out["tables_missing"]:
        return out

    row = {"task_id": out["task_id"], "file": file_name,
           "tables_missing": out["tables_missing"], "doc_short_sha": out["doc_short_sha"],
           "ts": datetime.now(timezone.utc).isoformat()}
    try:
        path = Path(journal) if journal else journal_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        out["journal"] = str(path)
        out["row_written"] = True
    except Exception as exc:  # noqa: BLE001 — a journal that will not open is a field too
        out["journal_error"] = f"{type(exc).__name__}: {exc}"
    return out


# ── the census sentence: the doc's two hand-typed figures (#4962) ────────────

#: The two expressions the board is counted with, spelled as the live census node spells
#: them (see `_census_counts` for the node's address and the one place its behaviour is
#: deliberately improved on). Module-level and named so that a reader checking the doc's
#: figures by hand reads the same two expressions the code uses, and so the tests that
#: seed a fixture board assert against the counting rule rather than a third typing of it.
#: `TASK_FILE_PREFIX` is the id-prefix half of this module's `TASK_FILE_NAME`.
TASK_FILE_PREFIX = re.compile(r"^([0-9]+)-")
SKILL_NAME_LINE = re.compile(r"^skill_name:\s*(\S+)")

#: The sentence whose two figures rot. `architecture/autonomy-jobs.md`'s orphaned-skill
#: claim states them by hand — "`skill_name` returns 59 values across the 59 id-prefixed
#: task files (measured 2026-12-06)" — and the second figure is a count of every task file
#: the scheduler has ever been given, so it is stale from the moment the next one lands.
#: The only node that re-derives the pair,
#: `tests/test_autonomy_jobs_doc_claims.py::test_the_orphan_skill_claim_still_matches_the_live_board`,
#: carries `@live_vault`, which `scripts/automod/gate.py`'s `TESTS_MARK_EXPR` deselects: a
#: round cannot be stopped for the drift, and the first thing in a day that reads both
#: sides is a nightly. That is how the sentence went stale behind a landing three times
#: (#4727, #4737, #4917), twice arriving through `automod_vault_land` — the route that
#: never reaches `report_at_filing` at all.
#:
#: Matched over WHITESPACE-FLATTENED text for the reason the live node flattens
#: (`tests/test_autonomy_jobs_doc_claims.py::_flat`): the real sentence wraps after
#: `across the` at `architecture/autonomy-jobs.md:1244-1245`, so a raw-line match finds
#: nothing there — and "found nothing" is precisely the false negative this constant
#: exists to avoid.
SKILL_CENSUS_SENTENCE = re.compile(
    r"returns (\d+) values across the (\d+) id-prefixed task files")


def _flat_census_text(text: str) -> str:
    """Doc prose with every run of whitespace collapsed to one space.

    The same transformation the live node applies to the same sentence, for the same
    reason: markdown wraps a paragraph at the author's column, and a claim spanning two
    source lines is still one claim.
    """
    return re.sub(r"\s+", " ", text or "")


def _census_counts(d: Path) -> dict:
    """Count the board `d` the one way it is counted: `files`, `task_files`, `declared`.

    Every `*.md` in `d` counts in `files` — dotfiles and directories not at all, and
    `_archived/` is never entered, so a retired task is not a fleet member. A TASK file is
    one whose NAME begins `<digits>-`; that is the minter's convention (`TASK_FILE_NAME`)
    and the node's (`re.match(r"\\d+-", p.name)`). `declared` is the number of DISTINCT
    values taken from a line that STARTS `skill_name:` anywhere in those `*.md` files —
    scanned across every file, not only the id-prefixed ones, exactly as the node reads it.

    Verbatim the rule of
    `tests/test_autonomy_jobs_doc_claims.py::test_the_orphan_skill_claim_still_matches_the_live_board`,
    and the only other place it may be spelled, for the reason this whole module was
    extracted: the membership tables are reconciled through one `table_rows` because two
    parsers drift, and a second counting rule is the same mistake wearing a different hat.
    The ONE deliberate deviation: `SKILL_NAME_LINE` is matched with a guard, so a task file
    whose `skill_name:` has no value contributes nothing here, where the node raises
    `AttributeError` on it. A board that cannot be counted is not a board whose census
    agrees.
    """
    files = sorted(p for p in Path(d).iterdir() if p.suffix == ".md")
    task_files = [p for p in files if TASK_FILE_PREFIX.match(p.name)]
    declared: set[str] = set()
    for p in files:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue                          # unreadable file: it counts, it declares nothing
        for ln in text.splitlines():
            if ln.startswith("skill_name:"):
                m = SKILL_NAME_LINE.match(ln)
                if m:
                    declared.add(m.group(1))
    return {"files": len(files), "task_files": len(task_files),
            "declared": len(declared)}


def skill_census(text: "str | None", d: Path) -> dict:
    """Read the doc's two census figures against the board `d` actually holds.

    Pure over (doc text, task dir): no journal row, no writes, no live path resolved —
    which is what lets the linter, the landing door and a fixture all ask the same
    question in the same words.

    `status` is one of three words, and the third is not the first:

      * `"ok"` — the sentence matched and both figures equal the re-derivation.
      * `"drift"` — it matched and at least one figure does not. `stated_declared` /
        `stated_files` are what the doc claims; `declared` / `task_files` what `d` holds.
      * `"unchecked"` — the read could not run, so NOTHING was established. A doc that
        could not be read (`text is None`, the caller's `OSError` path), a doc holding no
        such sentence, and a board that is not a directory each land here. Agreement is
        never the answer to a question that was not asked: a caller that read
        `"unchecked"` as `"ok"` would report a doc whose sentence had been deleted as a
        doc in sync with a board it never counted.

    A doc that makes no census claim at all still returns `"unchecked"`, and it is the
    CALLER that decides whether that is worth printing —
    `validate_tasks.doc_membership_warnings` prints only on `"drift"`, because a fixture
    board with no such sentence is a fixture, not a finding.
    """
    if text is None:
        return {"status": "unchecked", "stated_declared": None, "stated_files": None,
                "declared": None, "task_files": None, "files": None,
                "why": "the doc could not be read"}
    d = Path(d)
    if not d.is_dir():
        return {"status": "unchecked", "stated_declared": None, "stated_files": None,
                "declared": None, "task_files": None, "files": None,
                "why": f"no task directory at {d}"}
    counts = _census_counts(d)
    m = SKILL_CENSUS_SENTENCE.search(_flat_census_text(text))
    if not m:
        return {"status": "unchecked", "stated_declared": None, "stated_files": None,
                **counts,
                "why": "no 'returns (N) values across the (M) id-prefixed task files' "
                       "sentence in the doc"}
    stated_declared, stated_files = int(m.group(1)), int(m.group(2))
    drift = (stated_declared != counts["declared"]
             or stated_files != counts["task_files"])
    return {"status": "drift" if drift else "ok",
            "stated_declared": stated_declared, "stated_files": stated_files,
            **counts, "why": ""}


def census_advisory(census: dict, *, doc: Path) -> str:
    """The one sentence both surfaces print for a drifting census; "" for anything else.

    One definition shared by `validate_tasks.doc_membership_warnings` and the landing door
    in `scripts/automod/vault_round.py`, so the nightly's line and a land's advisory cannot
    describe the same drift in two ways and only one of them teaches the fix. It names all
    four numbers — what the doc claims and what the board re-derives — because a warning
    that says only "the census is stale" sends a reader to re-derive the census by hand,
    which is the thing the sentence itself already tells them how to do.

    The doc is named WITHOUT a trailing colon: `tests/test_validate_tasks_linter.py` locates
    a membership warning by the substring `".md: "`, and a code-first line carrying one in
    its own prose would be filed under a code it does not hold.
    """
    if census.get("status") != "drift":
        return ""
    return (f"DOC_SKILL_CENSUS: {_doc_display(doc)} says `skill_name` returns "
            f"{census['stated_declared']} values across the {census['stated_files']} "
            f"id-prefixed task files, but the board re-derives {census['declared']} "
            f"declared values across {census['task_files']} of them. Both figures are "
            "hand-typed: retype BOTH in that one sentence, keep its `measured <date>` "
            "stamp and its single statement, or leave them wrong and this line in every "
            "report until a human does.")


def _repo_root() -> Path:
    """The checkout this module sits in. Only used to print a doc path short — the
    counting rule never reads it, so a wrong value here cannot move a figure. In a round's
    worktree this is the worktree's own copy, which is the right one to name in a line that
    reader will go and open.
    """
    return Path(__file__).resolve().parents[2]


def _doc_display(doc: Path) -> str:
    """How to name the doc in a line a person reads: repo-relative when it is in the repo."""
    p = Path(doc)
    try:
        return str(p.resolve().relative_to(_repo_root()))
    except (OSError, ValueError):
        return p.name
