"""arch-review — one architecture review unit per real session, and the doc edits itself.

`architecture/` was hand-curated on 2026-09-11 — a set of top-level docs, a crop
of them retired into the gitignored `.archive/`, and an `index.md` that lists what
was left. How large that set was, and how large it is now, is **not repeated
here**: `doc_slugs` globs `architecture/*.md` and that glob is the authority, and
the corpus size is pinned as `ARCH_DOC_SURFACE` in
`tests/test_architecture_coverage_doc_claims.py` — the same rule
`architecture/arch-review.md` §1 states for its own page, for the reason it
states it: a remembered count is read as current long after it stopped being
true. What became of the retired ones is git's record, not this checkout's — see
`EXCLUDED_DIRS` and `doc_slugs`, and for the prose §1 of that doc.

Nothing kept the corpus honest from there. A few `tests/test_*_doc_claims.py`
pinned numbers into the docs they covered; `agent_mcp/memory_ops.py:12` cites a
doc that no longer exists; the measured tables in `autonomy-jobs.md` and
`workers-jobs.md` are snapshots of one afternoon. A doc that has drifted is worse
than no doc, because it is read as current.

This source is Alan's shape: a picklist of subjects with a last-run date, and
the oldest line gets one real session that reviews the architecture **and** the
code, edits the doc itself, and files everything else as backlog items.

Two kinds of unit, because the docs are not all the same shape:

* a **doc** — any top-level `architecture/*.md`, reviewed whole; and
* a **group** — one functional section of `autonomy-jobs.md` or
  `workers-jobs.md`. Those two docs group the unattended fleet by what its
  members are *for* (seven autonomy functions, four worker families), and a
  function is a review unit of its own: who may write, which consumer does not
  exist, which edges cross groups, which defect three members share. One
  session over an 824-line doc answers none of those; one session over
  "Distil" answers all four.

Three properties decide whether this is safe, and they are the whole module:

* **A review edits a scratch checkout, and only a commit reaches production**
  (#1462). `~/lloyd` is the running tree, so a saved file is a deploy; until
  2026-09-25 the turn edited it in place, and a half-rewritten doc sat live —
  embedded by qmd, recallable, dirt in the landing path — for the whole turn,
  stranded by any backend death. Now `execute` cuts a detached worktree at live
  HEAD under the automod state dir (never `~/lloyd-work`, where autocode counts
  worktrees as open rounds) and hands the turn that path as `Repository:`. The
  worktree is removed in a `finally`, and one a killed backend left behind is
  swept on the next tick. `Write` is denied — the doc already exists and
  `Edit` is the only verb needed. Every other path the turn touched in the
  worktree is recorded and reverted. The vault and the live tree are the two
  trees this source may **not** revert from a path-diff, because both have
  writers besides the unit, and in each the turn's OWN writes — the entries its
  session left in the per-turn change ledger — are reverted file by file, the
  ledger refusing any file that moved since the turn wrote it, while everything
  else that appeared or changed there (a research note the worker settled
  mid-turn, a nightly, a human, a Bash write the ledger never saw) is reported,
  never reverted (#5168: the vault was reverted off a `git status` baseline, and
  that unlinked untracked notes and `git checkout`'d tracked files no review had
  written). In the vault `backlog/` is outside the watch because its filings
  belong there, and a path that was *already* dirty is reported by content hash
  rather than reverted, because somebody else is mid-edit on it. What a
  `git status` watch can never see is an
  **ignored** path, so the tools that write one (`fact_*` under `_pipeline/`,
  `memory_*`) are denied outright rather than swept. The doc's own diff is
  bounded (`max_delta_lines`, `max_shrink_pct`, front matter intact) and a
  group's diff must land inside its own section. Whatever survives all of
  that, the **source** commits onto live `main` — under the automod lock, and
  only while the live doc (HEAD, index and working tree) still holds the blob
  the review started from; a doc that moved under the review is a
  `commit_conflict`, never an overwrite. A commit a drain or the lock holds
  off keeps the reviewed content in the state dir, not as dirt on live, and
  the next tick commits it. The model never runs `git`.
* **A finding is filed, not fixed.** The turn may change one doc and nothing
  else. A skill with a phantom tool name, an unbounded autonomy step, a dead
  consumer: those become `arch-review` drafts, tagged `spawned-by-review`, and
  their ids are verified on disk before the ledger records them.
* **The picklist is the scheduler.** A unit whose last doc edit a bound refused
  leads, then never-reviewed, then oldest `last_reviewed_at`, docs before groups
  on a tie. A unit rests `review_interval_days` after a review; three failed
  attempts park it. The one exception is a doc edit a bound refused: the rail
  discards the edit, and must not also discard the correction — the content is
  kept under `arch-review-rejected/`, the row names the kept file and the bound
  verbatim, and the unit is due again in four days, for at most two refusals
  running before the ordinary cadence reasserts itself (#3338: the refused
  Ingest edit of 2026-09-25 was thrown away outright, and the unit next ran 30
  days later). There
  is no churn trigger and no backoff — the picklist is read from disk at call
  time, and at `daily_max` 4 a board this size is a first pass in about a
  week, then a month's rest per unit. No count is written down anywhere: the
  first one went stale the moment this module's own doc joined the picklist
  it describes, which is exactly the drift the pass exists to find.

The tag asymmetry in step 3 of the plan is the one thing to hold in mind when
reading `scripts/automod/backlog.py` beside this: `spawned-by-review` is merged
at write time and expired at 30 days like every other loop-filed item, and is
deliberately **not** quarantined. Quarantine asks "can this item answer the
staleness question?", and a review finding can: it describes the tree as of one
commit, and single triage is exactly the pass that should judge it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from app.paths import LLOYD_HOME, VAULT_ROOT
from workers.queue import WorkQueue, QueueItem
from workers.sources._common import (
    WORKER_AUTOMOD_BAN, DrainActive, TurnTimeout, run_prompt_in_session,
)

logger = logging.getLogger("lloyd-workers.arch-review")

NAME = "arch-review"
#: Between `youtube-digest` (60) and `backlog-cluster` (65). A review is
#: routine maintenance: it must not delay an automod round or a digest, and it
#: should still get a slot before the night's clustering.
DEFAULT_PRIORITY = 62
#: It holds a session for up to an hour reading a 1800-line doc and the code it
#: names, so the pool's KV gate must hold it while the primary is under
#: pressure. `tests/test_kv_gate.py` pins the long-lived set.
LONG_LIVED = True

#: Where the picklist lives, relative to the repo root.
ARCH_DIRNAME = "architecture"
#: Reviewed docs are the top-level ones only. A retirement is a **deletion** —
#: `git rm architecture/<slug>.md` — and its archive is git history: the doc is
#: read back from the deletion commit's parent, never out of a directory. So
#: `architecture/.archive/` is NOT where a retired doc goes, and here it is
#: **absent and holds nothing tracked**: only five copies were ever added to git
#: (`412a8012`), and `f80c9d00` is the commit that untracked all five; the other
#: retirements never had a tracked copy. The filter is not a description of that
#: tree but a guard on a future one — `.gitignore` keeps the
#: `/architecture/.archive/` rule, so the directory may be recreated at any time
#: (by a hand that still believes the old route), and a future `rglob` would
#: then offer a doc retired *for being wrong* — the one review with no possible
#: value.
EXCLUDED_DIRS = (".archive",)

DOC_STATUSES = ("current", "stale", "superseded", "aspirational")
#: A doc's verdict says whether the prose is true. A group's says whether the
#: grouping still holds — `split` when one function has become two, `merge`
#: when two are really one, `move` when a member belongs elsewhere.
GROUPINGS = ("holds", "split", "merge", "move")
#: What the model answers when there is no grouping question — a doc unit. The
#: schema carries it as a string rather than a nullable, for the reason
#: `GROUP_TRIAGE_SCHEMA` uses `item_id: 0`: guided decoding is steadier over a
#: flat enum than over an `anyOf` with null, and the parser maps it back.
GROUPING_NONE = "none"

REVIEW_TAG = "arch-review"
SPAWN_TAG = "spawned-by-review"

#: What a review turn may not touch. It keeps `Bash` — there is no bundle, so
#: `git log --since` on the paths a doc names and `curl` on the health routes
#: are how it checks a claim against the live system — and `Edit`, which is the
#: job. `Write` is denied because the doc exists; a new file is either a
#: finding to file or a stray write to revert. `Task` is denied because a
#: subagent's writes land on the parent's turn and this turn's writes are
#: bounded by a diff the source inspects.
DISALLOWED: tuple[str, ...] = (
    *WORKER_AUTOMOD_BAN,
    "Task", "Write",
    "vault_write",
    # The memory surface writes `~/obsidian/lloyd/MEMORY.md` and `USER.md`, and
    # the fact surface writes `_pipeline/vault-derived/facts/**` plus
    # `kg.sqlite`. Both were reachable because `DISALLOWED` subtracts from the
    # whole chat toolbox rather than granting from nothing (#709), and neither
    # is any part of reviewing a document.
    #
    # The fact half is why this list is load-bearing rather than belt-and-
    # braces: `_pipeline/` is gitignored (`.gitignore:25`), and `git status`
    # does not report ignored paths at all. The vault watch in `revert_strays` is
    # structurally incapable of seeing a fact write, so denying the tool is
    # not a second line of defence there — it is the only one.
    "memory_add", "memory_remove", "memory_replace",
    # `fact_resolve` became a pure read on #1326 and the marking moved to
    # `fact_resolve_apply`; both stay denied, since only the second one still
    # writes and a stale name here costs nothing.
    "fact_add", "fact_relate", "fact_invalidate", "fact_resolve",
    "fact_resolve_apply",
    "http_request",
    "browser_evaluate", "browser_fill", "browser_click",
    "browser_press", "browser_cookies", "browser_drag", "browser_select",
    "autonomy_write_task", "autonomy_delete_task", "autonomy_run_task",
    "autonomy_config", "autonomy_config_set",
    "research_propose", "research_next", "research_complete",
    "graph_refresh",
)

#: The one vault prefix this source is blind to, because writing there is the
#: job. Everything else in the vault is watched — and watched means REPORTED: a
#: vault path that appeared or changed during the unit is booked and left on
#: disk (`revert_strays`), so nothing here deletes it.
#:
#: This was `("skills", "autonomy")` — an allowlist of the two directories the
#: prompt talks about — which left `lloyd/MEMORY.md`, `knowledge/`, `projects/`
#: and the rest of the vault unwatched (#709). Naming what is *exempt* rather
#: than what is *guarded* is the difference between a watch that covers what
#: somebody thought of and one that covers what exists: a directory added to
#: the vault next month is watched by default instead of silently not being.
VAULT_UNSWEPT_PREFIXES = ("backlog/",)

#: The reason a vault `autonomy/` path is reported under its own label rather
#: than the generic one: not a directory that is exempt from the watch, but a
#: directory whose *writes belong to another process*. `autonomy/<id>-*.md` is
#: the autonomy scheduler's own bookkeeping —
#: `autonomy.run_task` stamps `last_run`/`last_attempt`/`next_run`/`updated` and
#: appends the Activity Log line there when a run finishes — and a review turn
#: that reverts it silently un-runs the run.
#:
#: The path-diff decides by comparing the SET of dirty paths at turn end against the
#: set at turn start, so a file that was clean at start and dirty at end is a
#: stray by construction — which is exactly the normal case for a task file,
#: because the nightly `autonomy-data-pipeline` pre-flight commits it before the
#: turn opens. #915 covered the mirror case (already-dirty paths are reported,
#: not reverted); this is the one that bit: task #82's success stamped the file
#: at 13:07:04Z on 2026-09-20, the `doc:skills` turn closed 48 s later and
#: `git checkout --`'d it back to the previous night, `next_run` fell due 27 s
#: after the run finished, and the task dispatched a second time. Ten
#: `autonomy/*` paths were swept across 09-13/09-18/09-20, five of them a hard
#: `checkout` (tasks 24, 30, 58, 76, 82).
#:
#: Sparing is not blindness: `revert_strays` still reports the path, with an
#: action that is not `checkout`, so a worker that really did edit a task file
#: (#724) is still visible in the run record and on the ledger.
SCHEDULER_OWNED_VAULT_PREFIXES = ("autonomy/",)

#: The action booked for a vault path that changed during the unit and is not
#: named by the unit's own change ledger. Both strings begin `reported`, so one
#: `startswith` answers "did the sweep leave this alone?" — and it always does:
#: the vault is watched, never swept, because the one vault path this source can
#: prove it wrote is the one its change ledger names (see `revert_strays`,
#: `REPORTED_SCHEDULER_STRAY` for the reason-carrying variant).
REPORTED_VAULT_STRAY = "reported (changed in the vault during the turn; not reverted)"
REPORTED_SCHEDULER_STRAY = "reported (scheduler-owned; not reverted)"

#: Defaults for every knob, so a source config that predates a key still runs.
DEFAULT_REVIEW_INTERVAL_DAYS = 30
DEFAULT_RETRY_SPACING_SECONDS = 6 * 3600
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_DAILY_MAX = 4
DEFAULT_MAX_OPEN_ITEMS = 25
DEFAULT_SPAWN_CAP = 1
DEFAULT_MAX_DELTA_LINES = 400
DEFAULT_MAX_SHRINK_PCT = 30
DEFAULT_MAX_TURNS = 90
DEFAULT_BATCH = 2
#: A doc past this many lines is read in sections rather than in one call.
BIG_DOC_LINES = 600

STATE_FILENAME = "arch_review.json"
#: Where the review turn's scratch checkouts live, under the automod state dir.
#: NOT `~/lloyd-work`: that is the loop's root, where autocode counts `SM_*`
#: and `review_*` worktrees as open rounds (`autocode._loop_worktrees`).
WORKTREE_DIRNAME = "arch-review-worktrees"
#: Reviewed doc content waiting for a commit a drain or the lock held off.
PENDING_DIRNAME = "arch-review-pending"
#: Reviewed doc content whose live doc moved under the review — kept, so a
#: human can read what the review wanted, and never written over live.
CONFLICT_DIRNAME = "arch-review-conflicts"
#: The doc content a bound refused (#3338). `check_doc_bound` throwing the whole
#: edit away is the correct rail; throwing away the *correction* with it was not,
#: and the two were indistinguishable — the Ingest group's edit of 2026-09-25 was
#: refused for one hunk, nothing of it survived the deleted worktree, and the
#: unit next ran exactly 30 days later. Kept here, and never written live.
REJECTED_DIRNAME = "arch-review-rejected"
#: How long a unit whose doc edit a bound refused rests before it is offered
#: again. Four days rather than `review_interval_days`: the correction exists and
#: was lost, which is not the state a full rest is for.
REJECT_REST_SECONDS = 4 * 86400
#: How many refusals in a row get that shortened rest. 49 units sit against
#: `daily_max: 4` and `batch: 2`, so an uncapped shortened rest would hand one
#: permanently-uncorrectable unit two of four daily slots until its interval
#: elapsed anyway, and still never land the doc. After this many, the ordinary
#: cadence is back in force.
MAX_REJECT_REQUEUES = 2
#: How many keeper files ONE unit may leave standing in EITHER keeper dir above.
#: Both writers save a whole copy of the doc — a conflict keeper is a fresh file
#: per HEAD move, a rejected keeper one per unit per day — and nothing else ever
#: collects them: the dirs live in `scripts.automod.state.STATE_DIR`, outside the
#: retention sweep's `DATA_ROOT`, and the live box carried a 54,303-byte conflict
#: keeper of 2026-09-27 that no reader had opened. `MAX_REJECT_REQUEUES` bounds a
#: refusal STREAK, not the store, and a month's interval starts a new one. So the
#: bound sits at the writer (`_prune_keepers`), and it is ONE constant for both
#: dirs because they are the same mistake twice. Aged by mtime, not by the row:
#: `_rest_fields` drops `doc_rejected` on the next pass that did not lose an edit,
#: so a keeper file routinely outlives the row that named it. Three rather than
#: one, because the keeper's whole purpose is that a human can read what the
#: review wanted, and one copy cannot say whether the rail is refusing the same
#: hunk over and over.
MAX_KEPT_PER_UNIT = 3
_GIT_TIMEOUT = 60

#: Worktrees an `execute` in THIS process is using. Both the tick that sweeps
#: stale ones and the executes that cut them run in the backend process, so a
#: set in memory is exactly the liveness that matters: a backend death kills
#: the turn and empties the set together, and everything left on disk is then
#: stale by construction.
_ACTIVE_WORKTREES: set[str] = set()


# ── The picklist ─────────────────────────────────────────────────────────────


def repo_root() -> Path:
    """The tree under review. Read at call time, never bound at import: a
    default bound at import is what made an early test run write into the real
    state dir instead of its tmp one."""
    return LLOYD_HOME


def arch_dir(root: Path | None = None) -> Path:
    return (root or repo_root()) / ARCH_DIRNAME


def doc_slugs(root: Path | None = None) -> list[str]:
    """Every reviewable doc, by slug, sorted.

    A retirement is a **deletion**, not a move: the doc is `git rm`'d and git
    history is where it stays readable, read back from the deletion commit's
    parent. So `architecture/.archive/` is not a destination. `glob("*.md")` does
    not descend, so `.archive/` is already out; the explicit filter is here for a
    tree that does not exist yet. `architecture/.archive/` is absent in this
    checkout and nothing under it is tracked — `f80c9d00` untracked the five
    retired copies git ever had — but `.gitignore` carries
    `/architecture/.archive/`, so the directory may be recreated, and a future
    `rglob` would then silently pick its docs up. The exclusion is by **path**, so
    it holds whatever git's record of that path happens to be.
    """
    d = arch_dir(root)
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.md")):
        rel = p.relative_to(d)
        if len(rel.parts) != 1 or any(part in EXCLUDED_DIRS for part in rel.parts[:-1]):
            continue
        out.append(p.stem)
    return out


def parse_groups(raw: Iterable[Any] | None) -> list[tuple[str, str]]:
    """`["autonomy-jobs:Distil", ...]` → `[("autonomy-jobs", "Distil"), ...]`.

    Hand-kept in config, which is the cost of not parsing the docs' own tables.
    When Alan regroups, one line changes; until it does, `section_missing` and
    the jobs doc's own `groups_config` check are the two tells.
    """
    out: list[tuple[str, str]] = []
    for entry in raw or []:
        doc, sep, name = str(entry).partition(":")
        doc, name = doc.strip(), name.strip()
        if not sep or not doc or not name:
            logger.warning("arch-review: ignoring malformed group %r", entry)
            continue
        out.append((doc, name))
    return out


def unit_id(kind: str, doc: str, name: str = "") -> str:
    return f"doc:{doc}" if kind == "doc" else f"group:{doc}:{name}"


def all_units(src_cfg: dict, root: Path | None = None) -> list[dict]:
    """Every unit the picklist offers, docs first then groups, each in order."""
    units = [{"unit": unit_id("doc", s), "kind": "doc", "doc": s, "name": ""}
             for s in doc_slugs(root)]
    known = set(doc_slugs(root))
    for doc, name in parse_groups(src_cfg.get("groups")):
        if doc not in known:
            logger.warning("arch-review: group %s:%s names a doc that is not there", doc, name)
            continue
        units.append({"unit": unit_id("group", doc, name), "kind": "group",
                      "doc": doc, "name": name})
    return units


# ── Sections ─────────────────────────────────────────────────────────────────

_HEADING_RE = re.compile(r"^##\s+(.*\S)\s*$")
_LEADING_NUMBER_RE = re.compile(r"^\d+[.)]\s+")


def heading_key(text: str) -> str:
    """The comparable half of a `## ` heading.

    Both jobs docs decorate their headings with what the section contains —
    `## Distil: #38 #42 …`, `## 6. Mining — Lloyd's own exhaust back out` — and
    those suffixes change whenever a member is added. Matching on the whole
    line would make every regroup a `section_missing`, so the key is the
    heading minus a leading `N. ` and minus everything from the first `:` or
    ` — ` on.
    """
    t = _LEADING_NUMBER_RE.sub("", str(text or "").strip())
    for sep in (":", " — ", " – ", " - "):
        i = t.find(sep)
        if i != -1:
            t = t[:i]
    return t.strip().casefold()


def find_section(text: str, name: str) -> Optional[tuple[int, int]]:
    """1-based `(start, end)` line numbers of the `## ` section called `name`.

    `start` is the heading line itself and `end` is the last line before the
    next `## ` (or EOF). `###` subheadings and `---` rules inside the section
    belong to it; only a level-2 heading ends it.
    """
    want = heading_key(name)
    if not want:
        return None
    lines = str(text or "").splitlines()
    start = None
    for i, line in enumerate(lines, start=1):
        m = _HEADING_RE.match(line)
        if not m:
            continue
        if start is not None:
            return (start, i - 1)
        if heading_key(m.group(1)) == want:
            start = i
    return (start, len(lines)) if start is not None else None


# ── State ────────────────────────────────────────────────────────────────────


def state_path() -> Path:
    from scripts.automod import state as S
    return S.STATE_DIR / STATE_FILENAME


def load_state(path: Path | None = None) -> dict:
    p = path or state_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(data: dict, path: Path | None = None) -> Path:
    p = path or state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(p)
    return p


def _parse_ts(value: Any) -> float:
    """An ISO timestamp from state → epoch seconds; 0.0 when absent or bad."""
    if not value:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def is_pending(row: dict | None, *, now: float, interval_days: float,
               retry_spacing: float, max_attempts: int) -> bool:
    """Is this unit due, and not parked?

    Parked means `max_attempts` consecutive failures with the last one inside
    `retry_spacing`. It is a spacing rule rather than a permanent stop: a unit
    whose doc is unreadable today is reviewable next week, and a unit nobody
    ever fixes still costs one run every six hours rather than one per tick.

    A row carrying `due_again_at` is a unit whose last doc edit a bound refused:
    the review derived a correction and the rail discarded it, so the unit is due
    at that instant rather than a full `interval_days` after its stamp (#3338).
    Parking still wins — three failures are not made reviewable by a lost edit —
    and the field is only ever written for `MAX_REJECT_REQUEUES` refusals
    running, so the shortened rest is bounded by the row itself.
    """
    row = row or {}
    attempts = int(row.get("attempts") or 0)
    if attempts >= int(max_attempts):
        last = _parse_ts(row.get("last_attempt_at"))
        if last and (now - last) < float(retry_spacing):
            return False
    last_reviewed = _parse_ts(row.get("last_reviewed_at"))
    if not last_reviewed:
        return True
    due_again = _parse_ts(row.get("due_again_at"))
    if due_again and now >= due_again:
        return True
    return (now - last_reviewed) >= float(interval_days) * 86400


def _due_key(row: dict | None) -> tuple[int, float]:
    """Ordering key for the due list: a refused unit first, then oldest stamp.

    Level 0 is a unit whose last doc edit a bound refused and whose shortened
    rest is therefore what makes it due — its correction is sitting in
    `arch-review-rejected/` waiting to be re-attempted, which makes it the one
    review on the board that already has its answer. Without that level the
    re-queue is decorative: keyed by a four-day-old stamp it sorts behind every
    never-reviewed row (those key `0.0`) and behind every row older than a month,
    so during a pass over the whole board it would be re-offered in name and
    starved in fact. At the third refusal the row loses `due_again_at` and with
    it the priority, so the cap bounds the queue slot as well as the rest.

    Level 1 is the rule as it always was — `last_reviewed_at` ascending, with a
    never-reviewed row at the front of the reviewed ones.
    """
    row = row or {}
    return (0 if _parse_ts(row.get("due_again_at")) else 1,
            _parse_ts(row.get("last_reviewed_at")))


def pending_units(units: list[dict], state: dict, *, now: float, interval_days: float,
                  retry_spacing: float, max_attempts: int) -> list[dict]:
    """Due units: one whose last doc edit a bound refused first, then
    never-reviewed, then oldest `last_reviewed_at`.

    Docs before groups on a tie, which is `all_units`' own order — so the first
    pass over a fresh state file walks the docs alphabetically and then the
    groups in config order, and every later pass is driven purely by age.

    The ordering is `_due_key`; with no row carrying `due_again_at` — every row
    in a state file written before #3338 — it reduces to the raw-stamp order this
    function has always had, which `test_never_reviewed_comes_first_then_oldest`
    still pins.
    """
    due = [u for u in units
           if is_pending(state.get(u["unit"]), now=now, interval_days=interval_days,
                         retry_spacing=retry_spacing, max_attempts=max_attempts)]
    order = {u["unit"]: i for i, u in enumerate(units)}
    return sorted(due, key=lambda u: (_due_key(state.get(u["unit"])), order[u["unit"]]))


def reviews_today(ledger: Path | None = None, *, now: float | None = None) -> int:
    """`arch_review` ledger events in the last 24 h.

    Counted from the ledger rather than from a counter in the state file
    because the ledger is the record that survives a state file being deleted,
    and `daily_max` is a bound on how much of the board this rewrites in a day.
    """
    from scripts.automod import state as S
    path = ledger or S.LEDGER_PATH
    now = now or time.time()
    cutoff = now - 86400
    n = 0
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip() or '"arch_review"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("event") == "arch_review" and float(d.get("ts") or 0) >= cutoff:
                n += 1
    except OSError:
        return 0
    return n


# ── Git ──────────────────────────────────────────────────────────────────────


def _git(repo: Path, *args: str, timeout: int = _GIT_TIMEOUT) -> str:
    """Run one git command in `repo` and return stdout ('' on any failure).

    Blocking, so every caller reaches it through `asyncio.to_thread` —
    `tests/test_workers_pool.py` greps `execute` for exactly this mistake.
    """
    try:
        r = subprocess.run(["git", "-C", str(repo), *args],
                           capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("arch-review: git %s in %s failed: %s", args[0] if args else "?", repo, exc)
        return ""
    return r.stdout if r.returncode == 0 else ""


def live_head_moved(live: Path, base_sha: str, committed: str) -> dict[str, str]:
    """`{"from": base, "to": observed}` when live HEAD moved and the source did
    not move it; `{}` when it did not move, or when the mover was this source.

    Why this exists at all: `before_live`/`after_live` are `git status
    --porcelain` snapshots and the live half of the report is their set
    difference, while `revert_live_ledger_writes` walks the `Edit`/`Write`
    entries of the change ledger. A commit is invisible to both, because it
    *removes* the dirt it made: a turn that edited the doc live from Bash and
    committed it leaves `git status` clean, so the diff of the two baselines is
    empty and the ledger has no entry to walk. HEAD is the only witness, and
    until #2604 nothing read it.

    `committed` is the sha the source itself produced, so the one legitimate
    mover is subtracted rather than reported; when the source committed and
    something else committed afterwards, HEAD matches neither and the entry is
    emitted, which is the honest answer. An unresolvable HEAD (`_git` returns
    `''` on any failure) yields `{}`: this reports, it does not police, and a git
    that cannot be asked must not read as a moved tree — that verdict is the
    caller's `git_rev` failure to make.
    """
    now = _git(live, "rev-parse", "HEAD").strip()
    if not now or now == base_sha or (committed and now == committed):
        return {}
    return {"from": base_sha, "to": now}


def _porcelain(repo: Path, *pathspec: str) -> set[str]:
    """Paths git reports as changed, as repo-relative strings.

    A rename is reported as `old -> new`; both halves are taken, because either
    one appearing where it was not before is a write this turn made.
    """
    args = ["status", "--porcelain", "--untracked-files=all"]
    if pathspec:
        args += ["--", *pathspec]
    out = _git(repo, *args)
    paths: set[str] = set()
    for line in out.splitlines():
        raw = line[3:].strip()
        if not raw:
            continue
        for part in raw.split(" -> "):
            part = part.strip().strip('"')
            if part:
                paths.add(part)
    return paths


def vault_dirty(root: Path | None = None) -> set[str]:
    """Dirty paths in the vault that this job is answerable for.

    The whole repo minus `backlog/`. Measured at 15 ms over a vault carrying
    254 dirty paths, 227 of them backlog items, so scoping by pathspec bought
    nothing and cost the coverage.
    """
    return {p for p in _porcelain(root or VAULT_ROOT)
            if not p.startswith(VAULT_UNSWEPT_PREFIXES)}


def fingerprints(repo: Path, paths: Iterable[str]) -> dict[str, str]:
    """`{path: sha1-of-bytes}` for paths that exist; absent ones are omitted.

    The answer to the sweep's blind spot (#915). `revert_strays` compares the
    *set* of dirty paths, so a path that was already dirty before the turn
    cannot appear in `after - before` however much the turn rewrote it — and
    the vault's `autonomy/*.md` task files are dirty on nearly every run,
    because the scheduler rewrites one each time it runs a task. Content is
    what tells those apart.
    """
    out: dict[str, str] = {}
    for rel in paths:
        p = _under(repo, rel)
        if p is None:
            continue
        try:
            out[rel] = hashlib.sha1(p.read_bytes()).hexdigest()
        except OSError:
            continue
    return out


def modified_preexisting(repo: Path, before: dict[str, str],
                         keep: Iterable[str] = ()) -> list[dict]:
    """Already-dirty paths whose CONTENT the turn changed.

    Reported, never reverted, and that asymmetry is the whole point: a path
    that was already dirty is one somebody else — a human with an editor open,
    the autonomy scheduler mid-run — is in the middle of. Restoring it would
    destroy their uncommitted work to undo ours, which is worse than the write
    being undone. Saying so is the honest half of what the sweep can do here.
    """
    kept = set(keep)
    now = fingerprints(repo, [p for p in before if p not in kept])
    out = []
    for rel, sha in sorted(before.items()):
        if rel in kept:
            continue
        after = now.get(rel)
        if after is not None and after != sha:
            out.append({"repo": repo.name, "path": rel, "action": "reported (was already dirty)"})
        elif after is None:
            out.append({"repo": repo.name, "path": rel, "action": "reported (deleted; was already dirty)"})
    return out


def _is_tracked(repo: Path, rel: str) -> bool:
    return bool(_git(repo, "ls-files", "--error-unmatch", "--", rel).strip())


def _numstat(repo: Path, rel: str) -> tuple[int, int]:
    """`(added, deleted)` for one path against HEAD. `(0, 0)` when unchanged."""
    out = _git(repo, "diff", "--numstat", "HEAD", "--", rel)
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3:
            try:
                return int(parts[0]), int(parts[1])
            except ValueError:
                return 0, 0
    return 0, 0


def _head_line_count(repo: Path, rel: str) -> int:
    out = _git(repo, "show", f"HEAD:{rel}")
    return len(out.splitlines())


_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? ")


def changed_hunks(repo: Path, rel: str) -> list[tuple[int, int]]:
    """Old-side `(line, count)` per hunk of the working diff, `-U0`.

    Zero context is the point: with context lines a one-line edit reports a
    hunk that reaches three lines into the neighbouring section, and a group
    review that touched only its own text would be rejected for touching
    somebody else's.
    """
    out = _git(repo, "diff", "-U0", "HEAD", "--", rel)
    hunks: list[tuple[int, int]] = []
    for line in out.splitlines():
        m = _HUNK_RE.match(line)
        if m:
            hunks.append((int(m.group(1)), 1 if m.group(2) is None else int(m.group(2))))
    return hunks


def hunk_inside(hunk: tuple[int, int], start: int, end: int) -> bool:
    """Does this old-side hunk fall inside `[start, end]`?

    Two shapes, and they are indexed differently. A pure insertion is
    `@@ -L,0` and means "after old line L", so it is inside when
    `start <= L <= end` — an insertion at `L == start` lands immediately after
    the heading and an insertion at `L == end` lands at the section's tail,
    and both are the section's own text. A change or deletion is `@@ -L,n` and
    covers old lines `L .. L+n-1`; it is inside when every one of those lines
    is, and never when it includes the heading itself, so it starts at
    `start + 1`.
    """
    line, count = hunk
    if count == 0:
        return start <= line <= end
    return (start + 1) <= line and (line + count - 1) <= end


# ── The schema and the verdict block ─────────────────────────────────────────

ARCH_REVIEW_MAX = 900
# Bounded grammar (#2444): `summary` carries ARCH_REVIEW_MAX (900), which sits above
# the ONLY cut this reader applies — `raw["summary"][:600]` in `parse_result` — so the
# Python clamp stays what decides what is stored, while a runaway field is stopped
# inside `harness.finalizer.max_tokens` (8192) and read as "generation diverged at N
# tokens … not a budget" (`DIVERGENCE_MARKER`) with its single re-draw, instead of the
# advice to raise that budget (#1706). One clamp, not two: the 800-char ceiling on the
# raw turn this comment first cited named a constant that exists nowhere in the tree
# (#2444 review), and nothing else trims the string before the slice.
# No ledger row sizes the string either, and that is now a scoped count with the query
# that gets it: 71 `arch_review` rows exist on 2026-10-22 across
# the `~/.local/state/lloyd-automod` promotions ledger and its two folded archives (24 live,
# 46 + 1 folded) — `zcat promotions-archive-2026*.jsonl.gz | jq -r
# 'select(.event=="arch_review") | .event' | wc -l` for the archives and the same `jq`
# without `zcat` on the live file for the 24, where a bare `grep -c arch_review` reads
# 100 live and 105 folded because other rows name this source inside their own fields.
# 0 of the 71 carry a `summary` key and 0 carry a `detail` key — absent, not null — so
# the ledger records this reader's counts and never its prose, and this cap,
# ARCH_REVIEW_MAX (900), comes from the reader's own `[:600]` slice. That replaces "all
# 21 `arch_review` rows … carry `detail: null`", which got the denominator wrong in both
# directions — 47 rows dated before 2026-10-10 were already on record when #2444 landed,
# and none of them carried the key either way (#2444/2, #3147). Those 71 rows are
# committed byte-identical at
# `tests/fixtures/cap_comment_ledger_rows_2026-10-22-item3147.jsonl`, the witness the
# `GROUP_TRIAGE_SCHEMA` block of `scripts/automod/backlog.py` names too, and
# `tests/test_automod_schema_bounds.py` re-derives 71 and 0 from those bytes.
ARCH_REVIEW_SCHEMA: dict = {
    "type": "object",
    "title": "arch_review_result",
    "properties": {
        "doc_status": {"type": "string", "enum": list(DOC_STATUSES),
                       "description": "Whether the prose still describes what runs."},
        "doc_updated": {"type": "boolean",
                        "description": "True if you edited the doc in this turn."},
        "grouping": {"type": "string", "enum": [*GROUPINGS, GROUPING_NONE],
                     "description": ("Group units only: does the grouping still hold. "
                                     f"`{GROUPING_NONE}` for a whole-doc unit.")},
        "summary": {"type": "string", "maxLength": ARCH_REVIEW_MAX,
                    "description": "One or two sentences: what you checked and what you found."},
        "filed": {"type": "array", "items": {"type": "integer"},
                  "description": "Backlog ids filed during this review."},
        "appended_to": {"type": "array", "items": {"type": "integer"},
                        "description": "Existing item ids you appended a finding to."},
    },
    "required": ["doc_status", "doc_updated", "grouping", "summary", "filed", "appended_to"],
    "additionalProperties": False,
}

_FIELD_RE = re.compile(
    r"^(DOC_STATUS|DOC_UPDATED|GROUPING|SUMMARY|FILED|APPENDED_TO):\s*(.*)$", re.I)
_ID_RE = re.compile(r"#?\s*(\d+)")


def _ids(text: str) -> list[int]:
    t = (text or "").strip()
    if not t or t.lower().startswith("none"):
        return []
    seen: list[int] = []
    for m in _ID_RE.finditer(t):
        v = int(m.group(1))
        if v not in seen:
            seen.append(v)
    return seen


def _parse_block(text: str) -> Optional[dict]:
    """The trailing DOC_STATUS block, read from the LAST one onward.

    Last-block-wins, like `youtube_digest.parse_result` and
    `deep_research.parse_result`: a model that states an outcome, reconsiders
    and restates would otherwise have its first verdict paired with its last
    evidence.
    """
    lines = (text or "")[-8000:].splitlines()
    start = None
    for i, line in enumerate(lines):
        if line.strip().upper().startswith("DOC_STATUS:"):
            start = i
    if start is None:
        return None
    fields: dict[str, list[str]] = {}
    current = None
    for line in lines[start:]:
        m = _FIELD_RE.match(line.strip())
        if m:
            current = m.group(1).upper()
            fields[current] = [m.group(2)]
        elif current:
            fields[current].append(line)

    def one(key: str) -> str:
        return " ".join(" ".join(fields.get(key, [])).split()).strip().strip("`'\"")

    return {
        "doc_status": one("DOC_STATUS").lower(),
        "doc_updated": one("DOC_UPDATED").lower().startswith(("y", "t", "1")),
        "grouping": one("GROUPING").lower(),
        "summary": one("SUMMARY"),
        "filed": _ids(one("FILED")),
        "appended_to": _ids(one("APPENDED_TO")),
    }


def parse_result(text: str, structured: Any, kind: str) -> Optional[dict]:
    """One verdict from the finalizer object if it is usable, else the block.

    `source` is recorded for the same reason `autotriage.parse_verdict` records
    it: a finalizer that quietly stopped working looks exactly like one that is
    working, and the only tell is the fallback rate.
    """
    raw, source = None, ""
    if isinstance(structured, dict) and str(structured.get("doc_status") or "").lower() in DOC_STATUSES:
        raw = {
            "doc_status": str(structured.get("doc_status") or "").lower(),
            "doc_updated": bool(structured.get("doc_updated")),
            "grouping": str(structured.get("grouping") or "").lower(),
            "summary": str(structured.get("summary") or ""),
            "filed": [int(i) for i in (structured.get("filed") or []) if str(i).lstrip("-").isdigit()],
            "appended_to": [int(i) for i in (structured.get("appended_to") or [])
                            if str(i).lstrip("-").isdigit()],
        }
        source = "structured"
    else:
        raw = _parse_block(text)
        source = "regex"
    if raw is None:
        return None

    status = raw["doc_status"] if raw["doc_status"] in DOC_STATUSES else None
    if status is None:
        return None
    grouping = raw["grouping"] if raw["grouping"] in GROUPINGS else None
    if kind == "group":
        # A section cannot be superseded or aspirational on its own — the doc
        # it lives in holds that verdict — so those clamp to `stale`, which is
        # what a section describing something gone actually is.
        if status in ("superseded", "aspirational"):
            status = "stale"
        if grouping is None:
            grouping = "holds"
    else:
        grouping = None
    return {"doc_status": status, "doc_updated": bool(raw["doc_updated"]),
            "grouping": grouping, "summary": raw["summary"][:600],
            "filed": raw["filed"], "appended_to": raw["appended_to"],
            "source": source}


# ── Already-filed items ──────────────────────────────────────────────────────


def _provenance_re(slug: str, name: str = "") -> "re.Pattern[str]":
    """A whole-line match for this unit's provenance, never a substring.

    `provenance_line(slug, "")` is a strict **prefix** of every group's line
    for the same doc — `…/workers-jobs.md` against
    `…/workers-jobs.md §Dispatch` — so a substring test made the doc unit
    match every one of its groups' findings: `<already_filed>` would show a
    group's items to the doc review, and `_filed_item_exists` would accept a
    group's item as proof of a doc unit's claim.
    """
    return re.compile(rf"^{re.escape(provenance_line(slug, name))}\s*$", re.M)


def _read_head(path: Path, nbytes: int = 8000) -> str:
    try:
        with path.open("r", errors="ignore") as f:
            return f.read(nbytes)
    except OSError:
        return ""


def provenance_line(slug: str, name: str = "") -> str:
    """The first body line every filed finding carries.

    It joins an item back to the unit that found it, and it is what
    `_filed_item_exists` checks — a `FILED: #n` pointing at somebody else's
    item is not a filing.

    `name` is the unit's **configured** name, never the heading text it
    resolved to. Both jobs docs list their members in the heading, so the
    heading changes whenever a member does; keying on it would make every
    prior finding invisible to the next review of that group and re-file the
    lot. That is the one failure `<already_filed>` exists to prevent, so it
    must not be reintroduced by the line that identifies the unit.
    """
    return f"Found reviewing architecture/{slug}.md" + (f" §{name}" if name else "")


def _backlog_dir() -> Path:
    return VAULT_ROOT / "backlog"


def _item_head(path: Path) -> tuple[str, str]:
    """`(front matter, body head)` for one backlog file. `("", …)` when the
    file does not open with a front matter block."""
    head = _read_head(path)
    if not head.startswith("---"):
        return "", head
    end = head.find("\n---", 3)
    return (head[:end], head[end:]) if end != -1 else (head, "")


def _item_status(fm: str) -> str:
    """An item's status, defaulting to `draft` when absent — which is what
    every other reader of the board already does."""
    m = re.search(r"^status:\s*(\S+)\s*$", fm, re.M)
    return m.group(1).strip().strip("'\"") if m else "draft"


def open_review_items(slug: str, name: str = "", backlog_dir: Path | None = None) -> list[dict]:
    """Open `arch-review` drafts already filed for this unit, oldest id first.

    Handed to the turn so a re-review appends to what the last one found
    instead of filing it again — the `prior_spawned` lesson from the implement
    loop, in the one place a 30-day cadence makes it certain to recur.
    """
    from app.backlog_status import OPEN_STATUSES
    d = backlog_dir or _backlog_dir()
    if not d.is_dir():
        return []
    want = _provenance_re(slug, name)
    out: list[dict] = []
    for f in sorted(d.glob("*.md")):
        m = re.match(r"^(\d+)[-_]", f.name)
        if not m:
            continue
        fm, body = _item_head(f)
        if not fm or REVIEW_TAG not in fm:
            continue
        if _item_status(fm) not in OPEN_STATUSES:
            continue
        if not want.search(body):
            continue
        t = re.search(r"^#\s+(.+)$", body, re.M)
        out.append({"id": int(m.group(1)), "title": (t.group(1).strip() if t else f.stem)[:120]})
    out.sort(key=lambda i: i["id"])
    return out


def open_review_item_count(backlog_dir: Path | None = None) -> int:
    """Every open `arch-review` draft, across both kinds — the backpressure
    gauge. Counted across units on purpose: every unit holding a handful of
    open findings is the board this pass could bury."""
    from app.backlog_status import OPEN_STATUSES
    d = backlog_dir or _backlog_dir()
    if not d.is_dir():
        return 0
    n = 0
    for f in sorted(d.glob("*.md")):
        if not re.match(r"^\d+[-_]", f.name):
            continue
        fm, _ = _item_head(f)
        if not fm or REVIEW_TAG not in fm:
            continue
        if _item_status(fm) in OPEN_STATUSES:
            n += 1
    return n


def _filed_item_exists(item_id: int, slug: str, name: str = "",
                       backlog_dir: Path | None = None) -> bool:
    """A `FILED: #n` claim holds only if that item is on disk, carries the
    review tag, and opens with this unit's provenance line."""
    d = backlog_dir or _backlog_dir()
    want = _provenance_re(slug, name)
    for f in d.glob(f"{int(item_id)}-*.md"):
        text = _read_head(f, 20000)
        return REVIEW_TAG in text and bool(want.search(text))
    return False


# ── The prompt ───────────────────────────────────────────────────────────────

#: The title a retirement filing must carry, with `<slug>` as the placeholder the
#: turn substitutes. ONE constant, because two surfaces print it: the prompt below
#: emits it with the unit's slug filled in, and `architecture/arch-review.md` §3
#: quotes it to a reader. This node in `tests/test_arch_review_source.py` asserts
#: the prompt's rendering and the doc's quotation are one string, so the two
#: cannot drift by being edited in different rounds:
#: `test_the_title_the_prompt_emits_and_the_title_the_doc_quotes_are_one_string`.
#: The title names a deletion because a retirement IS one:
#: `architecture/.archive/` is absent, holds nothing tracked, and `.gitignore`'s
#: rule plus `git clean -fdx` is what turned "move it there" into a route that
#: puts a tracked doc past every ref. The sha is a placeholder, not a number,
#: because the commit that deletes the doc does not exist when the item is filed —
#: and `tests/test_architecture_coverage_doc_claims.py` runs every hex sha this
#: corpus backticks, so an invented one would be a red gate on a true sentence.
RETIREMENT_TITLE = ("delete architecture/<slug>.md (recover via "
                    "`git show <sha>^:architecture/<slug>.md`)")

PROMPT = """\
[SYSTEM: You are running the "arch-review" worker job. Work autonomously and \
do not ask for confirmation — nobody answers questions here.]

Review ONE unit of Lloyd's `architecture/` documentation against the tree it \
describes, then fix that one doc and file everything else.

Repository: {root}
  A scratch checkout of production at {head}, made for this review and deleted \
after it. Edit the doc HERE; this job's runner commits it onto production for \
you. Production itself is {live} — read it if you must, never write to it: a \
change there is not yours to make, is not reverted, and is recorded against \
this review. Tools that run code (the venv, `pytest`) live in production: \
`{live}/.venvs/lloyd/bin/python`.
Head commit: {head}
Last reviewed: {last_reviewed}

{unit_block}
<already_filed>
{already_filed}
</already_filed>
{groups_config_block}{big_doc_hint}
Work in this order.

**1. Accuracy.** Check the unit's claims against the tree, not against memory. \
Every backticked path, line number, tool name, config key, count and cadence \
is a claim. Use `Read`, `Grep`, `Glob`, `graph_explain` and `graph_affected`; \
`git log --since='30 days ago' -- <paths>` for what has moved under it; and the \
live health routes for anything the doc states as a measured number:

    curl -s 'localhost:8080/api/workers/health?days=7'
    curl -s 'localhost:8080/api/autonomy/health?days=7'
    curl -s 'localhost:8080/api/autonomy/tasks'

Read `window_clamped_to_hours` and `oldest_input` — top level on \
`/api/workers/health`, under `fleet` on `/api/autonomy/health` — BEFORE \
quoting any per-source or per-task figure from those routes as an N-day \
number. Both are `null` when the store really does cover the window you \
asked for; a value means the payload's `days` is a request the store could \
not satisfy, and every count, rate and GPU-hour in it spans only those \
hours (`oldest_input` is the age of the oldest run row the store holds). A \
larger `days` is never a longer look: measured 2026-10-03, `days=90` on the \
workers route covered 10.8 days. Quote the corrected span (`~11-day fail \
rate`), or re-ask with a `days` the store covers — never carry the label.

Then check the unit **against itself**. For each quantity, path, count or \
cadence it states, grep the unit for every other statement of the same thing \
and require them to agree — an armed/disarmed, on/off or N-vs-M pair can sit \
thirty lines apart, and the tree can only ever confirm one of them. An \
internal disagreement you do not reconcile means the unit is **not** \
`current`: correct the false side and classify it `stale`, or file it.

Classify the unit as exactly one of:
  - `current` — the prose describes what runs;
  - `stale` — it described what ran, and the code has moved;
  - `superseded` — the thing it describes was replaced; name the replacement;
  - `aspirational` — it describes something that was never built.
{status_rule}

**2. Review.** Accuracy is the floor; the point is the architecture.
{review_lenses}
For each finding: the path and line, why it is wrong or risky, and what a fix \
would look like. Be specific enough that a fresh session could act on it \
alone.

**3. File what you found** with `backlog_write_task`: board `lloyd`, status \
`draft`, tags `{review_tag}`, `{spawn_tag}`, `{slug}`{group_tag_hint} plus the \
area tags. **The first line of the description must be exactly:**

    {provenance}

One finding per item, at most {spawn_cap} items. Do not write acceptance \
clauses — a later triage pass writes those. A fix that belongs in a vault \
skill, an autonomy task file or any file other than the one doc below is \
**FILED, never made**. If an `<already_filed>` item above already covers the \
finding, append to that item instead of filing a new one and report its id \
under APPENDED_TO. If `backlog_write_task` answers `merged_into: #n`, that \
counts as filed under #n. Never file "X is not built" against a doc you \
classified `aspirational` — that is what the classification is for.

**4. Fix the doc.** Edit **only** `{doc_path}`{section_rule}. Rules:
{front_matter_rule}
  - `current` or `stale`: correct what is wrong, in place. Prefer the smallest \
true edit — this is a correction pass, not a rewrite.
  - A line number you re-point has to stay readable by a rail, and there are only \
two admissible spellings. Either the full slash-bearing path with its number, so the \
number resolves against a real file and the architecture suite's span rule grades it \
(`RECORDED_SESSION_SLUG` at `scripts/autoresearch/bench_runner_sdk.py:356`), or no \
number at all: name what it pointed at — a symbol, or a config key path like \
`workers.sources.board-steward.apply`. The very same claim with the directory dropped \
(`RECORDED_SESSION_SLUG` at `bench_runner_sdk.py:356`) is inadmissible: a number on a \
bare basename has no directory to resolve against, so no rail grades it, and the claim \
reads as checked when it never was. Prefer the first form — a number a rail can read is \
the evidence a correction pass exists to leave behind — and take the number-free form \
where the first cannot be written: a root-level file like `config.yaml` has no \
slash-bearing spelling, so it takes only the second.
  - `superseded` or `aspirational`: do **not** rewrite the body. Add one \
paragraph under the H1 saying what replaced it (or that it was never built) \
and file an item titled "{retirement_title}". A retirement is a deletion, but \
the commit that makes it is a later human's or round's, never this turn's: \
leave the doc exactly where it is and never move it into another directory.
{doc_log_rule}
  - Never run `git commit`, `git add`, `git checkout`, `git restore` or \
`git stash`. This job's runner commits the doc for you; a git write from here \
will be reverted and recorded as a defect.

Your diff is bounded and the bound is enforced after the turn: more than \
{max_delta_lines} changed lines, {shrink_bound}, a broken front matter block, \
or {section_bound_hint} — and a broken bound refuses the commit while your \
filed items survive, with the edited doc kept in the state dir for a human to \
read. Stay well inside it.

Every file you write other than that one doc is reverted after the turn — \
anywhere in this checkout, and anywhere in the vault except `backlog/`, \
where your filings belong, and `autonomy/`, whose task files are the \
scheduler's bookkeeping and are spared a revert while still being named in the \
run record. A file that was already modified before your turn \
is not reverted (somebody else is mid-edit) but any change you make to it is \
reported. You cannot write memory or facts: those tools are not available to \
you, because a document review has no business changing what Lloyd believes.

**5. End your final message with exactly this block and nothing after it:**

DOC_STATUS: <{doc_statuses}>
DOC_UPDATED: <yes|no>
GROUPING: <{grouping_values}>
SUMMARY: <one or two sentences: what you checked, what you found>
FILED: <#id, #id, ... or none>
APPENDED_TO: <#id, #id, ... or none>
"""

_DOC_UNIT = """\
<unit kind="doc">
  doc: architecture/{slug}.md ({lines} lines)
  This unit is the whole document.
</unit>"""

_GROUP_UNIT = """\
<unit kind="group">
  doc: architecture/{doc}.md
  section: "{heading}" — lines {start}-{end} of that file
  This unit is ONE functional group of the unattended fleet. Its members are
  the ids and source names named in that heading and in the table above it;
  read them from the doc. Everything outside lines {start}-{end} is another
  unit's and must not be edited.
</unit>"""

_DOC_LENSES = """\
Read the files the doc names and what `graph_affected` reaches from them. \
Look for: a described mechanism that no longer exists; a consumer the doc \
promises that nothing calls; a second definition of something the doc says has \
one; an invariant the code no longer holds; a kill switch that is not wired; \
a measured table that has drifted."""

_GROUP_LENSES = """\
Three lenses, in this order:
  (a) **Architecture** — does this grouping still hold? Answer GROUPING with \
`holds`, `split` (one function has become two), `merge` (it is really the same \
function as another group) or `move` (a member belongs in another group), and \
say why in the summary. Then: who has write authority here and is it bounded; \
which consumer the group writes for does not exist; which edges cross into \
another group; which defect several members share.
  (b) **Code** — the worker source modules, their tests and their imports. For \
an autonomy group, the SKILL.md bodies the tasks name: phantom tool names, \
unbounded steps, a step whose own timeout exceeds the task's budget, a report \
that ends in a question nobody answers.
  (c) **Drift** — where the section's stated invariants and what its members \
actually do have come apart."""

_DOC_LOG_RULE = """\
  - Append one dated line to a `## Review log` section at the end of the doc \
(create the heading if it is not there): the date, the status you assigned, \
and one clause on what changed."""
_GROUP_LOG_RULE = """\
  - Refresh the measured numbers in this section against what you just read \
from the health routes, and date them inline. Do not add a review-log section \
to a shared doc — each group owns only its own lines."""

_STATUS_RULE_DOC = ""
_STATUS_RULE_GROUP = (
    "A section is `current` or `stale` only; a whole document is what gets "
    "retired, not one of its functional groups.")

#: Step 4's first bullet, and it cannot be one shared bullet (#1686).
#: The front matter is the `---` block opening the file — lines 1-7 of
#: `architecture/autonomy-jobs.md`, whose `date:` is line 6 — while a group's
#: section always starts far below it. So the one thing the old shared bullet
#: told every unit to do, refresh that date field, is exactly the hunk
#: `check_doc_bound` refuses for a group: `hunk @@ -6,1 falls outside section
#: lines 135-220` (group:autonomy-jobs:Ingest) threw away a whole correction
#: pass, in-section edits included, and it did so on 2 of the 9 group runs in
#: the 2026-09-27 review window. A whole doc is the only unit whose lines
#: include the block, so only a whole doc is told to refresh it.
_FM_RULE_DOC = """\
  - Keep the front matter block intact and refresh its date field \
(`date:` or `updated:`, whichever the doc uses) to {today} — of the units that \
review this doc, you are the only one whose lines include the front matter."""
_FM_RULE_GROUP = """\
  - Leave the front matter block (the `---` block opening the file) alone: it is \
another unit's text, and the whole-doc review of `{slug}.md` is what owns and \
refreshes its `date:` field. Every front-matter line sits above your section, so \
a hunk there falls outside your lines and the bound refuses the whole commit — \
your in-section corrections with it — and the edited doc is kept in the state dir \
for a human to read, never landed."""

#: Step 4's shrink sentence, and — like the front-matter bullet above it — it
#: cannot be one shared sentence (#2603). `check_doc_bound` divides a group's
#: deletions by its own section, `end - start + 1`, and only falls back to
#: `_head_line_count` when it has no section; the one sentence every unit read
#: named the FILE. `group:workers-jobs:Dispatch` was told the cap was 30% of an
#: 824-line doc while the rail was dividing by its 43-line section, and the pass
#: that deleted 22 lines — 2.7% of the file it had been promised, 51% of the
#: section that decided it — lost its whole correction, in-section edits
#: included. Five of the 11 group runs in the 2026-09-12→10-12 ledger died on
#: that cap. A group is therefore told the number the rail divides by, and the
#: file's count appears only as the number that is not it.
_SHRINK_BOUND_DOC = "more than {max_shrink_pct}% of the doc deleted"
_SHRINK_BOUND_GROUP = ("more than {max_shrink_pct}% of your section deleted (your "
                       "section is lines {start}-{end}, {count} lines — that "
                       "{count}, not the file's {file_lines}, is what the cap "
                       "divides by)")

_BIG_DOC_HINT = """\
This doc is {lines} lines — read it in sections with Read's offset/limit \
rather than in one call, and spend your budget on the paths, numbers and \
config keys rather than on the prose.
"""


def build_prompt(unit: dict, *, head: str, last_reviewed: str, doc_lines: int,
                 section: tuple[int, int] | None, heading: str, already_filed: list[dict],
                 groups_config: list[str] | None, spawn_cap: int, max_delta_lines: int,
                 max_shrink_pct: int, today: str, root: Path,
                 live: Path | None = None) -> str:
    """The review prompt. `root` is the scratch checkout the turn edits in and
    `live` the production tree it must not touch (#1462)."""
    kind, slug = unit["kind"], unit["doc"]
    is_group = kind == "group"
    if is_group and section:
        unit_block = _GROUP_UNIT.format(doc=slug, heading=heading,
                                        start=section[0], end=section[1])
    else:
        unit_block = _DOC_UNIT.format(slug=slug, lines=doc_lines)
    filed_lines = ("\n".join(f"  - #{i['id']} {i['title']}" for i in already_filed)
                   or "  none yet for this unit")
    groups_block = ""
    if groups_config:
        groups_block = (
            "<groups_config>\n"
            "The functional groups this job is configured to review in this doc:\n"
            + "\n".join(f"  - {g}" for g in groups_config)
            + "\nIf that list no longer matches the doc's own tables — a group renamed, "
              "added or dropped — that is a finding: file it.\n</groups_config>\n")
    return PROMPT.format(
        root=str(root),
        live=str(live or repo_root()),
        head=head or "unknown",
        last_reviewed=last_reviewed or "never",
        unit_block=unit_block,
        already_filed=filed_lines,
        groups_config_block=groups_block,
        big_doc_hint=(_BIG_DOC_HINT.format(lines=doc_lines) if doc_lines > BIG_DOC_LINES else ""),
        status_rule=(_STATUS_RULE_GROUP if is_group else _STATUS_RULE_DOC),
        review_lenses=(_GROUP_LENSES if is_group else _DOC_LENSES),
        review_tag=REVIEW_TAG, spawn_tag=SPAWN_TAG, slug=slug,
        # The one title, with the unit's slug filled in — see `RETIREMENT_TITLE`.
        retirement_title=RETIREMENT_TITLE.replace("<slug>", slug),
        group_tag_hint=(f", `group-{unit['name'].casefold().replace(' ', '-')}`" if is_group else ""),
        provenance=provenance_line(slug, unit["name"] if is_group else ""),
        spawn_cap=spawn_cap,
        doc_path=f"{root}/{ARCH_DIRNAME}/{slug}.md",
        section_rule=(f', and only inside lines {section[0] + 1}-{section[1]} of it — '
                      f'never the "{heading}" heading line itself, never the tables above '
                      f'it, never another section' if is_group and section else ""),
        today=today,
        front_matter_rule=(_FM_RULE_GROUP.format(slug=slug) if is_group
                           else _FM_RULE_DOC.format(today=today)),
        doc_log_rule=(_GROUP_LOG_RULE if is_group else _DOC_LOG_RULE),
        max_delta_lines=max_delta_lines, max_shrink_pct=max_shrink_pct,
        # The branch condition and the count are `check_doc_bound`'s, not new
        # ones: it takes `section[1] - section[0] + 1` when it has a section and
        # the file's line count when it has none, so choosing the sentence the
        # same way is what keeps the number a turn is told from being a number
        # no rail ever divided by. (`_prepare` fills `section` for a group only,
        # so in practice this branch is the unit kind — but the rail reads
        # `section`, and so does this.)
        shrink_bound=(_SHRINK_BOUND_GROUP.format(
            max_shrink_pct=max_shrink_pct, start=section[0], end=section[1],
            count=section[1] - section[0] + 1, file_lines=doc_lines)
            if section else
            _SHRINK_BOUND_DOC.format(max_shrink_pct=max_shrink_pct)),
        section_bound_hint=("any hunk outside your section" if is_group
                            else "a destroyed front matter block"),
        doc_statuses="|".join(DOC_STATUSES),
        grouping_values=("|".join(GROUPINGS) if is_group else GROUPING_NONE),
    )


FINAL_SCHEMA_PROMPT = (
    "Restate the block above as a single JSON object matching the schema. "
    "Same status, same ids — this is a transcription, not a re-decision. "
    f"`grouping` is `{GROUPING_NONE}` unless this unit was a group.")


# ── Stray writes and the doc bound ───────────────────────────────────────────


def _under(repo: Path, rel: str) -> Optional[Path]:
    """`repo/rel`, but only when it really is under `repo`. A path that escapes
    (`..`, an absolute spelling, a symlinked parent) is not this turn's to
    delete, and unlinking one would be the damage this function exists to
    undo."""
    try:
        p = (repo / rel).resolve()
        p.relative_to(repo.resolve())
    except (OSError, ValueError):
        return None
    return p


def _scheduler_owned(rel: str) -> bool:
    """True for a vault path whose legitimate writer is the autonomy scheduler.

    `autonomy/<id>-*.md` front matter and Activity Log are what
    `autonomy.run_task` stamps when a run finishes, and `autonomy-runs/**` is
    the run record itself. Sparing them is about WHO writes, not about which
    directory happens to be watched.
    """
    return rel.startswith(SCHEDULER_OWNED_VAULT_PREFIXES)


def revert_strays(repo: Path, before: set[str], after: set[str],
                  keep: Iterable[str] = ()) -> list[dict]:
    """Undo every path this turn changed in `repo` except the ones named in `keep`.

    A diff against a baseline, never a snapshot: neither tree is ever clean —
    the autonomy scheduler rewrites a task file on every run, and a human may
    have an editor open in `~/lloyd` — so a snapshot would revert other
    people's work. A tracked path goes back to HEAD; an untracked one is
    unlinked. The baselines are taken with `-uall` so an untracked *directory*
    is never one entry to delete wholesale.

    **The vault is the exception, and every path in it is reported rather than
    reverted.** A path-diff answers "which paths changed", never "who changed
    them", and the vault has writers every minute of the day — the research
    worker settling a note, a nightly, a person in Obsidian. #5168 is the third
    family item on the same loss and the first with the writer booked: three
    untracked research notes appeared during three arch-review units on
    2026-12-13, and `revert_strays` unlinked all three at each unit's end while
    still `never_tracked`, one of them 6 min 54 s after it settled. The revert
    of the unit's own vault writes is `revert_live_ledger_writes`'s job, off the
    change ledger that names the session's `Edit`/`Write` calls with the
    pre-image; what is left here is the report. The cost of that trade is named
    rather than hidden: a vault write this unit made through `Bash` has no
    ledger entry, so it now survives the turn instead of being undone.

    A scheduler-owned vault path is reported too, under its own reason (see
    `SCHEDULER_OWNED_VAULT_PREFIXES`). The path-diff was introduced to avoid
    reverting the scheduler and only managed it for files already dirty at turn
    start; a task file committed by the nightly pre-flight is clean at start,
    so its legitimate mid-turn stamp landed in `after - before` and got
    `git checkout --`'d — which un-ran the run and re-armed the task.
    """
    kept = set(keep)
    out: list[dict] = []
    for rel in sorted(after - before):
        if rel in kept:
            continue
        if repo == VAULT_ROOT:
            out.append({"repo": repo.name, "path": rel,
                        "action": (REPORTED_SCHEDULER_STRAY if _scheduler_owned(rel)
                                   else REPORTED_VAULT_STRAY)})
            continue
        if _is_tracked(repo, rel):
            _git(repo, "checkout", "--", rel)
            action = "checkout"
        else:
            p = _under(repo, rel)
            if p is None:
                out.append({"repo": repo.name, "path": rel, "action": "skipped (outside repo)"})
                continue
            try:
                p.unlink()
                action = "unlink"
            except OSError as exc:
                action = f"unlink failed: {exc}"
        out.append({"repo": repo.name, "path": rel, "action": action})
    return out


def check_doc_bound(root: Path, rel: str, *, max_delta_lines: int, max_shrink_pct: int,
                    allow_shrink: bool, section: tuple[int, int] | None) -> tuple[bool, str]:
    """`(changed, reason)` — a non-empty `reason` refuses the **commit**. The
    correction itself survives: `keep_rejected` writes the edited doc into the
    state dir for a human to read and books the streak that shortens the unit's
    re-queue (#3338), so a bound costs the turn its landing, never its work.

    Four bounds, and each one is a different way a review could do harm:
    a diff far larger than a correction pass (a rewrite); a large deletion
    (the doc gutted rather than corrected — allowed for `superseded` and
    `aspirational`, where a banner over a body nobody should trust is the
    point); a destroyed front matter block (the vault indexes on it); and, for
    a group, a hunk outside its own section (the groups of one jobs doc share a
    file and must not re-open each other's text — how many of them there are is
    derived from the doc's own headings by `tests/test_autonomy_jobs_doc_claims.py`
    against `groups:` in `config.yaml`, which is why no count belongs here: the
    one that used to sit in this paragraph was falsified by a commit that never
    touched this file).
    """
    added, deleted = _numstat(root, rel)
    if added == 0 and deleted == 0:
        return False, ""
    total = added + deleted
    if total > int(max_delta_lines):
        return True, f"diff is {total} changed lines, cap {max_delta_lines}"
    # The denominator is the UNIT, not the file. A group's section is a
    # fraction of a jobs doc (#913 measured 43 lines of 824), so measuring its
    # deletions against the whole file lets it delete itself entirely and score
    # a few percent. The section rail does not catch that either: a hunk that
    # removes the whole section is, by construction, inside the section.
    base = (section[1] - section[0] + 1) if section else _head_line_count(root, rel)
    if base and not allow_shrink:
        pct = deleted * 100.0 / base
        if pct > float(max_shrink_pct):
            what = "its section" if section else "the doc"
            return True, (f"deleted {deleted} of {base} lines of {what} ({pct:.0f}%), "
                          f"cap {max_shrink_pct}%")
    was_fm = _git(root, "show", f"HEAD:{rel}").startswith("---")
    if was_fm:
        try:
            now_fm = (root / rel).read_text(encoding="utf-8", errors="replace").startswith("---")
        except OSError:
            now_fm = False
        if not now_fm:
            return True, "front matter block no longer opens the file"
    if section:
        for hunk in changed_hunks(root, rel):
            if not hunk_inside(hunk, section[0], section[1]):
                return True, (f"hunk @@ -{hunk[0]},{hunk[1]} falls outside section "
                              f"lines {section[0]}-{section[1]}")
    return True, ""


# ── Committing ───────────────────────────────────────────────────────────────


def _git_ok(repo: Path, *args: str) -> tuple[bool, str]:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args],
                           capture_output=True, text=True, timeout=_GIT_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    return r.returncode == 0, (r.stderr or r.stdout).strip()[:300]


def commit_doc(root: Path, rel: str, message: str) -> tuple[bool, str]:
    """Commit exactly one doc's live working-tree content to `main`, or say why not.

    Since #1462 this pays only a `pending_commit` written before the review
    moved into a scratch worktree — one whose doc was left dirty on live. A
    review's own content is committed by `commit_reviewed`.

    Two things hold it off. A **landing drain** means the promoter is idling
    the backend to restart it, and a commit into that window moves HEAD under
    a round that is mid-merge. The **automod lock** means a round, a promotion
    or a rollback owns the tree. Neither is an error: the doc stays dirty and
    the next tick retries, and the loop tolerates dirt disjoint from a round's
    own diff, so a waiting doc stalls nothing.

    The commit carries a pathspec and no `git add`, so it commits this file's
    working-tree content and touches nothing else — not another file, and not
    a human's partially staged index.
    """
    from scripts.automod import state as S
    try:
        from app.routers.automod import drain_active
    except Exception:  # noqa: BLE001 — no backend here means no drain to respect
        drain_active = lambda: False  # noqa: E731
    if drain_active():
        return False, "a landing is draining the backend"
    held = _landing_defers_commit()
    if held:
        return False, held
    try:
        with S.Lock(S.land_queue_lock_path(), owner=f"{NAME} commit"), \
                S.Lock(owner=f"{NAME} commit"):
            if rel not in _porcelain(root, rel):
                return False, "nothing to commit"
            ok, err = _git_ok(root, "commit", "-q", "-m", message, "--", rel)
            if not ok:
                return False, f"git commit failed: {err}"
            sha = _git(root, "rev-parse", "HEAD").strip()
            return True, sha
    except S.LockHeld as exc:
        return False, str(exc)


def _safe_name(unit: str) -> str:
    """A unit id as one filename component (`group:workers-jobs:Distil` →
    `group-workers-jobs-Distil`)."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(unit)).strip("-")[:120] or "unit"


def _state_subdir(name: str) -> Path:
    from scripts.automod import state as S
    return S.STATE_DIR / name


def worktree_parent() -> Path:
    return _state_subdir(WORKTREE_DIRNAME)


def cut_worktree(live: Path, unit: str) -> tuple[Optional[Path], str, str]:
    """`(path, base_sha, error)` — a detached checkout of live HEAD for one turn.

    Detached, so it holds no branch and a `git branch` in production shows
    nothing. Reviewing code at HEAD in a checkout is reviewing live: the health
    routes the prompt names are the live backend's either way.
    """
    base = _git(live, "rev-parse", "HEAD").strip()
    if not base:
        return None, "", f"cannot read HEAD of {live}"
    parent = worktree_parent()
    parent.mkdir(parents=True, exist_ok=True)
    path = parent / f"{_safe_name(unit)}-{int(time.time())}"
    ok, err = _git_ok(live, "worktree", "add", "--detach", str(path), base)
    if not ok:
        return None, base, f"git worktree add failed: {err}"
    _ACTIVE_WORKTREES.add(str(path))
    return path, base, ""


def remove_worktree(live: Path, path: Path) -> None:
    """Remove one review checkout and its registration. Never raises."""
    _ACTIVE_WORKTREES.discard(str(path))
    _git_ok(live, "worktree", "remove", "--force", str(path))
    if path.exists():
        import shutil
        shutil.rmtree(path, ignore_errors=True)
    _git_ok(live, "worktree", "prune")


def sweep_stale_worktrees(live: Path | None = None) -> list[str]:
    """Remove review checkouts no `execute` in this process is using.

    What a backend killed mid-turn leaves behind. Only this job's own
    directory is touched, so a round's worktree can never be swept here.
    """
    live = live or repo_root()
    parent = worktree_parent()
    if not parent.is_dir():
        return []
    removed = []
    for child in sorted(parent.iterdir()):
        if str(child) in _ACTIVE_WORKTREES or not child.is_dir():
            continue
        remove_worktree(live, child)
        removed.append(child.name)
    if removed:
        logger.info("arch-review: swept %d stale review worktree(s): %s",
                    len(removed), ", ".join(removed[:3]))
    return removed


def _under_dir(real: str, root: Path) -> Optional[str]:
    """`real` relative to `root` (both realpath'd), or None when outside it."""
    try:
        return str(Path(real).relative_to(Path(os.path.realpath(root))))
    except ValueError:
        return None


def revert_live_ledger_writes(session_id: str, repo: Path, wt: Path) -> list[dict]:
    """Revert the review turn's OWN writes to one tree (`repo`), file by file.

    The turn is told to edit its scratch checkout, but it is handed Bash and
    `Edit` and the production path is in its context; a write into `~/lloyd`
    by absolute path is the one stray the checkout cannot absorb. A `git
    status` sweep of that tree cannot tell that write from a human's or a
    landing's made during the same minutes, so it only reports — and the
    per-turn change ledger (`agent_mcp/_change_ledger.py`) is what can tell
    them apart: it names exactly the files this session's `Edit`/`Write` calls
    touched, with the pre-image. `_change_ledger.revert` refuses a file whose
    content moved since the turn wrote it, so a human's later edit is never
    undone; a refusal is reported by name, never forced.

    `execute` calls this twice, once for `~/lloyd` and once for the vault, and
    the vault half is #5168: the vault has the most concurrent writers of any
    tree Lloyd owns, so it is the tree where a path-diff is least able to
    answer "whose write is this" and where guessing wrong deletes something no
    snapshot store covers. The ledger is the only instrument there that names a
    writer, so it is now the only route by which a review turn may undo a vault
    path at all.

    Every turn directory of the session is walked, not one turn id: the session
    is minted for this review alone (`run_prompt_in_session` creates it), and
    the turn id never comes back to the caller. Entries under the checkout are
    skipped — those are the review's work — and so is anything outside `repo`.
    A Bash write leaves no ledger entry and stays in the report-only half.
    """
    if not session_id:
        return []
    try:
        from agent_mcp import _change_ledger as CL
    except Exception as exc:  # noqa: BLE001 — no ledger means report-only, as before
        logger.warning("arch-review: change ledger unavailable: %s", exc)
        return []
    base = CL.turn_dir(session_id, "_").parent
    if not base.is_dir():
        return []
    out: list[dict] = []
    for tdir in sorted(p for p in base.iterdir() if p.is_dir()):
        turn_id = tdir.name
        paths = []
        for row in CL.list_changes(session_id, turn_id):
            real = str(row.get("real") or "")
            if not real or _under_dir(real, wt) is not None:
                continue
            if _under_dir(real, repo) is None:
                continue
            paths.append(real)
        if not paths:
            continue
        for res in CL.revert(session_id, turn_id, paths):
            rel = _under_dir(str(res.get("real") or ""), repo) or str(res.get("path"))
            status = str(res.get("status") or "")
            if status in ("restored", "deleted"):
                action = f"reverted via change ledger ({status})"
            elif status == "refused":
                action = f"refused by change ledger: {res.get('reason')}; not reverted"
            else:
                action = f"change ledger {status}: {res.get('reason')}"
            out.append({"repo": repo.name, "path": rel, "action": action,
                        "turn_id": turn_id})
    return out


def _blob_sha(data: bytes) -> str:
    """The git blob id of `data`, computed as git does — no subprocess."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _live_doc_blobs(live: Path, rel: str) -> dict[str, str]:
    """The live doc's blob in HEAD, in the index and in the working tree.

    All three, because `git commit -- <rel>` commits the working-tree file
    whatever the index holds: a human's staged-but-uncommitted change to the
    doc would be swept into the review's commit by a HEAD-only check.
    """
    head = _git(live, "rev-parse", f"HEAD:{rel}").strip()
    staged = _git(live, "ls-files", "-s", "--", rel).split()
    index = staged[1] if len(staged) >= 2 else ""
    try:
        work = _blob_sha((live / rel).read_bytes())
    except OSError:
        work = ""
    return {"head": head, "index": index, "work": work}


def commit_reviewed(live: Path, rel: str, content: bytes, base_blob: str,
                    message: str, *, defer_for_gates: bool = True) -> tuple[str, str]:
    """Land reviewed doc content on live `main`, or say why not.

    Returns `(outcome, detail)`: `committed` with the sha, `deferred` (a
    landing drain or the automod lock — try again next tick), `conflict`
    (the live doc moved since the review's base: never overwritten), `noop`
    (live already holds exactly this content), or `failed`.

    Under the lock, the live doc's HEAD, index and working-tree blobs must all
    still equal `base_blob`. Then the content is written and committed with a
    pathspec and no `git add`, touching no other file and no human's staged
    index. A failed commit puts the file back to HEAD, so live is never left
    dirty by this job.
    """
    from scripts.automod import state as S
    try:
        from app.routers.automod import drain_active
    except Exception:  # noqa: BLE001 — no backend here means no drain to respect
        drain_active = lambda: False  # noqa: E731
    if drain_active():
        return "deferred", "a landing is draining the backend"
    held = _landing_defers_commit() if defer_for_gates else ""
    if held:
        return "deferred", held
    want = _blob_sha(content)
    try:
        # The landing queue, then the automod lock: the order every holder
        # takes them in (state.py "The landing queue"). Both without waiting.
        with S.Lock(S.land_queue_lock_path(), owner=f"{NAME} commit"), \
                S.Lock(owner=f"{NAME} commit"):
            blobs = _live_doc_blobs(live, rel)
            if blobs["head"] == want and blobs["index"] == want and blobs["work"] == want:
                return "noop", "live already holds the reviewed content"
            moved = {k: v for k, v in blobs.items() if v != base_blob}
            if moved:
                return "conflict", (
                    f"live {rel} changed since the review's base {base_blob[:12]}: "
                    + ", ".join(f"{k} {v[:12] or 'absent'}" for k, v in sorted(moved.items())))
            target = live / rel
            tmp = target.with_name(f".{target.name}.arch-review.tmp")
            try:
                tmp.write_bytes(content)
                tmp.replace(target)
            except OSError as exc:
                tmp.unlink(missing_ok=True)
                return "failed", f"could not write {rel}: {exc}"
            ok, err = _git_ok(live, "commit", "-q", "-m", message, "--", rel)
            if not ok:
                _git(live, "checkout", "--", rel)
                return "failed", f"git commit failed: {err}"
            return "committed", _git(live, "rev-parse", "HEAD").strip()
    except S.LockHeld as exc:
        return "deferred", str(exc)


def store_pending(unit: str, rel: str, content: bytes, base_blob: str, message: str) -> dict:
    """Keep reviewed content in the state dir until a later tick commits it."""
    d = _state_subdir(PENDING_DIRNAME)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{_safe_name(unit)}.md"
    path.write_bytes(content)
    return {"rel": rel, "message": message, "content_path": str(path),
            "base_blob": base_blob, "stored_ts": time.time()}


def _prune_keepers(d: Path, unit: str, written: Path) -> None:
    """Delete all but the newest `MAX_KEPT_PER_UNIT` of this unit's keepers in `d`.

    Scoped twice over, because this deletes files in the automod state dir and
    nothing here is a garbage collector: only inside the keeper directory the
    write just went into (this unit's keepers in the SIBLING keeper dir are not
    candidates), and only over names beginning `<safe unit>-` (so another unit's
    keepers, a stray file, and the directory itself survive). The file just
    written is never a candidate — a keeper whose reported path the bookkeeping
    then deleted is worse than no keeper — so the newest few of the rest stand
    beside it, `MAX_KEPT_PER_UNIT` files for the unit in total.

    Best-effort by construction: every `OSError` is swallowed here. A prune that
    cannot run leaves the store one file over the bound with the keep still
    reported, rather than turning a keep into a failure or a refused edit into a
    different outcome — the same rule `keep_rejected` already applies to its own
    write, where `""` means nothing was kept and the refusal stands anyway.
    """
    limit = MAX_KEPT_PER_UNIT
    prefix = f"{_safe_name(unit)}-"
    try:
        siblings = [p for p in d.iterdir()
                    if p.name.startswith(prefix) and p != written and p.is_file()]
    except OSError:
        return
    excess = len(siblings) - max(limit - 1, 0)
    if excess <= 0:
        return
    dated = []
    for p in siblings:
        try:
            dated.append((p.stat().st_mtime, p.name, p))
        except OSError:
            continue  # an unreadable age is not evidence that a file is old
    dated.sort()  # oldest mtime first, name breaking a same-second tie
    for _mtime, _name, p in dated[:excess]:
        try:
            p.unlink()
        except OSError:
            pass


def keep_conflict(unit: str, content: bytes) -> str:
    """Save the content of a review whose live doc moved, for a human to read.

    One file per event, and `promote` moves production's HEAD constantly while a
    review is in flight, so the writer bounds it: at most `MAX_KEPT_PER_UNIT`
    files per unit in this dir, oldest mtime first (`_prune_keepers`). A prune
    that fails never changes what this returns.
    """
    d = _state_subdir(CONFLICT_DIRNAME)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{_safe_name(unit)}-{int(time.time())}.md"
    try:
        path.write_bytes(content)
    except OSError:
        return ""
    _prune_keepers(d, unit, path)
    return str(path)


def keep_rejected(unit: str, root: Path, rel: str) -> str:
    """Save the doc content a bound refused, and return where it went (or "").

    The worktree this is read from is deleted in `execute`'s `finally`, so this
    is the only moment the derived correction exists outside a dying checkout
    (#3338). Named `<unit>-<UTC date>.md`: one file per unit per day, which is
    stable enough for the run's meta, the row and the file on disk to be checked
    against each other, and cannot collide — a unit is only ever offered when it
    is due, and the shortest rest this path can produce is four days.

    A refusal never depends on this write succeeding: `""` means nothing was
    kept, and the summary says so rather than naming a file that is not there.
    Nor does it depend on the bookkeeping afterwards: the same
    `MAX_KEPT_PER_UNIT` bound that `keep_conflict` carries is applied here
    (`_prune_keepers`, oldest mtime first) and a prune that fails leaves the
    store one file over the bound with the refusal exactly as it was.
    """
    try:
        content = (root / rel).read_bytes()
    except OSError:
        return ""
    try:
        d = _state_subdir(REJECTED_DIRNAME)
        d.mkdir(parents=True, exist_ok=True)
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        path = d / f"{_safe_name(unit)}-{day}.md"
        path.write_bytes(content)
    except OSError:
        return ""
    _prune_keepers(d, unit, path)
    return str(path)


def _commit_message(unit: str, doc_status: str) -> str:
    return f"arch-review: {unit} — {doc_status}"


def commit_pending(state: dict, root: Path | None = None) -> list[dict]:
    """Retry the commits a drain or the lock held off last tick.

    Deliberately at the *top* of `enqueue_if_due` rather than on a timer: the
    tick is the only thing that runs regularly, and a doc waiting to be
    committed is the one piece of this job's output that is not yet durable.

    A pending row carries `content_path` and `base_blob` since #1462, and is
    committed from that stored content through `commit_reviewed`, with the
    same conflict rule as the turn's own commit. A row from before then names
    only `rel` — its doc was left dirty on live — and is paid by `commit_doc`.
    """
    root = root or repo_root()
    done: list[dict] = []
    for unit, row in list(state.items()):
        pending = (row or {}).get("pending_commit")
        if not isinstance(pending, dict):
            continue
        rel = str(pending.get("rel") or "")
        if not rel:
            row.pop("pending_commit", None)
            continue
        message = str(pending.get("message") or _commit_message(unit, "current"))
        content_path = pending.get("content_path")
        if content_path:
            try:
                content = Path(content_path).read_bytes()
            except OSError as exc:
                row.pop("pending_commit", None)
                done.append({"unit": unit, "commit": "", "doc": rel,
                             "note": f"stored content unreadable: {exc}"})
                continue
            outcome, detail = commit_reviewed(
                root, rel, content, str(pending.get("base_blob") or ""), message,
                defer_for_gates=not _deferred_too_long(pending))
            if outcome == "deferred":
                continue
            row.pop("pending_commit", None)
            Path(content_path).unlink(missing_ok=True)
            if outcome == "committed":
                row["reviewed_commit"] = detail
                done.append({"unit": unit, "commit": detail, "doc": rel})
                logger.info("arch-review: committed deferred %s as %s", rel, detail[:12])
            elif outcome == "conflict":
                row["commit_conflict"] = detail
                kept = keep_conflict(unit, content)
                done.append({"unit": unit, "commit": "", "doc": rel,
                             "conflict": detail, "kept": kept})
                logger.warning("arch-review: deferred %s not committed — %s (kept at %s)",
                               rel, detail, kept)
            else:
                done.append({"unit": unit, "commit": "", "doc": rel, "note": detail})
            continue
        ok, detail = commit_doc(root, rel, message)
        if ok:
            row["pending_commit"] = None
            row.pop("pending_commit", None)
            row["reviewed_commit"] = detail
            done.append({"unit": unit, "commit": detail, "doc": rel})
            logger.info("arch-review: committed deferred %s as %s", rel, detail[:12])
        elif detail == "nothing to commit":
            # Somebody else committed or reverted it; nothing is owed.
            row.pop("pending_commit", None)
            done.append({"unit": unit, "commit": "", "doc": rel, "note": detail})
    return done


# ── Scheduling ───────────────────────────────────────────────────────────────


def _queued_for_source(queue: WorkQueue) -> int:
    try:
        depth = queue.depth_by_source().get(NAME, {}) or {}
    except Exception:  # noqa: BLE001 — a depth read must never stop enqueueing
        return 0
    return sum(int(v) for k, v in depth.items() if k in ("queued", "claimed"))


async def enqueue_if_due(queue: WorkQueue, src_cfg: dict) -> None:
    """Top up the queue with the units that have rested longest.

    Ordered by age and bounded three ways: `batch` is what may sit in the
    queue at once, `daily_max` is what may be reviewed in 24 h, and
    `max_open_items` stops the whole pass when its own findings are piling up
    faster than triage drains them. That last one is the R > 1 lesson the
    triage loop paid for: a pass that files faster than the board closes does
    not need better verdicts, it needs an edge cut.
    """
    now = time.time()
    # A review checkout a killed backend left behind (#1462). Before anything
    # can return early: the sweep is the only thing that removes one.
    await asyncio.to_thread(sweep_stale_worktrees)
    state = await asyncio.to_thread(load_state)
    committed = await asyncio.to_thread(commit_pending, state)
    if committed:
        await asyncio.to_thread(save_state, state)

    batch = int(src_cfg.get("batch", DEFAULT_BATCH))
    room = batch - _queued_for_source(queue)
    if room <= 0:
        return

    max_open = int(src_cfg.get("max_open_items", DEFAULT_MAX_OPEN_ITEMS))
    open_now = await asyncio.to_thread(open_review_item_count)
    if open_now >= max_open:
        logger.info("arch-review: %d open review items (bound %d) — skipping this tick",
                    open_now, max_open)
        return

    daily_max = int(src_cfg.get("daily_max", DEFAULT_DAILY_MAX))
    done_today = await asyncio.to_thread(reviews_today, None)
    room = min(room, max(0, daily_max - done_today))
    if room <= 0:
        return

    units = await asyncio.to_thread(all_units, src_cfg)
    due = pending_units(
        units, state, now=now,
        interval_days=float(src_cfg.get("review_interval_days", DEFAULT_REVIEW_INTERVAL_DAYS)),
        retry_spacing=float(src_cfg.get("retry_spacing_seconds", DEFAULT_RETRY_SPACING_SECONDS)),
        max_attempts=int(src_cfg.get("max_attempts", DEFAULT_MAX_ATTEMPTS)))

    priority = int(src_cfg.get("priority", DEFAULT_PRIORITY))
    for unit in due[:room]:
        new_id = queue.enqueue(
            source=NAME, kind="unit",
            payload={"unit": unit["unit"], "kind": unit["kind"], "doc": unit["doc"],
                     "name": unit["name"],
                     "max_turns": int(src_cfg.get("max_turns", DEFAULT_MAX_TURNS)),
                     "spawn_cap": int(src_cfg.get("spawn_cap", DEFAULT_SPAWN_CAP)),
                     "max_delta_lines": int(src_cfg.get("max_delta_lines",
                                                        DEFAULT_MAX_DELTA_LINES)),
                     "max_shrink_pct": int(src_cfg.get("max_shrink_pct",
                                                       DEFAULT_MAX_SHRINK_PCT))},
            priority=priority,
            dedup_key=f"{NAME}:{unit['unit']}")
        if new_id is not None:
            logger.info("Enqueued arch-review %s", unit["unit"])


# ── Execution ────────────────────────────────────────────────────────────────


def _touch_state(unit: str, *, drop: Iterable[str] = (), **fields) -> dict:
    """Read-modify-write one unit's row.

    `max_inflight: 1` and one tick at a time, both on the backend's single
    event loop, so there is no writer to race — the file is small and rewritten
    whole rather than locked.

    `drop` names keys to REMOVE. A stale row key is not inert here: `is_pending`
    reads `due_again_at`, so a refusal record that outlives the pass that
    explains it would keep re-offering a unit whose doc has since been fixed.
    Setting such a key to `None` would leave the key standing, so it is deleted.
    """
    state = load_state()
    row = dict(state.get(unit) or {})
    row.update(fields)
    for key in drop:
        row.pop(key, None)
    state[unit] = row
    save_state(state)
    return row


def _rest_fields(row: dict | None, *, reject: str, kept: str,
                 now_iso: str) -> tuple[dict, tuple[str, ...]]:
    """What a finished pass writes to the picklist, and what it clears.

    Returns `(fields, drop)`. A bound-refused doc edit is the one outcome that
    has to shorten the unit's rest: the review derived a correction, the rail
    threw it away, and the doc is still wrong — which is #3338, whose Ingest unit
    was refused on 2026-09-25 and next ran 2026-10-25, having re-derived the same
    six filings in between. The row therefore carries the reason and the kept
    file verbatim, and `due_again_at` shortens the rest for
    `MAX_REJECT_REQUEUES` refusals running; on the third the field is removed
    from the row and the full interval governs, so a unit whose section cannot be
    corrected inside the bound stops spending queue slots on it.

    Any pass that did not lose its edit ends the streak and clears the record —
    including a pass whose commit was deferred, whose content is already stored
    for `main`, and a pass that found the doc unchanged, which owes nothing.
    """
    streak = int((row or {}).get("reject_streak") or 0)
    if reject:
        streak += 1
        fields: dict = {"doc_rejected": {"reason": reject, "kept": kept, "at": now_iso},
                        "reject_streak": streak}
        if streak <= MAX_REJECT_REQUEUES:
            fields["due_again_at"] = _iso_at(_parse_ts(now_iso) + REJECT_REST_SECONDS)
            return fields, ()
        # Past the cap the field has to be REMOVED, not merely left unwritten:
        # the previous refusal put it there, and a row that keeps it is a unit
        # that keeps the shortened rest the cap exists to take away.
        return fields, ("due_again_at",)
    return ({"reject_streak": 0} if streak else {}), ("doc_rejected", "due_again_at")


def _count_attempt(unit: str, error: str) -> int:
    row = load_state().get(unit) or {}
    n = int(row.get("attempts") or 0) + 1
    _touch_state(unit, attempts=n, last_attempt_at=_now_iso(), last_error=error[:400])
    return n


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iso_at(epoch: float) -> str:
    """Epoch seconds → the ISO stamp the picklist uses, same shape as `_now_iso`.

    `due_again_at` is written as a duration from the refusal, so it must be the
    same representation `_parse_ts` reads back; a naive stamp here would be read
    as local time by the next pass and the rest would come out wrong by the UTC
    offset.
    """
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def _prepare(unit: dict, root: Path) -> dict:
    """Everything the prompt needs, read off disk in one thread hop."""
    slug, kind, name = unit["doc"], unit["kind"], unit.get("name") or ""
    rel = f"{ARCH_DIRNAME}/{slug}.md"
    path = root / rel
    out: dict[str, Any] = {"rel": rel, "path": path, "kind": kind, "slug": slug,
                           "name": name, "heading": "", "section": None,
                           "head": _git(root, "rev-parse", "HEAD").strip()[:12], "error": ""}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        out["error"] = f"doc_missing: {exc}"
        return out
    out["lines"] = len(text.splitlines())
    if kind == "group":
        section = find_section(text, name)
        if section is None:
            out["error"] = f"section_missing: no '## {name}' heading in {rel}"
            return out
        out["section"] = section
        out["heading"] = re.sub(r"^##\s+", "", text.splitlines()[section[0] - 1]).strip()
    return out


async def execute(item: QueueItem) -> dict[str, Any]:
    from workers.sources import get_sources_config
    from scripts.automod import backlog as B

    payload = item.payload or {}
    unit_key = str(payload.get("unit") or "")
    kind = str(payload.get("kind") or "doc")
    slug = str(payload.get("doc") or "")
    name = str(payload.get("name") or "")
    if not unit_key or not slug:
        return {"status": "failed", "summary": "queue item carries no unit"}
    src_cfg = get_sources_config().get(NAME, {}) or {}
    live = repo_root()
    base = {"unit": unit_key, "kind": kind, "doc": slug, "name": name}
    rel = f"{ARCH_DIRNAME}/{slug}.md"

    # 0. A human editing this doc on live right now. Not the unit's fault and
    #    not an attempt: parking a unit because somebody had the file open
    #    would make the picklist stall on exactly the docs being worked on. It
    #    is checked before a worktree is cut, since a review of a doc about to
    #    change would only end in a commit conflict.
    before_live = await asyncio.to_thread(_porcelain, live)
    if rel in before_live:
        return {"status": "skipped", "summary": f"{unit_key}: {rel} has uncommitted edits",
                "meta": {**base, "doc_dirty": True}}

    # 1. The scratch checkout the turn works in (#1462). A failure to cut one
    #    is infrastructure, not the unit's: no attempt, the unit stays due.
    wt, base_sha, cut_error = await asyncio.to_thread(cut_worktree, live, unit_key)
    if wt is None:
        logger.warning("arch-review %s: %s — leaving the unit due", unit_key, cut_error)
        return {"status": "failed", "summary": f"{unit_key}: {cut_error}"[:500],
                "meta": {**base, "infra": True}}
    try:
        return await _review_in(wt, live, base_sha, item, payload, src_cfg, base,
                                before_live, B)
    finally:
        await asyncio.to_thread(remove_worktree, live, wt)


async def _review_in(wt: Path, live: Path, base_sha: str, item: QueueItem, payload: dict,
                     src_cfg: dict, base: dict, before_live: set[str], B) -> dict[str, Any]:
    """One review turn in the scratch checkout `wt`, committed onto `live`."""
    from scripts.automod import state as S

    unit_key, kind, slug, name = base["unit"], base["kind"], base["doc"], base["name"]
    spawn_cap = int(payload.get("spawn_cap") or src_cfg.get("spawn_cap", DEFAULT_SPAWN_CAP))
    max_delta = int(payload.get("max_delta_lines")
                    or src_cfg.get("max_delta_lines", DEFAULT_MAX_DELTA_LINES))
    max_shrink = int(payload.get("max_shrink_pct")
                     or src_cfg.get("max_shrink_pct", DEFAULT_MAX_SHRINK_PCT))

    # 2. Resolve the unit, in the checkout. A doc that is gone or a heading
    #    that has been renamed is the unit's own problem and counts an attempt
    #    — three of them park it until a human fixes the config list or the doc.
    prep = await asyncio.to_thread(_prepare, {"doc": slug, "kind": kind, "name": name}, wt)
    if prep["error"]:
        n = await asyncio.to_thread(_count_attempt, unit_key, prep["error"])
        logger.warning("arch-review %s: %s (attempt %d)", unit_key, prep["error"], n)
        return {"status": "failed", "summary": f"{unit_key}: {prep['error']}"[:500],
                "meta": {**base, "attempts": n}}
    rel, section, heading = prep["rel"], prep["section"], prep["heading"]
    base_blob = await asyncio.to_thread(lambda: _git(wt, "rev-parse", f"HEAD:{rel}").strip())

    # 3. Baselines. The checkout is fresh, so its baseline is whatever git
    #    reports there now (normally nothing). The vault is baselined the same
    #    way because it cannot be sandboxed, but since #5168 a baseline there
    #    feeds a WATCH and not a sweep: step 6 reports what appeared and reverts
    #    only this unit's own ledger entries. Live is fingerprinted too, so a
    #    rewrite of a path already dirty there is reported (#915).
    before_wt = await asyncio.to_thread(_porcelain, wt)
    before_vault = await asyncio.to_thread(vault_dirty, VAULT_ROOT)
    fp_live = await asyncio.to_thread(fingerprints, live, before_live)
    fp_vault = await asyncio.to_thread(fingerprints, VAULT_ROOT, before_vault)

    # 4. The spawn floor, before the turn — an id at or below it that the turn
    #    claims is a merge, not a filing (`B.split_claimed`).
    id_floor = await asyncio.to_thread(B.max_item_id)
    already = await asyncio.to_thread(open_review_items, slug, name if kind == "group" else "")
    groups_cfg = [f"{d}:{n}" for d, n in parse_groups(src_cfg.get("groups")) if d == slug]
    row = (await asyncio.to_thread(load_state)).get(unit_key) or {}
    prompt = build_prompt(
        {"kind": kind, "doc": slug, "name": name}, head=prep["head"],
        last_reviewed=str(row.get("last_reviewed_at") or ""), doc_lines=int(prep.get("lines") or 0),
        section=section, heading=heading, already_filed=already,
        groups_config=groups_cfg if kind == "doc" else None,
        spawn_cap=spawn_cap, max_delta_lines=max_delta, max_shrink_pct=max_shrink,
        today=datetime.now(timezone.utc).strftime("%Y-%m-%d"), root=wt, live=live)

    # 5. The session.
    run: dict = {}
    timed_out = ""
    try:
        run = await run_prompt_in_session(
            prompt, title=f"arch-review: {unit_key}", source=NAME,
            max_turns=int(payload.get("max_turns") or src_cfg.get("max_turns", DEFAULT_MAX_TURNS)),
            priority=1,
            extra_disallowed=list(DISALLOWED),
            final_schema=ARCH_REVIEW_SCHEMA,
            final_schema_prompt=FINAL_SCHEMA_PROMPT)
    except DrainActive as exc:
        # A landing owns the backend. Nothing was written, so nothing to undo;
        # the checkout goes with the `finally`.
        return {"status": "skipped", "summary": f"landing in progress: {exc}"[:500],
                "meta": {**base, "drain_active": True}}
    except TurnTimeout as exc:
        # The turn is gone but its writes are not: the cleanup below still has
        # to run, which is why this does not return here.
        timed_out = str(exc)

    session_id = str(run.get("session_id") or "")
    if not session_id and timed_out:
        # A timed-out turn returns no `run`; `TurnTimeout` names the session in
        # its message, and the live-write revert below needs it most here.
        m = re.search(r"worker turn in (\S+) exceeded", timed_out)
        session_id = m.group(1) if m else ""
    text = str(run.get("text") or "")
    stop_reason = run.get("stop_reason")

    # 6. Stray writes. In the checkout, everything but the one doc is recorded
    #    and reverted (it is discarded anyway; the record is the point). On live
    #    and in the vault, precisely what THIS TURN wrote is reverted, off its
    #    own change ledger — the per-file record with the pre-image, which
    #    refuses a file somebody wrote after the turn did — and anything else
    #    that changed there during the turn is REPORTED, never reverted: a
    #    human, a landing or a nightly must not lose the write, and neither must
    #    the research note a worker settled minutes earlier (#5168).
    strays = await asyncio.to_thread(revert_live_ledger_writes, session_id, live, wt)
    ledgered = {s["path"] for s in strays}
    # The vault gets the same rule and the same instrument. Its change ledger is
    # the only thing there that names a writer, so it is the only route by which
    # this unit may undo a vault path; `revert_strays` books the rest as
    # reported and touches none of it.
    vault_own = await asyncio.to_thread(revert_live_ledger_writes, session_id,
                                        VAULT_ROOT, wt)
    vault_ledgered = {s["path"] for s in vault_own}
    after_wt = await asyncio.to_thread(_porcelain, wt)
    after_vault = await asyncio.to_thread(vault_dirty, VAULT_ROOT)
    after_live = await asyncio.to_thread(_porcelain, live)
    strays += await asyncio.to_thread(revert_strays, wt, before_wt, after_wt, {rel})
    strays += vault_own
    strays += await asyncio.to_thread(revert_strays, VAULT_ROOT, before_vault,
                                      after_vault, vault_ledgered)
    strays += [{"repo": live.name, "path": p,
                "action": "reported (changed on live during the turn; not reverted)"}
               for p in sorted(after_live - before_live) if p not in ledgered]
    # Reported, never reverted — see `modified_preexisting`. A path the ledger
    # already answered for is not reported twice.
    strays += [r for r in await asyncio.to_thread(modified_preexisting, live, fp_live)
               if r["path"] not in ledgered]
    strays += [r for r in await asyncio.to_thread(modified_preexisting, VAULT_ROOT, fp_vault)
               if r["path"] not in vault_ledgered]

    # 7. The doc's own diff, in the checkout, against the bounds. Parsed first,
    #    because whether a large deletion is allowed depends on the status.
    parsed = parse_result(text, run.get("structured"), kind)
    status = (parsed or {}).get("doc_status") or ""
    changed, reject = await asyncio.to_thread(
        check_doc_bound, wt, rel,
        max_delta_lines=max_delta, max_shrink_pct=max_shrink,
        allow_shrink=status in ("superseded", "aspirational"),
        section=section if kind == "group" else None)
    kept_rejected = ""
    if changed and reject:
        changed = False
        # The bound stands — nothing of this edit reaches live — but the
        # correction has to outlive the worktree, or a review that found the
        # right answer is charged the full interval as though it had found
        # nothing (#3338).
        kept_rejected = await asyncio.to_thread(keep_rejected, unit_key, wt, rel)
        logger.warning("arch-review %s: doc edit rejected — %s%s", unit_key, reject,
                       f" (kept at {kept_rejected})" if kept_rejected else
                       " (and the content could not be kept)")

    # 8. Infra-shaped: the harness never got a completion. Not the unit's
    #    fault, so it costs no attempt and the unit stays due.
    if not timed_out and not text.strip() and stop_reason is None:
        errs = "; ".join(str(e)[:160] for e in (run.get("errors") or [])[:2])
        why = f"turn produced nothing ({errs or 'no error reported'})"
        logger.warning("arch-review %s: %s — leaving the unit due", unit_key, why)
        # A turn that produced no text can still have run Bash, so this surface
        # is checked too rather than only the one that reaches a verdict — a
        # guard on one of two return paths is no guard.
        head_moved = await asyncio.to_thread(live_head_moved, live, base_sha, "")
        if head_moved:
            logger.warning("arch-review %s: live HEAD moved during a turn that "
                           "committed nothing: %s -> %s", unit_key,
                           head_moved["from"][:12], head_moved["to"][:12])
        return {"status": "failed", "summary": f"{unit_key}: {why}"[:500],
                "meta": {**base, "session_id": session_id, "infra": True,
                         "stray_writes": strays, "live_head_moved": head_moved}}

    # 9. Verify what it claims it filed.
    filed_claim = list((parsed or {}).get("filed") or [])
    spawned, merged = await asyncio.to_thread(
        B.split_claimed, filed_claim, id_floor=id_floor, self_id=0)
    # `split_claimed` drops an id with no file on disk — correct for the
    # spawn/merge split, and wrong as the last word on a `FILED:` claim: an id
    # the model invented is the one thing `filed_unverified` most needs to say.
    missing = [i for i in filed_claim if i not in spawned and i not in merged]
    filed, unverified = [], list(missing)
    for i in spawned:
        ok = await asyncio.to_thread(_filed_item_exists, i, slug,
                                     name if kind == "group" else "")
        (filed if ok else unverified).append(i)
    unverified.sort()
    appended = list((parsed or {}).get("appended_to") or [])
    over_cap = max(0, len(filed) - spawn_cap)

    # 10. Commit the one doc onto live — only a timed-out turn's half edit is
    #     never committed. A drain or the lock defers it with the content kept
    #     in the state dir; a live doc that moved is a conflict, never an
    #     overwrite.
    commit_sha, commit_note, commit_conflict, conflict_kept = "", "", "", ""
    if changed and timed_out:
        changed = False
        commit_note = "turn timed out; half edit not committed"
    if changed:
        content = await asyncio.to_thread((wt / rel).read_bytes)
        message = _commit_message(unit_key, status or "reviewed")
        outcome, detail = await asyncio.to_thread(
            commit_reviewed, live, rel, content, base_blob, message)
        if outcome == "committed":
            commit_sha = detail
        elif outcome == "deferred":
            commit_note = detail
            pending = await asyncio.to_thread(
                store_pending, unit_key, rel, content, base_blob, message)
            await asyncio.to_thread(_touch_state, unit_key, pending_commit=pending)
            logger.info("arch-review %s: commit of %s deferred to the next tick (%s)",
                        unit_key, rel, detail)
        elif outcome == "conflict":
            commit_conflict = detail
            conflict_kept = await asyncio.to_thread(keep_conflict, unit_key, content)
            logger.warning("arch-review %s: %s — not committed, kept at %s",
                           unit_key, detail, conflict_kept)
        elif outcome == "noop":
            changed = False
            commit_note = detail
        else:
            commit_note = detail
            logger.warning("arch-review %s: commit of %s failed — %s", unit_key, rel, detail)

    # 11. The record. A timeout is a real attempt: the turn had its budget.
    #     `live_head_moved` is the witness the porcelain baselines cannot be
    #     (#2604): a commit cleans up after itself, so `after_live - before_live`
    #     is empty for exactly the write this source has no revert for.
    now_iso = _now_iso()
    head_moved = await asyncio.to_thread(live_head_moved, live, base_sha, commit_sha)
    if head_moved:
        logger.warning("arch-review %s: live HEAD moved during the turn and this "
                       "source did not commit it: %s -> %s", unit_key,
                       head_moved["from"][:12], head_moved["to"][:12])
    # The picklist consequence. `row` is the row as it stood BEFORE this turn,
    # which is what makes the streak consecutive: it counts refusals running,
    # and this pass contributes at most one to it.
    rest, rest_drop = _rest_fields(row, reject=reject, kept=kept_rejected, now_iso=now_iso)
    event = {"event": "arch_review", "unit": unit_key, "kind": kind, "doc": slug,
             "name": name, "verdict": status or None,
             "grouping": (parsed or {}).get("grouping"),
             "doc_updated": bool(changed), "doc_update_rejected": reject or "",
             "doc_update_kept": kept_rejected,
             "commit": commit_sha, "commit_deferred": commit_note,
             "commit_conflict": commit_conflict, "conflict_kept": conflict_kept,
             "live_head_moved": head_moved,
             "base": base_sha, "base_blob": base_blob, "worktree": str(wt),
             "filed": filed, "filed_unverified": unverified, "merged": merged,
             "appended_to": appended, "spawn_cap": spawn_cap,
             "spawned_over_cap": over_cap, "id_floor": id_floor,
             "stray_writes": strays, "session_id": session_id,
             "stop_reason": stop_reason, "num_turns": run.get("num_turns"),
             "verdict_source": (parsed or {}).get("source") or "",
             "structured_error": str(run.get("structured_error") or ""),
             "finalizer_tokens": run.get("finalizer_tokens"),
             "timed_out": bool(timed_out)}
    try:
        await asyncio.to_thread(S.append_event, event)
    except Exception as exc:  # noqa: BLE001 — the ledger is not the work
        logger.warning("arch-review %s: could not append the ledger event: %s", unit_key, exc)

    if timed_out:
        n = await asyncio.to_thread(_count_attempt, unit_key, timed_out)
        return {"status": "failed", "summary": f"{unit_key}: {timed_out}"[:500],
                "response": text,
                "meta": {**base, "session_id": session_id, "turn_timeout": True,
                         "attempts": n, "stray_writes": strays, "filed": filed}}

    await asyncio.to_thread(
        _touch_state, unit_key, drop=rest_drop,
        last_reviewed_at=now_iso, reviewed_commit=(commit_sha or prep["head"]),
        verdict=status or None, grouping=(parsed or {}).get("grouping"),
        filed=filed, attempts=0, last_attempt_at=now_iso, last_error="",
        section_missing=False, commit_conflict=commit_conflict or None, **rest)

    bits = [f"{unit_key}: {status or 'no verdict'}"]
    if (parsed or {}).get("grouping"):
        bits.append(f"grouping {parsed['grouping']}")
    if commit_sha:
        bits.append(f"doc committed {commit_sha[:12]}")
    elif reject:
        # The row and the file are the durable record; the runs table is what a
        # person queries, and "rejected" on its own is what let six units vanish
        # for a month behind a summary that read like a clean review (#3338).
        kept_bit = f"kept at {kept_rejected}" if kept_rejected else "content NOT kept"
        due = rest.get("due_again_at") or ""
        due_bit = (f"due again {due}" if due else
                   f"rest not shortened ({rest.get('reject_streak')} refusals running)")
        bits.append(f"doc edit rejected ({reject}; {kept_bit}; {due_bit})")
    elif commit_conflict:
        bits.append(f"doc not committed: {commit_conflict}")
    elif commit_note:
        bits.append(f"doc commit deferred ({commit_note})")
    if filed:
        bits.append("filed " + ", ".join(f"#{i}" for i in filed))
    if merged:
        bits.append("merged into " + ", ".join(f"#{i}" for i in merged))
    if appended:
        bits.append("appended to " + ", ".join(f"#{i}" for i in appended))
    if unverified:
        bits.append(f"{len(unverified)} unverified id(s)")
    if strays:
        bits.append(f"{len(strays)} stray write(s)")
    if head_moved:
        bits.append(f"live HEAD moved {head_moved['from'][:12]}"
                    f"->{head_moved['to'][:12]}, not by this source")
    return {
        "status": "success",
        "summary": ", ".join(bits)[:500],
        "artifact_path": str(live / rel),
        "response": text,
        "meta": {**base, "session_id": session_id, "verdict": status,
                 "grouping": (parsed or {}).get("grouping"),
                 "doc_updated": bool(changed), "doc_update_rejected": reject or "",
                 "doc_update_kept": kept_rejected, "due_again_at": rest.get("due_again_at") or "",
                 "reject_streak": int(rest.get("reject_streak") or 0),
                 "live_head_moved": head_moved,
                 "commit": commit_sha, "commit_deferred": commit_note,
                 "commit_conflict": commit_conflict, "conflict_kept": conflict_kept,
                 "filed": filed, "filed_unverified": unverified, "merged": merged,
                 "appended_to": appended, "stray_writes": strays,
                 "stop_reason": stop_reason, "num_turns": run.get("num_turns"),
                 "verdict_source": (parsed or {}).get("source") or "",
                 "parsed": parsed is not None},
    }


# ── a doc commit waits for a gated round to land (the 2026-12-23 landing review,
# finding 4) ────────────────────────────────────────────────────────────────
#
# A commit onto live `main` while a round's gate runs, or after it passed and
# before it lands, sends that round's landing into a full re-gate (the chase):
# in 9 of the 19 chases of the week to 2026-12-23 the first moved commit was an
# arch-review doc commit, and in all 19 the moved range shared no path with the
# round. So the commit waits — the content is already kept in the state dir and
# retried every tick — until no round is gating, gated-and-unlanded, or landing.
# A stored commit older than `DEFER_FOR_GATES_MAX_S` goes in anyway: with rounds
# back to back the loop is rarely free, and a doc held for ever is a doc lost
# to the next review's conflict.

DEFER_FOR_GATES_MAX_S = 6 * 3600.0


def _landing_defers_commit() -> str:
    """Why a doc commit should wait for a round, `""` when it need not."""
    from scripts.automod import state as S
    try:
        rounds = S.round_gates_unlanded()
    except Exception:  # noqa: BLE001 — a read that fails defers nothing
        return ""
    if not rounds:
        return ""
    return (f"round {rounds[0]} has a gate running or passed and not yet landed"
            + (f" (+{len(rounds) - 1} more)" if len(rounds) > 1 else "")
            + "; a commit now would make its landing re-run the whole gate")


def _deferred_too_long(pending: dict) -> bool:
    """A stored commit held past `DEFER_FOR_GATES_MAX_S` no longer waits for
    gates (the drain and the locks still hold it). A row from before
    `stored_ts` existed is treated as old."""
    try:
        stored = float(pending.get("stored_ts") or 0)
    except (TypeError, ValueError):
        stored = 0.0
    return time.time() - stored > DEFER_FOR_GATES_MAX_S
