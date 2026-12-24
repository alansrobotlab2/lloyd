"""The automod scorecard: is the unattended loop earning its keep?

Every gate rung was green on everything the loop landed in its first four
days, and that told us nothing about whether it was useful: 7 items closed
against 148 new drafts, 41% of structured verdicts silently falling back to
regex, one landed round that skipped an acceptance clause outright. The
numbers that would have said so were all on disk — the ledger, the backlog's
front matter, `workers.db`, `git log` — and nobody was adding them up.

`compute()` adds them up for a window and returns one row; `render()` prints
it as a table; `record()` appends the row to `scorecard.jsonl` in the automod
state dir so the trend survives. Read-only against everything it measures.
Stdlib + yaml, no app imports: this runs from the CLI, from the dashboard's
thread pool, and eventually from a nightly task, and must not drag the
application in behind it.

The metrics, each defined where it is computed:

  1  acceptance_hit_rate     met / landed rounds with an outcome
  2  audit_delta             grader-met clauses / author-met clauses (review rung)
  3  review                  refusals, in-turn fixes, re-offers, escalations
  4  spawn_ratio             filed / closed, triage and implement separately;
                             merges, appended findings, expiries, and the
                             open self-spawned gauge against its bound
  5  human_touch             landed rounds whose added lines a later non-`lloyd`
                             commit removed within 7 d
  6  test_honesty            findings per gated round, grader + deterministic
  7  bookkeeping             nameless deferrals, stranded landings, bare aborts
  8  verdict_plumbing        regex-fallback rate, truncations
  9  throughput              items closed/day, median turns, gate time per round,
                             median full gate, red-tree passes and items
 10  rollbacks               count (precision is a human judgment; recorded null)
 11  grouping                clusters formed, group triages and what they judged
 12  arch review             units reviewed, docs edited vs rejected, what was filed
 13  board net flow          items created minus items closed, 24 h and 7 d
 14  autocode duty cycle     share of the window with an implement turn in flight
 15  human overrides         decision events that name the person who made them
 16  guard denials           refusals journaled by every guard, by guard and
                             session class (app/harness/denial_journal.py)
 17  install provenance      unattended install decisions by outcome, from
                             the provenance journal (app/harness/supply_chain.py)
 18  tree growth             lines added and deleted on main, tests / prose / other
 19  derived work            share of new items that only witness, record or pin
                             an earlier item's claim; how many owed-check filed
 20  tests rung              median wall seconds of the gate's `tests` rung
 21  inflow yield            per source, over 30 d: items filed, landed, still
                             open (scripts/automod/source_yield.py)
"""

from __future__ import annotations

import argparse
import functools
import json
import re
import statistics
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml
import sys
# Run by path (`python …/scripts/automod/scorecard.py`), which puts this file's own directory on
# `sys.path[0]` and not the checkout: without the insertion below, `app.data_root`
# raises `ModuleNotFoundError` and the reader silently never runs. Same reason as
# `scripts/skill_lint.py`'s insertion. (#3403)
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from app.data_root import vault_root  # noqa: E402
from app import frontmatter as _fm  # noqa: E402 — stdlib-only leaf, see below

# `app/kg_store.py:48` shape, for the reason in `app/routers/dashboard.py`:
# `compute` parses the front matter of every board file twice per call
# (`_self_spawned_gauge` and the stranded-landings loop), and on those files
# libyaml is 15.1x the pure-Python scanner `yaml.safe_load` is pinned to. The
# `import yaml` used to sit inside `_frontmatter`, which is why the swap has to
# be at the call site — see `tests/test_dashboard_yaml_loader.py`.
try:  # ~15x faster than the pure-Python loader; all input is our own files
    from yaml import CSafeLoader as _YamlLoader  # type: ignore
except ImportError:  # pragma: no cover
    from yaml import SafeLoader as _YamlLoader  # type: ignore

LIVE_ROOT = Path(__file__).resolve().parent.parent.parent
HUMAN_TOUCH_DAYS = 7
# The loop's own git identities before landings credited Alan as the author
# (2026-09-26, 9407ddd1). Row 5 no longer reads authorship to find the loop:
# a landing is authored as Alan by design, so an author test counted every
# landing that revised an earlier one as a person undoing it (64% on
# 2026-09-27). The ledger's landed commits are the loop's; these names only
# catch commits from before that, and rounds that committed as themselves.
AUTOMOD_AUTHOR = "lloyd"
LOOP_AUTHORS = frozenset({"lloyd", "autocode"})
_HONESTY_RE = re.compile(r"^\+.*(\bor\s+True\b|^\+\s*assert\s+True\b)", re.M)

# ── who counts as a person, and where their words live ────────────────────
#
# There is no canonical person-name source in the checkout to import: `grep -rn
# "Alan" --include=*.py --include=*.yaml` outside `tests/`, `architecture/` and
# `_pipeline/` returns comments only (`app/uptake.py:7`,
# `scripts/automod/backlog.py:77,210`, `agent-services/livekit_worker.py:483`).
# `config.yaml` is not the place either — it is human-only for the loop, which is
# one of the gate's standing denials — so the list lives beside the one reader
# that uses it. `people/alan/` is the vault's own record of the name; adding a
# second human means adding them here and nowhere else.
PERSON_NAMES = ("Alan",)
# The ledger fields a decision is recorded in. Over 6,283 rows (2026-09-17
# 21:14Z), 87 events name a person in `reason` (62) or `note` (26); the rest of
# the census (`response_tail` 16, `evidence` 15, `summary` 14,
# `next_pick_reason` 13, `acceptance` 7, `name` 5, `goal` 3) carries prose that
# quotes a person while describing something else — an `evidence` block reciting
# a directive is not itself a decision, and listing it would double-count the
# decision it quotes.
OVERRIDE_FIELDS = ("reason", "note")
# Cap on the rows the section carries, not on what it counted: `count` is what is
# listed, `found` is what the window held. It is a runaway guard, not a budget: a
# 14-day window held 87 person-named events on 2026-09-17 (measured through
# `compute`, not counted by hand), which is ~6 a day, so 120 rows is ~4 weeks of
# overrides — no window anyone reports on is truncated, and `--since all` over a
# 6,283-row ledger cannot fill a response unboundedly. That the cap is not biting
# at 2 weeks is itself worth stating, because a cap set below the window's real
# volume would silently drop an override from the listing while the premise of this
# section is that an override in the window is listed. The cost of carrying the
# sentences verbatim is size, and it is measured: the row without this section is
# 2,736 bytes over the live ledger, with it 33,436 — inside a `/api/dashboard`
# response that was 19,727 bytes, whose `automod` section was 2,827 of them, and
# which `_automod()` caches for 60 s (`app/routers/dashboard.py:1012`). Rows are
# newest-first and `found` is reported beside `count`, so if the cap ever does
# bite, the report says so in its own numbers.
OVERRIDE_ROW_CAP = 120
# Longest verbatim quote the text report prints. The JSON carries the whole
# string; the longest override text on the live ledger is 649 chars and a table
# row is not where a paragraph belongs.
OVERRIDE_RENDER_CHARS = 160
# How many overrides the text report names by reference after the newest one. The
# newest gets its sentence; the rest of a 87-row window would not fit a line.
OVERRIDE_REFS_SHOWN = 5


def _person_named(value: object) -> str | None:
    """The first person named in `value`, or None.

    Whole-word and case-sensitive: `memory/alan/2026-06-20.md` is the one ledger
    string that matches `alan` without being a person, and a path is not an
    override.
    """
    if not isinstance(value, str) or not value:
        return None
    for name in PERSON_NAMES:
        if re.search(rf"\b{re.escape(name)}\b", value):
            return name
    return None


# ── inputs ───────────────────────────────────────────────────────────────

def _events(ledger: Path) -> list[dict]:
    """Every ledger row in the window's reach, from the shared decode.

    `scripts.automod.state.ledger_rows` reads and decodes the file at most once
    per change to it, so `compute` arriving here — and `backlog._ledger_events`
    arriving at the same rows from the other side — costs one read between them
    instead of one each. Same contract as before for this caller: a missing or
    unreadable ledger is `[]`, a malformed line is skipped. Rows are shared
    read-only objects; the metrics below build their own lists off them.
    """
    from scripts.automod import state as S

    return S.ledger_rows(ledger)


def _self_spawned_gauge(all_events: list[dict], backlog_dir: Path, now: float) -> dict:
    """How much of the board is the loop's own unjudged output, and whether
    any of it is older than the bound expiry maintains. `over_bound` should
    read 0; anything else means the expiry sweep is off or not running.
    All-time events, not the window: an item triaged last month is judged.
    """
    # Stdlib-only modules, imported lazily so the CLI stays light: the tag
    # rule and the bound live in one place and are not restated here.
    # `loop_spawn_tag`, never `loop_spawn_tags` — the gauge used to do its own
    # `tags & loop_spawn_tags()` here, which is a second copy of the test and so
    # a second chance to get it wrong: it saw the enumerated mints and missed
    # every `spawned-by-<session>` tag, under-counting the loop's own open
    # output by 10 % (43 items of 412, measured 2026-09-17, #1160).
    from app.backlog_tags import normalize_tags
    from scripts.automod.backlog import (BLOCKER_TAG, EXPIRY_EXEMPT_TAGS, blocker_liveness,
                                         blocker_targets, load_item, loop_spawn_tag,
                                         spawn_expiry_days)
    bound_days = spawn_expiry_days()
    targets: dict[int, int] | None = None

    def _status_in_dir(iid: int) -> str | None:
        for p in backlog_dir.glob(f"{int(iid)}-*.md"):
            return str(_frontmatter(p).get("status", "draft"))
        return None
    judged: set[int] = set()
    for e in all_events:
        if e.get("item_id") is None:
            continue
        if e.get("event") in ("backlog_triage", "backlog_implement", "backlog_expired"):
            try:
                judged.add(int(e["item_id"]))
            except (TypeError, ValueError):
                continue
    count = over = 0
    oldest = 0.0
    if backlog_dir.exists():
        for path in backlog_dir.glob("*.md"):
            m = re.match(r"^(\d+)[-_]", path.name)
            if not m:
                continue
            fm = _frontmatter(path)
            # The one coercion every tag reader shares: the eval digest has
            # written `tags` as a string that looks like a list.
            tags = set(normalize_tags(fm.get("tags")))
            if not loop_spawn_tag(tags):
                continue
            if fm.get("status") not in ("draft", "up_next", "in_progress"):
                continue
            count += 1
            age = 0.0
            try:
                created = datetime.fromisoformat(str(fm.get("created") or "").replace("Z", "+00:00"))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                age = (now - created.timestamp()) / 86400
            except ValueError:
                pass
            oldest = max(oldest, age)
            if (fm.get("status") == "draft" and int(m.group(1)) not in judged
                    and not (tags & EXPIRY_EXEMPT_TAGS) and age >= bound_days):
                if BLOCKER_TAG in tags:
                    # Expiry skips a live blocker, so the gauge must too.
                    item = load_item(path)
                    if targets is None:
                        targets = blocker_targets(events=all_events)
                    if item is not None and blocker_liveness(item, targets, _status_in_dir)[0]:
                        continue
                over += 1
    return {"count": count, "oldest_days": round(oldest, 1),
            "bound_days": bound_days, "over_bound": over}


#: path+limit -> ((mtime_ns, size), parsed dict) — `app.frontmatter`'s one store,
#: shared with the dashboard's own board walk. See `front_matter_of`.
_FM_MEMO = _fm.FM_MEMO
_FM_MEMO_MAX = _fm.FM_MEMO_MAX


def _frontmatter_from_block(block: str) -> dict:
    """The block `app.frontmatter` cut, as a dict — {} if it is not one.

    Parses through `_YamlLoader` (libyaml's `CSafeLoader` where available), not
    `yaml.safe_load` — see the import above. The `import yaml` that used to sit
    inside this function is the trap: a reader that "fixed" the loader by
    editing the module attribute would have left this line on the pure-Python
    scanner, and every check that only inspects an attribute would agree that
    it was fixed. It stays in THIS module for that reason even though the read
    and the fence rule moved to `app.frontmatter` (#3860): the shared reader is
    handed this function as its `parse_block`, so the `yaml.load` call site the
    #1204 guard counts constructions of is still here.
    """
    try:
        fm = yaml.load(block, Loader=_YamlLoader)
    except Exception:
        return {}
    return fm if isinstance(fm, dict) else {}


def _frontmatter(path: Path) -> dict:
    """First YAML block of a markdown file, or {} if there isn't one.

    `app.frontmatter.front_matter_of` with this module's parse: the fence rule is
    the one every writer of these files uses (`split_frontmatter`), and the parse
    cache is the one the dashboard's board walk fills. This function used to glob
    the whole board on its own — `compute` reached 11,875 YAML documents for the
    4,754 files it walks, ~6.8 s of a ~15 s cold dashboard cycle — and each of
    its sections re-read files another section had already parsed. A changed file
    is a different key, so a re-run of the scorecard sees today's edits.
    """
    return _fm.front_matter_of(path, _frontmatter_from_block)


def _ts(e: dict) -> float:
    try:
        return float(e.get("ts") or 0)
    except (TypeError, ValueError):
        return 0.0


def _median(xs: list[float]) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 1) if xs else None


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 3) if den else None


def _git_log(repo: Path, since_ts: float) -> list[dict]:
    """Commits since `since_ts` with author, time and touched files."""
    since = datetime.fromtimestamp(since_ts, tz=timezone.utc).isoformat()
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), "log", f"--since={since}",
             "--format=%x1e%H%x1f%an%x1f%ct%x1f%s", "--name-only"],
            capture_output=True, text=True, timeout=60, check=False)
    except Exception:
        return []
    out: list[dict] = []
    for chunk in r.stdout.split("\x1e"):
        chunk = chunk.strip("\n")
        if not chunk:
            continue
        head, _, files = chunk.partition("\n")
        parts = head.split("\x1f")
        if len(parts) < 4:
            continue
        out.append({"sha": parts[0], "author": parts[1], "ct": float(parts[2] or 0),
                    "subject": parts[3], "files": [f for f in files.splitlines() if f.strip()]})
    return out


def _commit_diff(repo: Path, sha: str) -> str:
    """`git show -U0` of one commit, every file. Memoised per (repo, sha): a
    commit's diff never changes, and rows 5 and 6 both read it."""
    return _commit_diff_cached(str(repo), sha)


@functools.lru_cache(maxsize=4096)
def _commit_diff_cached(repo: str, sha: str) -> str:
    try:
        r = subprocess.run(["git", "-C", repo, "show", "--format=", "--unified=0",
                            "--no-renames", "--no-color", sha],
                           capture_output=True, text=True, timeout=60, check=False)
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


def _diff_lines(diff: str) -> dict[str, tuple[list[str], list[str]]]:
    """`{path: (added, removed)}` from a `-U0` diff, the marker stripped.

    `---`/`+++` are read as file names only in a file's header, before its
    first hunk: inside a hunk `--- x` is a removed line that began `-- x`."""
    out: dict[str, tuple[list[str], list[str]]] = {}
    cur: tuple[list[str], list[str]] | None = None
    header = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            cur, header = None, True
        elif header and line.startswith("@@"):
            header = False
        elif header and line.startswith(("--- ", "+++ ")):
            path = line[4:]
            if path == "/dev/null":
                continue
            path = path[2:] if path[:2] in ("a/", "b/") else path
            cur = out.setdefault(path, ([], []))
        elif header:
            continue
        elif cur is not None and line.startswith("+"):
            cur[0].append(line[1:])
        elif cur is not None and line.startswith("-"):
            cur[1].append(line[1:])
    return out


#: Entries `functools.lru_cache` keeps for `_parsed_diff`. The live window's
#: diff text measured 33.1 MB across 660 commits — ~50 KB a commit, and a
#: parsed one costs about the same — so 512 entries is tens of MB, and it is a
#: little more than the 431 unique commits one `compute` pass actually reads.
PARSED_DIFF_CACHE = 512


@functools.lru_cache(maxsize=PARSED_DIFF_CACHE)
def _parsed_diff(repo: str, sha: str) -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
    """`_diff_lines` of one commit, split ONCE per `(repo, sha)`.

    `_commit_diff_cached` memoises a commit's diff *text*, so the forks stopped
    multiplying — but every landing pair still re-ran `_diff_lines` over that
    text, and a commit several landings share was re-split once per landing.
    Measured on the live tree, 2026-09-27: **1,414 parses of 211 MB of diff
    against 431 unique commits**, with row 5 costing 3.5 s of the 6.5 s a
    `compute` pass takes — which is why one cold `/api/dashboard` cycle measured
    7.50 s against an 8.0 s budget and went red (item #1673). Re-measured with
    this cache in place, the same cycle took 6.11, 6.00 and 6.50 s on that board
    — the spread is machine load, and the 8.0 s bound is ~20 % clear instead of
    3 % clear.

    The values are tuples, not the lists `_diff_lines` builds: this result is
    shared by every reader of this commit, so a caller that mutated it would
    corrupt another landing's verdict. Row 5 only reads it.

    Bounded because a parsed diff costs about what its text does, and the cap is
    set just above the unique-commit count of one window: a window is served
    whole, and the first things evicted are commits an older window read.
    """
    return {path: (tuple(plus), tuple(minus))
            for path, (plus, minus) in _diff_lines(_commit_diff(Path(repo), sha)).items()}


def _tests_diff(diff: str) -> str:
    """The `tests/` sections of a diff, as row 6 has always read it."""
    keep, out = False, []
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            keep = " b/tests/" in line
        if keep:
            out.append(line)
    return "\n".join(out)


# A line is only evidence of being undone if it says something: a lone `)`,
# `}` or blank line is removed and re-added by every reformat.
_MEANINGFUL = re.compile(r"[A-Za-z0-9]")


def _undone_by_hand(repo: Path, landing: dict, later: list[dict]) -> bool:
    """Row 5: whether a later non-`lloyd` commit removed a line this landing added.

    The old question — "did any later human commit touch a file the landing
    touched" — was answered yes 88% of the time in the week to 2026-09-24,
    because 350 of 381 commits on `main` were a person's and they share files
    with everything. Removing a line the loop wrote is what cleaning up after
    the loop actually looks like (Alan's ruling on the plan, 2026-09-24).
    """
    sha = str(landing.get("commit") or "")
    if not sha:
        return False
    key = str(repo)
    added = {path: {ln.strip() for ln in plus if _MEANINGFUL.search(ln)}
             for path, (plus, _minus) in _parsed_diff(key, sha).items()}
    added = {path: lines for path, lines in added.items() if lines}
    if not added:
        return False
    for c in later:
        shared = added.keys() & set(c["files"])
        if not shared:
            continue
        theirs = _parsed_diff(key, c["sha"])
        for path in shared:
            removed = {ln.strip() for ln in (theirs.get(path) or ((), ()))[1]}
            hits = added[path] & removed
            if hits and not all(_carried(ln, theirs) for ln in hits):
                return True
    return False


def _is_subsequence(short: str, long: str) -> bool:
    it = iter(long)
    return all(ch in it for ch in short)


def _carried(line: str, diff: dict[str, tuple[list[str], list[str]]]) -> bool:
    """Whether the commit that removed `line` also added a line containing it
    with characters only inserted — `import autonomy` -> `from app import
    autonomy`, `autonomy.py:77` -> `app/autonomy.py:77`. That is a line edited
    around, not undone. Moving the root modules into app/ (f9863c64) rewrote
    every import of them and row 5 booked it as a person undoing 46 landings.
    A substitution (`return 1` -> `return 3`) is not carried."""
    return any(len(a) > len(line) and _is_subsequence(line, a.strip())
               for plus, _ in diff.values() for a in plus)


def _full_gate_median(ledger: Path) -> float | None:
    try:
        from scripts.automod.backlog import gate_duration_stats
        stats = gate_duration_stats(ledger)
    except Exception:  # noqa: BLE001 — a scorecard cell is never the scorecard
        return None
    return round(float(stats["median_s"]), 1) if stats.get("n") else None


# ── the row ──────────────────────────────────────────────────────────────

def _duty_cycle(ev: list[dict], since: float, now: float) -> dict[str, Any]:
    """Row 14: how much of the window had an autocode implement turn in
    flight, and what the idle gaps were waiting on.

    Alan's rule (2026-09-15): an autocoder round runs 100% of the time. A
    turn is `backlog_implement` `started` until its `finished`,
    `infra_failed` or `skipped` row (an open one runs to `now`). A gap of at
    least a minute between turns is classified by what sits in it, first
    match in `GAP_CLASSES`: a `promoted` row makes it a `promotion_gap` (an
    idle gap that CONTAINS a promotion — not the landing's own time, which
    `waits` measures), a `round_aborted` row an abort's finalizer and the
    retry, a `restart` row a human restart, anything else `other`.
    `rate` is None with no turn in the window: unmeasured, not perfect.
    """
    spans: list[tuple[float, float]] = []
    open_at: dict[int, float] = {}
    for e in ev:
        if e.get("event") != "backlog_implement":
            continue
        iid = int(e.get("item_id") or 0)
        ph = str(e.get("phase") or "")
        if ph == "started":
            open_at[iid] = _ts(e)
        elif ph in ("finished", "infra_failed", "skipped") and iid in open_at:
            spans.append((open_at.pop(iid), _ts(e)))
    spans.extend((t, now) for t in open_at.values())
    spans = sorted((max(a, since), min(b, now)) for a, b in spans if b > since and a < now)
    merged: list[list[float]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    window = max(1.0, now - since)
    busy = sum(b - a for a, b in merged)
    idle: dict[str, float] = {}
    gaps: dict[str, int] = {}
    largest = 0.0
    marker_events = {m for _cls, events in GAP_CLASSES for m in events}
    markers = [e for e in ev if e.get("event") in marker_events]
    for i in range(len(merged) - 1):
        end, nxt = merged[i][1], merged[i + 1][0]
        gap = nxt - end
        if gap < 60:
            continue
        kinds = {str(e["event"]) for e in markers if end - 60 <= _ts(e) <= nxt + 5}
        cls = next((c for c, events in GAP_CLASSES if kinds & set(events)), "other")
        idle[cls] = idle.get(cls, 0.0) + gap
        gaps[cls] = gaps.get(cls, 0) + 1
        largest = max(largest, gap)
    return {"rate": (busy / window) if merged else None,
            "busy_hours": round(busy / 3600, 1), "window_hours": round(window / 3600, 1),
            "turns": len(merged), "gaps": sum(gaps.values()),
            "idle_minutes": {k: round(v / 60, 1) for k, v in sorted(idle.items())},
            "gap_counts": dict(sorted(gaps.items())),
            "largest_gap_minutes": round(largest / 60, 1),
            "waits": _landing_waits(ev)}


# Row 14's idle-gap classes, first match wins. A class is a name and the
# ledger events whose presence in (or a minute before) a gap claims it.
GAP_CLASSES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # A land-train flush (`restart_flushed`) is the restart a landing used to
    # be, and is classed with it.
    ("promotion_gap", ("promoted", "restart_flushed")),
    ("abort", ("round_aborted",)),
    ("restart", ("restart",)),
)
# The waits a landing records, as `(key, ledger event)`; each row carries
# `waited_s`. An eager landing's restart (drain, stop, boot, verify) writes no
# such row, so it is reported as not measured rather than folded into a class;
# a land-train flush does (`restart_flushed`, `waited_s` = its idle wait).
LANDING_WAITS: tuple[tuple[str, ...], ...] = (
    ("settle", "land_wait_settle"),
    ("rounds", "land_wait_rounds"),
    ("flush", "restart_flushed"),
    # 2026-12-24 (landing review finding 6): the same `restart_flushed` row's wait
    # for sibling rounds before the flush, which `flush` above never counted —
    # 177 min over 15 flushes in the fortnight to 2026-12-23, max 46 min.
    ("flush_rounds", "restart_flushed", "waited_rounds_s"),
)


def _landing_waits(ev: list[dict]) -> dict[str, Any]:
    """What the landings spent waiting, split by which wait it was.

    The `promotion_gap` idle class above says a gap had a `promoted` row near it; it
    cannot say whether the loop was waiting out an observation window
    (`wait_for_settle`) or a sibling round's turn (`wait_for_rounds`). Those
    have different fixes — one is the window's length, the other is depth — and
    conflating them is how the 2026-09-20 read of this row first attributed the
    whole 7.7 h to the window. Both rows carry `waited_s`; a landing that
    skipped a wait records it as ~0 rather than not at all, so `n` counts rows
    and `waited` counts only the ones that actually blocked.

    `flush` is the land train's restart (`restart_flushed`, `waited_s` = the
    idle wait it spent): with `automod.landing.defer_restart` on, that is where
    the drain the other two used to precede has gone.
    """
    out: dict[str, Any] = {}
    for key, event, *field in LANDING_WAITS:
        name = field[0] if field else "waited_s"
        secs = [float(e.get(name) or 0) for e in ev if e.get("event") == event]
        real = [s for s in secs if s > 1]
        out[key] = {"n": len(secs), "waited": len(real),
                    "minutes": round(sum(real) / 60, 1),
                    "median_s": round(statistics.median(real), 1) if real else None,
                    "max_s": round(max(secs), 1) if secs else None}
    return out


def _blocking(findings) -> bool:
    return any(isinstance(f, dict) and str(f.get("severity") or "blocking") == "blocking"
               for f in findings or [])


def _seam_only_refusal(e: dict) -> bool:
    """A `review` row that sent the round back (`kind: retry`) with every clause
    graded `met`, no blocking test-honesty finding or precheck, and an
    unverified seam — i.e. refused on the seam alone."""
    clauses = e.get("clauses") or []
    return (e.get("kind") == "retry" and bool(clauses)
            and all(isinstance(c, dict) and c.get("verdict") == "met" for c in clauses)
            and not _blocking(e.get("test_honesty")) and not _blocking(e.get("prechecks"))
            and bool(e.get("seams_unverified")))


def _iso_of(event: dict) -> str:
    """The event's own stamp, or the one its `ts` would have been written with.

    `state.append_event` always sets `created_at` beside `ts`
    (`scripts/automod/state.py:149-158`), so the derived form is only the
    fallback that keeps a copied or hand-written row from surfacing with a blank
    time.
    """
    stamp = event.get("created_at")
    if isinstance(stamp, str) and stamp:
        return stamp
    return datetime.fromtimestamp(_ts(event), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _overrides(events: list[dict]) -> dict[str, Any]:
    """Row 15: the decisions a person made that changed what the loop worked on.

    The behaviour this reports on is already correct and is not touched here. On
    2026-09-15 at 22:13:54Z Alan interrupted a running implement round to
    prioritise the backlog sweep; ten `backlog_retriage` and
    `backlog_confirm_released` events followed inside 60 s and the round went
    back to the pool. What was missing was the record. The sentence that moved
    the queue survived only as a `reason` string on line 4523 of a 5 MB
    `promotions.jsonl`: the 09-15 daily note has no line mentioning it, and
    `--since 2w --json` did not carry it either (both re-measured at triage,
    2026-09-17 04:20Z). So the machine honoured the priority while the reason
    for the change stayed invisible to every surface a human or a later run
    reads — including the run that inherits the queue and has to explain a round
    that is missing.

    One row per event, newest first, carrying the text verbatim: the quoted words
    are the artifact, and a paraphrase of them is a second claim to audit.
    """
    found = 0
    rows: list[dict[str, Any]] = []
    # `reversed` first, then a stable reverse sort on `ts`: two events sharing a
    # timestamp — routine inside one loop pass, which stamps `ts` per event — come
    # out in append order, so "newest" is the row the ledger wrote last rather
    # than whichever the decode happened to see first.
    for e in sorted(reversed(events), key=_ts, reverse=True):
        for field in OVERRIDE_FIELDS:
            person = _person_named(e.get(field))
            if person is None:
                continue
            found += 1
            if len(rows) < OVERRIDE_ROW_CAP:
                rows.append({"created_at": _iso_of(e), "event": e.get("event"),
                             "round_id": e.get("round_id"), "item_id": e.get("item_id"),
                             "person": person, "field": field, "text": e[field]})
            break  # one decision per event: two fields naming is still one act
    by_event: dict[str, int] = {}
    fields: dict[str, int] = {f: 0 for f in OVERRIDE_FIELDS}
    for r in rows:
        by_event[str(r["event"])] = by_event.get(str(r["event"]), 0) + 1
        fields[str(r["field"])] += 1
    return {"count": len(rows), "found": found, "cap": OVERRIDE_ROW_CAP,
            "by_event": dict(sorted(by_event.items())), "fields": fields, "rows": rows}


def _denial_journal_default() -> Path:
    """Where `app/harness/denial_journal.py` writes, resolved without importing
    the application: the same env override the writer honours, else the data
    root through `app.data_root`, which is the stdlib-only resolver the guardian
    uses for the same reason. A missing file reads as "not recorded", not zero."""
    import os
    override = os.environ.get("LLOYD_DENIAL_JOURNAL", "").strip()
    if override:
        return Path(override)
    try:
        from app.data_root import resolve_data_root_for_tree
        return resolve_data_root_for_tree(LIVE_ROOT) / "safety" / "denials.jsonl"
    except Exception:  # noqa: BLE001
        return Path.home() / "lloyd-data" / "safety" / "denials.jsonl"


def _denials(path: Path, since: float, now: float | None = None) -> dict[str, Any]:
    """Row 16: the refusals every guard journaled inside the window.

    One row per refusal (`app/harness/denial_journal.py`), from both the hook
    walk and the aggregator's dispatch, so this is the one place "how often does
    guard X refuse, in which session class" is answered without a log grep.
    `recorded` is False when the journal does not exist — a loop that has never
    refused anything and a loop whose journal is missing must not read alike.

    The journal is a bounded file, not an archive. The retention sweep folds it
    down to `SAFETY_DENIALS_LIVE_MAX_BYTES` (786,432) daily, and the byte arm
    drops the oldest-`at` rows to fit: on the live box the 30-day age arm has
    archived zero rows on every recorded fold (all 17 rows of
    `denials-shape.jsonl` have `moved == backstop`), so the readable span is
    whatever the byte bound left — 17.1 d measured 2026-12-06, against the
    nominal 30 d, and shrinking as the denial rate rises. A `--since 3w` ask
    then counts 711 where live plus the month gzips hold 859, and said nothing
    about it. So this reader states where the file it opened begins
    (`oldest_at`, verbatim from the row) and, when the window starts before
    that, `window_truncated` with `days_held` (oldest row to newest row, so the
    figure tracks the span rather than a hard-coded "17 d") and `days_asked`.
    `days_held` is capped at the moment of the ask so it can never exceed
    `days_asked` on a row with a future-dated `at`.

    The notice is the whole fix: opening the month `denials-archive-*.jsonl.gz`
    and raising the byte bound are both rulings on the 1,048,576-byte whole-file
    witness cap (#3789), and neither rides in with a flag.
    """
    now = time.time() if now is None else now
    out: dict[str, Any] = {"recorded": path.exists(), "count": 0, "by_guard": {},
                           "by_class": {}, "by_where": {}, "guard_by_class": {},
                           "top_labels": {}}
    if not out["recorded"]:
        return out
    labels: dict[str, int] = {}
    oldest_ts: float | None = None
    oldest_at: str | None = None
    newest_ts: float | None = None
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                    stamp = str(r.get("at"))
                    at = datetime.fromisoformat(stamp).timestamp()
                except Exception:  # noqa: BLE001
                    continue
                # Every row is read, including the ones the window drops: the
                # dropped ones are exactly what says where the file begins.
                if oldest_ts is None or at < oldest_ts:
                    oldest_ts, oldest_at = at, stamp
                if newest_ts is None or at > newest_ts:
                    newest_ts = at
                if at < since:
                    continue
                g = str(r.get("guard") or "unknown")
                c = str(r.get("session_class") or "none")
                w = str(r.get("where") or "dispatch")
                out["count"] += 1
                out["by_guard"][g] = out["by_guard"].get(g, 0) + 1
                out["by_class"][c] = out["by_class"].get(c, 0) + 1
                out["by_where"][w] = out["by_where"].get(w, 0) + 1
                out["guard_by_class"].setdefault(g, {})
                out["guard_by_class"][g][c] = out["guard_by_class"][g].get(c, 0) + 1
                if r.get("label"):
                    key = f"{g}:{r['label']}"
                    labels[key] = labels.get(key, 0) + 1
    except Exception:  # noqa: BLE001 — a half-written line is skipped, never fatal
        pass
    out["top_labels"] = dict(sorted(labels.items(), key=lambda kv: -kv[1])[:8])
    if oldest_ts is not None:
        out["oldest_at"] = oldest_at
        # Strictly before: a window that starts exactly on the oldest row is a
        # window the journal does cover, and says nothing extra.
        if since < oldest_ts:
            out["window_truncated"] = {
                "days_held": round((min(newest_ts, now) - oldest_ts) / 86400, 1),
                "days_asked": round((now - since) / 86400, 1),
            }
    return out


#: The journal's own outcome vocabulary (`supply_chain.JOURNAL_OUTCOMES`), in
#: the order worth reading: what was stopped, what needed a reason, what went
#: through unexamined, then the two that needed nothing. Restated rather than
#: imported — this module reads state without importing the application — and
#: pinned to the writer's tuple by `tests/test_automod_scorecard.py`.
PROVENANCE_OUTCOMES = ("denied", "overridden", "unvetted", "cleared", "declared")
#: The writer's latch (`supply_chain.JOURNAL_LATCH_SECONDS`): two rows for one
#: `(session, command, names)` inside it are one decision. Rows written before
#: the latch existed carry the hook/dispatch pair; this is what folds them.
PROVENANCE_LATCH_SECONDS = 60.0


def _provenance_journal_default() -> Path:
    """Where `app/harness/supply_chain.py` journals install decisions: the same
    override the writer honours, else the data root, resolved as row 16 does."""
    import os
    override = os.environ.get("LLOYD_SUPPLY_CHAIN_CACHE_DIR", "").strip()
    if override:
        return Path(override) / "provenance.jsonl"
    try:
        from app.data_root import resolve_data_root_for_tree
        return resolve_data_root_for_tree(LIVE_ROOT) / "supply-chain" / "provenance.jsonl"
    except Exception:  # noqa: BLE001
        return Path.home() / "lloyd-data" / "supply-chain" / "provenance.jsonl"


def _provenance(path: Path, since: float) -> dict[str, Any]:
    """Row 17: unattended install decisions inside the window, by outcome.

    Not a second count of row 16's denials: the denial journal says a guard
    refused; this file is the only place an *override*, an install allowed
    *unvetted*, and what was cleared or already declared are recorded at all.
    Counted in decisions — rows folded on `(session, command, names)` within
    the writer's latch — and a decision is counted once under each outcome any
    of its names carries, so the five numbers can sum past `decisions`.
    `names` is the distributions behind them, a `-r <file>` entry counting its
    `count`. `recorded` False means no journal file, which is not zero.
    """
    out: dict[str, Any] = {"recorded": path.exists(), "decisions": 0, "rows": 0,
                           "names": 0,
                           "by_outcome": {o: 0 for o in PROVENANCE_OUTCOMES}}
    if not out["recorded"]:
        return out
    last_seen: dict[tuple, float] = {}
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                    at = datetime.fromisoformat(str(r.get("at"))).timestamp()
                    entries = [e for e in (r.get("names") or []) if isinstance(e, dict)]
                except Exception:  # noqa: BLE001
                    continue
                if at < since:
                    continue
                out["rows"] += 1
                key = (r.get("session"), r.get("command"),
                       tuple(sorted(str(e.get("name")) for e in entries)))
                prior = last_seen.get(key)
                last_seen[key] = at
                if prior is not None and at - prior <= PROVENANCE_LATCH_SECONDS:
                    continue
                out["decisions"] += 1
                for outcome in {str(e.get("outcome")) for e in entries}:
                    out["by_outcome"][outcome] = out["by_outcome"].get(outcome, 0) + 1
                for e in entries:
                    try:
                        out["names"] += int(e.get("count") or 1)
                    except (TypeError, ValueError):
                        out["names"] += 1
    except Exception:  # noqa: BLE001 — a half-written line is skipped, never fatal
        pass
    return out


# ── 18-20: is the loop improving the product, or only growing the tree ──

_TEST_PATH = re.compile(r"(^|/)tests?/|(^|/)test_[^/]*\.py$|\.test\.[tj]sx?$")


#: Row 21 reads a longer window than the rest of the row: an item filed this
#: week has mostly not closed yet, and a yield over what has is a rate off the
#: fastest items only.
SY_WINDOW_DAYS = 30.0


def _tree_growth(repo: Path, since_ts: float) -> dict[str, Any]:
    """Lines added and deleted on `repo`'s history since `since_ts`, split into
    tests, prose (`*.md`) and everything else.

    The loop's other rows count landings; none of them said the tree grew by
    ~68k lines a week against ~3.6k deleted (measured 2026-11-22), 70 % of it
    tests. `measured` is False when git could not be read, which is not zero."""
    out: dict[str, Any] = {"measured": False, "commits": 0, "added": 0, "deleted": 0,
                           "added_tests": 0, "added_prose": 0, "added_other": 0, "deleted_tests": 0}
    since = datetime.fromtimestamp(since_ts, tz=timezone.utc).isoformat()
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), "log", f"--since={since}", "--no-merges",
             "--format=%x1e", "--numstat"],
            capture_output=True, text=True, timeout=120, check=False)
    except Exception:
        return out
    if r.returncode != 0:
        return out
    out["measured"] = True
    out["commits"] = r.stdout.count("\x1e")
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or not parts[0].isdigit():
            continue                      # a binary file prints `-\t-\tpath`
        added, path = int(parts[0]), parts[2]
        deleted = int(parts[1]) if parts[1].isdigit() else 0
        out["added"] += added
        out["deleted"] += deleted
        key = ("added_tests" if _TEST_PATH.search(path)
               else "added_prose" if path.endswith(".md") else "added_other")
        out.update({key: out[key] + added, "deleted_tests": out["deleted_tests"] + (deleted if key == "added_tests" else 0)})
    out.update(net=out["added"] - out["deleted"], net_non_test=(out["added"] - out["added_tests"]) - (out["deleted"] - out["deleted_tests"]))
    out["test_share"] = _rate(out["added_tests"], out["added"])
    return out


def _derived_share(backlog_dir: Path, since_ts: float) -> dict[str, Any]:
    """Of the items created since `since_ts`: how many owed-check filed, and how
    many only witness, record or pin an earlier item's claim
    (`backlog.is_derived_name`). Read off the board files, like `board_flow`."""
    from scripts.automod.backlog import (OWED_SPAWN_TAG, _iso_ts, all_items,
                                         is_derived_name)
    out: dict[str, Any] = {"created": 0, "derived": 0, "owed_filed": 0}
    for item in all_items(None, backlog_dir=backlog_dir):
        ts = _iso_ts(item.created, legacy_local=True)
        if ts is None or ts < since_ts:
            continue
        out["created"] += 1
        if is_derived_name(item.name):
            out["derived"] += 1
        if OWED_SPAWN_TAG in (item.tags or []):
            out["owed_filed"] += 1
    out["derived_share"] = _rate(out["derived"], out["created"])
    return out


def _tests_rung(gate_rows: list[dict]) -> dict[str, Any]:
    """Wall seconds of the `tests` rung over the window. The ledger's `seconds`
    includes the wait on the suite lock, which is the number a round pays."""
    secs = [float(e.get("seconds") or 0) for e in gate_rows
            if e.get("rung") == "tests" and isinstance(e.get("seconds"), (int, float))]
    return {"runs": len(secs), "median_s": _median(secs),
            "over_1800": sum(1 for x in secs if x > 1800)}



def compute(*, since_days: float = 7.0, ledger: Path | None = None,
            backlog_dir: Path | None = None, repo: Path | None = None,
            now: float | None = None, denials: Path | None = None,
            provenance: Path | None = None) -> dict[str, Any]:
    from scripts.automod import state as S
    ledger = ledger or S.LEDGER_PATH
    backlog_dir = backlog_dir or (vault_root() / "backlog")
    repo = repo or LIVE_ROOT
    now = now or time.time()
    since = now - since_days * 86400
    ev = [e for e in _events(ledger) if _ts(e) >= since]
    by = lambda kind: [e for e in ev if e.get("event") == kind]  # noqa: E731

    # ── 1 acceptance hit rate ───────────────────────────────────────────
    promoted = {str(e.get("round_id") or ""): e for e in by("promoted") if e.get("round_id")}
    reverted = S.reverted_commits(ev)
    finished = [e for e in by("backlog_implement") if e.get("phase") == "finished"]
    landed = [e for e in finished
              if str(e.get("round_id") or "") in promoted
              and str(promoted[str(e["round_id"])].get("commit") or "") not in reverted]
    with_outcome = [e for e in landed if isinstance(e.get("outcome"), dict)]
    met = [e for e in with_outcome if e["outcome"].get("acceptance") == "met"]
    acceptance = {"landed": len(landed), "with_outcome": len(with_outcome), "met": len(met),
                  "hit_rate": _rate(len(met), len(with_outcome))}

    # ── 2 audit delta (needs the review rung) ───────────────────────────
    reviews = [e for e in by("review") if e.get("ok")]
    author_met = grader_met = 0
    compared = 0
    outcome_by_round = {str(e.get("round_id") or ""): e.get("outcome") for e in finished}
    for r in reviews:
        rid = str(r.get("round_id") or "")
        oc = outcome_by_round.get(rid)
        if not isinstance(oc, dict) or not oc.get("clause_outcomes"):
            continue
        compared += 1
        author_met += sum(1 for c in oc["clause_outcomes"] if c.get("outcome") == "met")
        grader_met += sum(1 for c in (r.get("clauses") or []) if c.get("verdict") == "met")
    audit = {"rounds_compared": compared, "author_met": author_met, "grader_met": grader_met,
             "delta": _rate(grader_met, author_met)}

    # ── 3 review ────────────────────────────────────────────────────────
    review_gates = [e for e in by("gate") if e.get("rung") == "review"]
    refused = [e for e in review_gates if not e.get("ok") and e.get("review_retry")]
    unsound = [e for e in review_gates if not e.get("ok") and e.get("review_premise_unsound")]
    graded_rounds = {str(e.get("round_id") or "") for e in review_gates if not e.get("skipped")}
    refused_rounds = {str(e.get("round_id") or "") for e in refused}
    # In-turn fix: a refusal followed by a passing review in the same round.
    fixed_in_turn = 0
    for rid in refused_rounds:
        rows = sorted((e for e in review_gates if e.get("round_id") == rid), key=_ts)
        seen_refusal = False
        for e in rows:
            if not e.get("ok") and e.get("review_retry"):
                seen_refusal = True
            elif e.get("ok") and seen_refusal:
                fixed_in_turn += 1
                break
    review = {"rounds_graded": len(graded_rounds), "refusals": len(refused),
              "rounds_refused": len(refused_rounds), "fixed_in_turn": fixed_in_turn,
              "premise_unsound": len(unsound), "escalated": len(by("review_escalated")),
              "refusal_rate": _rate(len(refused_rounds), len(graded_rounds)),
              "grader_unavailable": sum(1 for e in review_gates
                                        if not e.get("ok") and e.get("external_blocker")),
              # How often a grading turn was NOT spent: an identical diff
              # after a rebase, answered from the ledger.
              "review_reused": sum(1 for e in review_gates if e.get("review_reused")),
              # Clauses the grader said can only be observed live. These land
              # and leave the item open for a person, so a rising number is
              # not a failure — it is the rung declining to refuse work it
              # cannot judge yet.
              "post_landing_clauses": sum(
                  len(e.get("post_landing_clauses") or []) for e in review_gates),
              # Waits the grader sat out because another round was landing.
              "grader_retries": sum(int(e.get("retries") or 0) for e in review_gates),
              # Rungs answered from the round's own cache rather than re-run.
              "reused_rungs": sum(1 for e in by("gate") if e.get("reused")),
              # Send-backs that refused a change the grader called fully met:
              # the only reason left is an unverified seam. 55 of 130 in the
              # week to 2026-09-24; with `seams_block: never` it should be 0.
              "seam_only_refusals": sum(1 for e in by("review") if _seam_only_refusal(e))}

    # ── 4 spawn ratio ───────────────────────────────────────────────────
    triage = [e for e in by("backlog_triage") if e.get("verdict") in
              ("confirmed", "already_done", "stale", "unverifiable", "not_code", "folded")]
    t_filed = sum(len(e.get("spawned") or []) for e in triage)
    # A fold is a consolidation: the item leaves the pool. Duplicates are
    # already `stale` + closed.
    t_closed = sum(1 for e in triage if e.get("closed")
                   or e.get("verdict") in ("already_done", "stale", "folded"))
    i_filed = sum(len(e.get("spawned") or []) for e in finished)
    i_closed = (sum(1 for e in by("item_landed") if e.get("closed"))
                + sum(1 for e in by("item_closed")))
    # Merges and appends are findings that did NOT become items — the two
    # exits the write-time dedupe and the findings-to-parent rule opened.
    t_merged = sum(len(e.get("merged") or []) for e in triage)
    i_merged = sum(len(e.get("merged") or []) for e in finished)
    appended = sum(int(e.get("findings_appended") or 0) for e in finished)
    # Triage's own appends, apart: `findings_appended` above is implement's
    # and a test pins it that way. Since 2026-09-13 a triage that keeps its
    # item appends its findings to it instead of filing them.
    t_appended = sum(int(e.get("findings_appended") or 0) for e in triage)
    expired = len(by("backlog_expired"))
    spawn = {"triage_filed": t_filed, "triage_closed": t_closed,
             "triage_ratio": _rate(t_filed, t_closed),
             "implement_filed": i_filed, "implement_closed": i_closed,
             "implement_ratio": _rate(i_filed, i_closed),
             "triage_merged": t_merged, "implement_merged": i_merged,
             "findings_appended": appended, "triage_findings_appended": t_appended,
             "expired": expired,
             "self_spawned_open": _self_spawned_gauge(_gauge_events(ledger), backlog_dir, now),
             **_owed_inflow(by("owed_check"))}

    # ── 4b grouping ─────────────────────────────────────────────────────
    group_runs = [e for e in by("backlog_group_triage") if isinstance(e.get("judged"), dict) and e.get("judged")]
    umbrella_confirmed = {int(e["item_id"]) for e in by("backlog_triage")
                          if e.get("umbrella") and e.get("item_id") is not None}
    members_closed = [e for e in by("item_closed") if e.get("by") == "umbrella"]
    umbrellas_landed = {int(e["item_id"]) for e in by("item_landed")
                        if e.get("closed") and int(e.get("item_id") or 0) in umbrella_confirmed}
    last_cluster = (by("backlog_cluster") or [{}])[-1]
    grouping = {"cluster_runs": len(by("backlog_cluster")),
                "clusters_formed": int(last_cluster.get("clusters") or 0),
                "items_clustered": int(last_cluster.get("items") or 0),
                "group_triages": len(group_runs),
                "duplicates_closed": sum(int(e.get("duplicates") or 0) for e in group_runs),
                "retired_in_group": sum(int(e.get("retired") or 0) for e in group_runs),
                "folded": sum(int(e.get("folded") or 0) for e in group_runs),
                "kept": sum(int(e.get("kept") or 0) for e in group_runs),
                "umbrellas_formed": sum(1 for e in group_runs if e.get("umbrella_id")),
                "umbrellas_landed": len(umbrellas_landed),
                "members_closed": len(members_closed),
                "members_per_landing": _rate(len(members_closed), len(umbrellas_landed))}

    # ── 5 human touch ───────────────────────────────────────────────────
    commits = _git_log(repo, since - HUMAN_TOUCH_DAYS * 86400)
    loop_shas = [str(e.get("commit") or "") for e in by("promoted") + by("arch_review")]
    loop_shas = [sha for sha in loop_shas if sha]

    def _is_loop(c: dict) -> bool:
        return (c["author"].lower() in LOOP_AUTHORS
                or any(c["sha"].startswith(sha) or sha.startswith(c["sha"]) for sha in loop_shas))

    human_commits = [c for c in commits if not _is_loop(c)]
    touched = 0
    touched_rounds: list[str] = []
    for rid, p in promoted.items():
        pts = _ts(p)
        later = [c for c in human_commits
                 if c["ct"] > pts and c["ct"] - pts <= HUMAN_TOUCH_DAYS * 86400]
        if later and _undone_by_hand(repo, p, later):
            touched += 1
            touched_rounds.append(rid)
    human = {"landed": len(promoted), "touched_within_7d": touched,
             "rate": _rate(touched, len(promoted)), "rounds": touched_rounds[:10]}
    human.update(_exposed_touch(_events(ledger), human_commits, repo, since=since, now=now))

    # ── 6 test honesty ──────────────────────────────────────────────────
    grader_findings = sum(len(e.get("test_honesty") or []) + len(e.get("prechecks") or [])
                          for e in by("review"))
    static_hits = 0
    for rid, p in promoted.items():
        sha = str(p.get("commit") or "")
        if sha and _HONESTY_RE.search(_tests_diff(_commit_diff(repo, sha))):
            static_hits += 1
    honesty = {"grader_findings": grader_findings, "landed_with_or_true": static_hits,
               "per_gated_round": _rate(grader_findings, len(graded_rounds))}

    # ── 7 bookkeeping ───────────────────────────────────────────────────
    nameless = sum(1 for e in finished if isinstance(e.get("outcome"), dict)
                   and e["outcome"].get("acceptance") == "deferred"
                   and not e["outcome"].get("deferred_to"))
    bare_aborts = sum(1 for e in by("round_aborted") if not str(e.get("reason") or "").strip())
    stranded = 0
    if backlog_dir.exists():
        day_ago = now - 86400
        settled_at = {str(e.get("commit") or ""): _ts(e) for e in by("settled")}
        for path in backlog_dir.glob("*.md"):
            fm = _frontmatter(path)
            marker = fm.get("automod_landed")
            if fm.get("status") == "in_progress" and marker:
                when = settled_at.get(str(marker), 0.0)
                if when and when < day_ago:
                    stranded += 1
    bookkeeping = {"nameless_deferrals": nameless, "stranded_landings": stranded,
                   "bare_aborts": bare_aborts}

    # ── 8 verdict plumbing ──────────────────────────────────────────────
    sourced = [e for e in by("backlog_triage") if e.get("verdict_source") in ("regex", "structured")]
    regex = sum(1 for e in sourced if e.get("verdict_source") == "regex")
    truncated = sum(1 for e in by("backlog_triage") + finished
                    if "truncated" in str(e.get("structured_error") or e.get("outcome_error") or ""))
    fin_tokens = [e.get("finalizer_tokens") for e in by("backlog_triage") + finished
                  if isinstance(e.get("finalizer_tokens"), (int, float))]
    plumbing = {"verdicts_with_source": len(sourced), "regex": regex,
                "regex_rate": _rate(regex, len(sourced)), "truncated": truncated,
                "finalizer_tokens_median": _median(fin_tokens)}

    # ── 9 throughput ────────────────────────────────────────────────────
    closed_items = i_closed + t_closed
    gate_seconds: dict[str, float] = {}
    for e in by("gate"):
        rid = str(e.get("round_id") or "")
        gate_seconds[rid] = gate_seconds.get(rid, 0.0) + float(e.get("seconds") or 0)
    # A round that tried the idea and rejected it on the evidence resolved
    # its item as surely as a landing did (Alan's rule, 2026-09-16); counted
    # beside the landings so the row reads "resolved", not "shipped".
    # ...unless the item's change then LANDED. Both `rejected` closes the
    # loop had recorded by 2026-09-18 (#1242, #1053) were the finalizer
    # misreporting a round that was landing; `settle_item_verdict` refuses that
    # now, and the two rows stay on the append-only ledger. An `item_landed`
    # row for the same item, at or after the close, is what says so.
    landed_at = {}
    for e in by("item_landed"):
        if e.get("item_id") is not None:
            landed_at[int(e["item_id"])] = max(landed_at.get(int(e["item_id"]), 0.0),
                                               float(e.get("ts") or 0))
    rejected_rows = [e for e in by("item_closed")
                     if e.get("acceptance") == "rejected"
                     and landed_at.get(int(e.get("item_id") or -1), -1.0) < float(e.get("ts") or 0)]
    # 2026-12-24: a `rejected` close whose turn reported every clause met with
    # nothing landed was finished work left unlanded, not a measured negative
    # (13 of 25 all-time); `settle_item_verdict` refuses it now, and the rows
    # already on the ledger are counted apart rather than as evidence.
    unlanded_met = [e for e in rejected_rows if _all_met_unlanded(finished, e)]
    rejected = len(rejected_rows) - len(unlanded_met)
    # Two ways a finished change used to be lost between its gate and `main`,
    # counted so their cost is a number rather than a reading of transcripts
    # (2026-09-18): a gate that passed after its turn ended, which the reaper
    # now lands (`land_rescued`), and an `unnecessary`/`rejected` from a turn
    # that was landing, which is no longer taken (`outcome_refused`). A rise in
    # the first says turns are reaching their gate late; any of the second says
    # the finalizer is still misreporting landings.
    rescued = len(by("land_rescued"))
    verdicts_refused = sum(1 for e in finished if e.get("outcome_refused"))
    # 2026-09-19. `gates_rescued`: rounds the reaper gated again because the
    # grader had been unreachable — before, each was a whole new round.
    # `reviews_unavailable`: how often that still happens; after the drain
    # began admitting graders it should be near zero, and a rise says landings
    # are colliding with reviews again. `landed_without_restart`: promotions
    # whose files neither service had loaded, landed by the merge alone.
    throughput = {"items_closed": closed_items,
                  "landings_rescued": rescued, "item_verdicts_refused": verdicts_refused,
                  "gates_rescued": len(by("gate_rescued")),
                  "reviews_unavailable": sum(1 for e in by("review")
                                             if e.get("ok") is False and e.get("error")),
                  "landed_without_restart": sum(1 for e in by("promoted")
                                                if e.get("restarted") is False),
                  "items_closed_per_day": round(closed_items / max(since_days, 0.01), 2),
                  "rounds_finished": len(finished), "rounds_landed": len(landed),
                  "rounds_rejected": rejected,
                  "rejected_unlanded_all_met": len(unlanded_met),
                  "owed_closed": _owed_closes(by("owed_check")),
                  "median_turns_landed": _median([float(e.get("num_turns") or 0) for e in landed
                                                  if e.get("num_turns")]),
                  # Every rung of every gate run a round made, summed per round:
                  # "gate time per round", not the length of one gate.
                  "median_gate_seconds": _median(list(gate_seconds.values())),
                  # One full ladder run (whole suite, reached review), the newest
                  # 20 — the number a round's pacing is told.
                  "median_full_gate_s": _full_gate_median(ledger),
                  # The tests rung passing over failures that also fail at the
                  # round's base, and the red-tree items that tracks them.
                  "tests_pre_existing_passes": sum(
                      1 for e in by("gate") if e.get("rung") == "tests" and e.get("ok")
                      and e.get("pre_existing_failures")),
                  "red_tree_filed": len(by("red_tree_filed")),
                  "red_tree_closed": len(by("red_tree_closed"))}

    # ── 10 rollbacks ────────────────────────────────────────────────────
    # ...and how much of what landed the regression detector actually looked
    # at. A detector that is not running reads exactly like one that finds
    # nothing: on 2026-09-18 it had measured 8 of 17 promotions, the last five
    # of those comparing zero with zero, and the row said "6 rollbacks".
    promoted_commits = {str(e.get("commit") or "") for e in by("promoted")} - {""}
    measured = {str(e.get("commit") or "") for e in by("regression_check")
                if S.regression_measured(e)} & promoted_commits
    coverage = {"promotions": len(promoted_commits), "measured": len(measured),
                "could_not_evaluate": len(by("regression_skipped")),
                # A check that ran and compared nothing with nothing: it is on
                # the ledger as "no regression", and it is not a measurement.
                "compared_nothing": sum(1 for e in by("regression_check")
                                        if not S.regression_measured(e))}
    rollbacks = {"regression_coverage": coverage,
                 "count": len(by("rollback_succeeded")),
                 "triggers": sorted({str(e.get("trigger") or "?") for e in by("rollback_succeeded")}),
                 # Whether a rollback was a true positive is a human judgment;
                 # every one so far has been a false positive. Recorded as
                 # unknown rather than as 0/N, which would be a claim.
                 "true_positives": None}

    # ── 12 architecture review ──────────────────────────────────────────
    # The doc-maintenance pass. `rejected` is the number that matters: it
    # counts turns whose doc edit was thrown away for breaking a bound, which
    # is the only way this job can waste a whole session, and a rate that
    # stops being near zero means a bound is wrong or a prompt is unclear.
    arch = by("arch_review")
    arch_review = {
        "reviewed": len(arch),
        "by_kind": {k: sum(1 for e in arch if e.get("kind") == k) for k in ("doc", "group")},
        "updated": sum(1 for e in arch if e.get("doc_updated")),
        "committed": sum(1 for e in arch if e.get("commit")),
        "rejected": sum(1 for e in arch if e.get("doc_update_rejected")),
        "filed": sum(len(e.get("filed") or []) for e in arch),
        "merged": sum(len(e.get("merged") or []) for e in arch),
        "appended_to": sum(len(e.get("appended_to") or []) for e in arch),
        "stray_writes": sum(len(e.get("stray_writes") or []) for e in arch),
        "by_status": {v: sum(1 for e in arch if e.get("verdict") == v)
                      for v in sorted({str(e.get("verdict")) for e in arch if e.get("verdict")})},
    }

    # ── 13 board net flow ───────────────────────────────────────────────
    # Items created minus items closed, off the board files. The ratio in
    # row 4 is per run; this is whether the board is actually shrinking.
    try:
        from scripts.automod.backlog import board_flow
        flow = board_flow(backlog_dir=backlog_dir, now=now) if backlog_dir.exists() else {}
    except Exception:
        flow = {}

    # ── 14 autocode duty cycle ──────────────────────────────────────────
    duty = _duty_cycle(ev, since, now)
    duty.update(_idle_causes(ev, since, now, duty, holds=_operator_holds(since, now)))

    # ── 15 human overrides ──────────────────────────────────────────────
    overrides = _overrides(ev)

    # ── 16 guard denials ────────────────────────────────────────────────
    guard_denials = _denials(denials or _denial_journal_default(), since, now)

    # ── 17 install provenance ───────────────────────────────────────────
    install_provenance = _provenance(provenance or _provenance_journal_default(), since)

    # ── 18 tree growth · 19 derived work · 20 tests rung ────────────────
    growth = _tree_growth(repo, since)
    try:
        derived = _derived_share(backlog_dir, since) if backlog_dir.exists() else {}
    except Exception:
        derived = {}
    tests_rung = _tests_rung(by("gate"))

    # ── 21 inflow yield ─────────────────────────────────────────────────
    try:
        from scripts.automod import source_yield as SY
        inflow = (SY.compute(days=SY_WINDOW_DAYS, backlog_dir=backlog_dir, now=now)
                  if backlog_dir.exists() else {})
    except Exception:
        inflow = {}

    if isinstance(derived, dict) and derived:
        derived.update(_derived_refused(by("owed_check")))
    return {"acceptance_landed": _acceptance_landed(by("item_landed"), reverted),
            "tree_growth": growth, "derived_work": derived, "tests_rung": tests_rung,
            "inflow_yield": inflow, "verdict_outcomes": _verdict_outcomes(ledger, backlog_dir, now), "fitness": _fitness(now), "grader_error": _grader_error(now), "measured_closes": _measured_closes(ledger, since),
            "computed_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(timespec="seconds"),
            "since_days": since_days, "events": len(ev), "grouping": grouping,
            "acceptance": acceptance, "audit": audit, "review": review, "spawn": spawn,
            "human_touch": human, "test_honesty": honesty, "bookkeeping": bookkeeping,
            "verdict_plumbing": plumbing, "throughput": throughput, "rollbacks": rollbacks,
            "arch_review": arch_review, "flow": flow, "duty_cycle": duty,
            "overrides": overrides, "guard_denials": guard_denials,
            "install_provenance": install_provenance}


# ── output ───────────────────────────────────────────────────────────────

def _pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


def render(row: dict) -> str:
    a, au, r, s = row["acceptance"], row["audit"], row["review"], row["spawn"]
    h, t, b, p, th, rb = (row["human_touch"], row["test_honesty"], row["bookkeeping"],
                          row["verdict_plumbing"], row["throughput"], row["rollbacks"])
    lines = [
        f"# Automod scorecard — last {row['since_days']:g} d ({row['events']} ledger events), "
        f"{row['computed_at']}", "",
        "| # | metric | value | detail |", "|---|---|---|---|",
        _render_acceptance(row),
        f"| 2 | audit delta | {_pct(au['delta'])} | grader {au['grader_met']} / author {au['author_met']} met clauses over {au['rounds_compared']} rounds |",
        f"| 3 | review refusal rate | {_pct(r['refusal_rate'])} | {r['rounds_refused']} of {r['rounds_graded']} graded rounds; {r['fixed_in_turn']} fixed in turn, {r['premise_unsound']} unsound, {r['escalated']} escalated, {r['grader_unavailable']} grader-unavailable, {r.get('seam_only_refusals', '—')} refused on a seam alone |",
        f"| 4 | spawn ratio | triage {s['triage_ratio'] if s['triage_ratio'] is not None else '—'} · implement {s['implement_ratio'] if s['implement_ratio'] is not None else '—'} | filed/closed: triage {s['triage_filed']}/{s['triage_closed']}, implement {s['implement_filed']}/{s['implement_closed']}; merged {s.get('triage_merged', 0)}+{s.get('implement_merged', 0)}, appended {s.get('findings_appended', 0)}, expired {s.get('expired', 0)}; open self-spawned {s.get('self_spawned_open', {}).get('count', 0)} (oldest {s.get('self_spawned_open', {}).get('oldest_days', 0)} d, bound {s.get('self_spawned_open', {}).get('bound_days', 0)}, over bound {s.get('self_spawned_open', {}).get('over_bound', 0)}); owed-check filed {s.get('owed_filed', '—')}, carried {s.get('owed_appended', '—')} on existing items, withheld {s.get('owed_withheld', '—')} |",
        _render_human_touch(h),
        f"| 6 | test honesty | {t['grader_findings']} findings | {t['per_gated_round'] if t['per_gated_round'] is not None else '—'} per graded round; {t['landed_with_or_true']} landed commits add `or True`/`assert True` |",
        f"| 7 | bookkeeping defects | {b['nameless_deferrals'] + b['stranded_landings'] + b['bare_aborts']} | {b['nameless_deferrals']} nameless deferrals, {b['stranded_landings']} stranded landings, {b['bare_aborts']} bare aborts |",
        f"| 8 | verdict plumbing | {_pct(p['regex_rate'])} regex | {p['regex']} of {p['verdicts_with_source']} verdicts fell back; {p['truncated']} truncated; median finalizer tokens {p['finalizer_tokens_median'] if p['finalizer_tokens_median'] is not None else '—'} |",
        f"| 9 | throughput | {th['items_closed_per_day']}/day | {th['items_closed']} closed; {th['rounds_landed']} of {th['rounds_finished']} rounds landed, {th.get('rounds_rejected', 0)} rejected on evidence ({th.get('rejected_unlanded_all_met', '—')} more closed `rejected` with every clause met and nothing landed, not counted), {th.get('owed_closed', '—')} closed by owed-check as not worth another attempt, {th.get('landings_rescued', 0)} landed by the reaper after their turn ended, {th.get('gates_rescued', 0)} gated again after an unreachable grader ({th.get('reviews_unavailable', 0)} review(s) could not run), {th.get('landed_without_restart', 0)} landed without a restart, {th.get('item_verdicts_refused', 0)} item verdict(s) not taken from a landing round; median turns {th['median_turns_landed'] if th['median_turns_landed'] is not None else '—'}; gate time per round {th['median_gate_seconds'] if th['median_gate_seconds'] is not None else '—'} s (median full gate {th.get('median_full_gate_s') if th.get('median_full_gate_s') is not None else '—'} s); tests rung passed over pre-existing failures {th.get('tests_pre_existing_passes', '—')}×, red-tree items filed {th.get('red_tree_filed', '—')}, closed {th.get('red_tree_closed', '—')} |",
        f"| 10 | rollbacks | {rb['count']} | triggers {', '.join(rb['triggers']) or '—'}; true positives: human judgment, not computed; regression check measured {(rb.get('regression_coverage') or {}).get('measured', '—')} of {(rb.get('regression_coverage') or {}).get('promotions', '—')} promotions ({(rb.get('regression_coverage') or {}).get('could_not_evaluate', '—')} could not be evaluated, {(rb.get('regression_coverage') or {}).get('compared_nothing', 0)} compared nothing with nothing) |",
        f"| 11 | grouping | {row.get('grouping', {}).get('group_triages', 0)} group triages | {row.get('grouping', {}).get('clusters_formed', 0)} clusters over {row.get('grouping', {}).get('items_clustered', 0)} items last night; {row.get('grouping', {}).get('duplicates_closed', 0)} duplicates closed, {row.get('grouping', {}).get('retired_in_group', 0)} retired, {row.get('grouping', {}).get('folded', 0)} folded, {row.get('grouping', {}).get('kept', 0)} kept; {row.get('grouping', {}).get('umbrellas_formed', 0)} umbrellas formed, {row.get('grouping', {}).get('umbrellas_landed', 0)} landed closing {row.get('grouping', {}).get('members_closed', 0)} members |",
    ]
    ar = row.get("arch_review") or {}
    kinds = ar.get("by_kind") or {}
    statuses = ar.get("by_status") or {}
    lines.append(
        f"| 12 | arch review | {ar.get('reviewed', 0)} units | "
        f"{kinds.get('doc', 0)} docs, {kinds.get('group', 0)} groups; "
        f"{ar.get('committed', 0)} doc edits committed, {ar.get('rejected', 0)} rejected; "
        f"filed {ar.get('filed', 0)}, merged {ar.get('merged', 0)}, "
        f"appended {ar.get('appended_to', 0)}; "
        f"{ar.get('stray_writes', 0)} stray writes reverted; "
        f"{', '.join(f'{k} {v}' for k, v in statuses.items()) or 'no verdicts'} |")
    flow = row.get("flow") or {}
    day, week = flow.get("24h") or {}, flow.get("7d") or {}
    headline = f"{int(day.get('net', 0)):+d} / 24 h" if day else "—"
    lines.append(
        f"| 13 | board net flow | {headline} | "
        f"24 h: {day.get('created', 0)} created, {day.get('closed', 0)} closed; "
        f"7 d: {week.get('created', 0)} created, {week.get('closed', 0)} closed, "
        f"net {week.get('net', 0):+d}; triage appended {s.get('triage_findings_appended', 0)} findings |")
    d = row.get("duty_cycle") or {}
    idle = d.get("idle_minutes") or {}
    counts = d.get("gap_counts") or {}
    by_class = ", ".join(f"{k} {idle[k]:g} min ({counts.get(k, 0)})" for k in idle) or "none"
    waits = d.get("waits") or {}
    by_wait = ", ".join(
        f"{k} {w.get('minutes', 0):g} min ({w.get('waited', 0)}/{w.get('n', 0)})"
        for k, w in waits.items()) or "unrecorded"
    lines.append(
        f"| 14 | autocode duty cycle | {_pct(d.get('rate'))} | "
        f"{d.get('busy_hours', 0)} h of {d.get('window_hours', 0)} h with an implement turn in flight, "
        f"{d.get('turns', 0)} turns; landings waited: {by_wait} (minutes are totals); "
        f"restart: not measured; "
        f"{d.get('gaps', 0)} gaps: {by_class}; "
        f"largest {d.get('largest_gap_minutes', 0):g} min{_render_idle_causes(d)} |")
    lines.append(_render_overrides(row))
    lines.append(_render_denials(row))
    lines.append(_render_provenance(row))
    lines.extend(_render_growth_rows(row) + _render_fitness_row(row))
    return "\n".join(lines + [_render_verdict_outcomes(row), _render_grader_error(row), _render_measured_closes(row)])


def _render_growth_rows(row: dict) -> list[str]:
    """Rows 18-20. A row recorded before they existed renders as not recorded."""
    out: list[str] = []
    g = row.get("tree_growth")
    if not isinstance(g, dict) or not g.get("measured"):
        out.append("| 18 | tree growth | — | not measured for this row |")
    else:
        out.append(f"| 18 | tree growth | {g.get('net', 0):+d} lines | {g['added']} added, "
                   f"{g['deleted']} deleted over {g['commits']} commits; added: tests "
                   f"{g['added_tests']} ({_pct(g.get('test_share'))}), prose {g['added_prose']}, "
                   f"other {g['added_other']} |")
    d = row.get("derived_work")
    if not isinstance(d, dict) or "created" not in d:
        out.append("| 19 | derived work | — | not measured for this row |")
    else:
        out.append(f"| 19 | derived work | {_pct(d.get('derived_share'))} | {d['derived']} of "
                   f"{d['created']} items created only witness, record or pin an earlier "
                   f"item's claim; {d['owed_filed']} filed by owed-check; "
                   + ("refused at write: unmeasured (no owed-check row carries the count)"
                      if d.get("derived_refused", None) is None
                      else f"{d['derived_refused']} more refused at write by the same rule")
                   + " |")
    t = row.get("tests_rung")
    if not isinstance(t, dict) or not t.get("runs"):
        out.append("| 20 | tests rung | — | no tests rung in the window |")
    else:
        out.append(f"| 20 | tests rung | {t['median_s']} s | median over {t['runs']} runs, "
                   f"lock wait included; {t['over_1800']} over 1800 s |")
    y = row.get("inflow_yield")
    if not isinstance(y, dict) or not y.get("sources"):
        out.append("| 21 | inflow yield | — | not measured for this row |")
    else:
        def cell(name: str, r: dict) -> str:
            rate = "—" if r.get("yield") is None else _pct(r["yield"])
            return f"{name} {r['created']} filed, {r['landed']} landed ({rate}), {r['open']} open"
        top = list(y["sources"].items())[:6]
        total = y["total"]
        out.append(f"| 21 | inflow yield | {total['created']} filed / {y['days']:g} d | "
                   + "; ".join(cell(n, r) for n, r in top)
                   + f"; {total['derived']} of all filed only witness an earlier item |")
    return out


def _fitness(now: float) -> dict[str, Any]:
    """Row 22's block: per behaviour bench, the latest value and its 7-day delta,
    from the fitness series (`scripts/automod/fitness.py`). The only row here that
    is about what Lloyd DOES rather than how the loop ran. Never raises, and an
    unreadable or empty series is `measured: False` — which renders `unmeasured`,
    never a zero."""
    try:
        from scripts.automod import fitness as F
        return F.scorecard_block(now)
    except Exception:
        return {}


def _render_fitness_row(row: dict) -> list[str]:
    """Row 22. A row recorded before it existed, or a series with no measured
    bench, renders `unmeasured`."""
    f = row.get("fitness")
    if not isinstance(f, dict) or not f.get("measured"):
        return ["| 22 | fitness | unmeasured | no behaviour bench has a recorded value |"]

    def cell(b: dict) -> str:
        if b.get("value") is None:
            return f"{b['bench']} unmeasured"
        delta = b.get("delta_7d")
        if delta is None:
            move = "no 7 d delta yet"
        elif b.get("outside_noise") is True:
            move = f"{delta:+.3f} over 7 d, OUTSIDE noise ({b.get('direction')})"
        elif b.get("outside_noise") is False:
            move = f"{delta:+.3f} over 7 d, inside noise"
        else:
            move = f"{delta:+.3f} over 7 d, noise floor {b.get('noise_status')}"
        age = b.get("age_days")
        # 2026-12-24: the value's age, once it is older than a nightly: "any bench
        # with a value ever" read as measured although most engine benches had
        # been skipped for weeks.
        stale_value = (f" [{age:g} d old]" if isinstance(age, (int, float))
                       and age > FITNESS_FRESH_DAYS else "")
        return f"{b['bench']} {b['value']:.3f} (n {b.get('n')}; {move}){stale_value}"

    benches = f.get("benches") or []
    measured = sum(1 for b in benches if b.get("value") is not None)
    moved = f.get("moved") or []
    head = f"{len(moved)} moved" if moved else "none moved"
    return [f"| 22 | fitness | {measured} of {len(benches)} benches, {head} | "
            + "; ".join(cell(b) for b in benches) + _fitness_floor_note(benches) + " |"]


def _override_ref(event_row: dict) -> str:
    """How one override names itself: its round id, else `#<item id>`.

    An item id carries the `#` the board writes it with, so `#1199` on a report
    line is never mistakable for a round id — which matters because most
    overrides are board decisions with no round at all.
    """
    rid = event_row.get("round_id")
    if rid:
        return str(rid)
    iid = event_row.get("item_id")
    return f"#{iid}" if iid is not None else "no round or item"


def _render_provenance(row: dict) -> str:
    """Table row 17. Every outcome is printed, zeros included: `overridden 0`
    is the reading the row exists for, and an omitted zero reads as unmeasured."""
    d = row.get("install_provenance")
    if d is None:
        return "| 17 | install provenance | — | section not recorded for this row |"
    if not d.get("recorded"):
        return "| 17 | install provenance | — | no journal yet (app/harness/supply_chain.py) |"
    if not d.get("decisions"):
        return "| 17 | install provenance | 0 | no install decision journaled in the window |"
    by = d.get("by_outcome") or {}
    parts = ", ".join(f"{o} {by.get(o, 0)}" for o in PROVENANCE_OUTCOMES)
    extra = sorted(set(by) - set(PROVENANCE_OUTCOMES))
    if extra:
        parts += ", " + ", ".join(f"{o} {by[o]}" for o in extra)
    return (f"| 17 | install provenance | {d['decisions']} | decisions carrying each "
            f"outcome: {parts}; {d.get('names', 0)} names, {d.get('rows', 0)} rows |")


def _render_denials(row: dict) -> str:
    """Table row 16. Per-guard counts with the session-class split in brackets,
    so "safety 40 (background 38, chat 2)" reads at a glance whether a guard is
    refusing unattended work or a person.

    When the payload carries `window_truncated` the row ends with the notice —
    the count beside it is a floor, not the number of refusals in the window, and
    a reader who does not see that reads a low number as a quiet period. A row
    without the marker renders exactly as it did before the key existed, so the
    common case is unchanged text.
    """
    d = row.get("guard_denials")
    if d is None:
        return "| 16 | guard denials | — | section not recorded for this row |"
    if not d.get("recorded"):
        return "| 16 | guard denials | — | no journal yet (app/harness/denial_journal.py) |"
    if not d.get("count"):
        return "| 16 | guard denials | 0 | no refusal journaled in the window |"
    parts = []
    for g, n in sorted((d.get("by_guard") or {}).items(), key=lambda kv: -kv[1]):
        split = ", ".join(f"{c} {k}" for c, k in sorted(
            (d.get("guard_by_class") or {}).get(g, {}).items(), key=lambda kv: -kv[1]))
        parts.append(f"{g} {n} ({split})" if split else f"{g} {n}")
    where = ", ".join(f"{k} {v}" for k, v in sorted((d.get("by_where") or {}).items()))
    labels = ", ".join(f"{k} {v}" for k, v in (d.get("top_labels") or {}).items())
    t = d.get("window_truncated") or {}
    notice = ""
    if t:
        notice = (f"; window truncated: journal holds {t['days_held']:.1f} d of the "
                  f"{t['days_asked']:.1f} d asked, oldest row {d.get('oldest_at')}")
    return (f"| 16 | guard denials | {d['count']} | {'; '.join(parts)}; where: {where}"
            + (f"; top labels: {labels}" if labels else "") + notice + " |")


def _render_overrides(row: dict) -> str:
    """Table row 15. `—` in the count means the row predates this section.

    The count is column 3; the detail names the newest override by reference with
    its timestamp, event type and quoted sentence, then names the rest by
    reference alone. The point of the line is that a reader can ask a week later
    what was overridden, when, and in whose words.

    Two render touches, neither of which the JSON beside this row carries: a `|`
    is escaped so one override cannot break the markdown table (1 of the 87
    person-named rows on the live ledger has one), and a quote past
    `OVERRIDE_RENDER_CHARS` is cut with an ellipsis — the longest live override
    text is 649 characters and a table row is not where a paragraph belongs.
    `overrides.rows[].text` stays verbatim; this only shortens the picture of it.
    """
    ov = row.get("overrides")
    if ov is None:
        return "| 15 | human overrides | — | section not recorded for this row |"
    count = ov.get("count")
    rows = ov.get("rows") or []
    if not count:
        return f"| 15 | human overrides | {count} | no person-named decision event in the window |"
    newest = rows[0]
    quote = str(newest.get("text") or "").replace("|", "\\|")
    if len(quote) > OVERRIDE_RENDER_CHARS:
        quote = quote[:OVERRIDE_RENDER_CHARS].rstrip() + "…"
    tail = ""
    others = ", ".join(_override_ref(r) for r in rows[1:OVERRIDE_REFS_SHOWN])
    if others:
        tail += f"; also {others}"
    if (ov.get("found") or 0) > count:
        tail += f"; {ov['found']} found, {count} listed"
    return (f"| 15 | human overrides | {count} | newest {_override_ref(newest)} "
            f"({newest.get('created_at')} {newest.get('event')}): \"{quote}\"{tail} |")


def scorecard_path() -> Path:
    from scripts.automod import state as S
    return S.STATE_DIR / "scorecard.jsonl"


def record(row: dict, path: Path | None = None) -> Path:
    path = path or scorecard_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")
    return path


#: How long after the newest recorded row another is due. Under a day on
#: purpose: the caller is a pass that runs every few minutes, so the row lands
#: at roughly the same hour each day instead of drifting later by one poll.
RECORD_EVERY_S = 23 * 3600


def last_recorded_at(path: Path | None = None) -> float | None:
    """`computed_at` of the newest row in `scorecard.jsonl`, as epoch seconds.
    Reads the tail only; None when there is no file or no readable row."""
    path = path or scorecard_path()
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 262144))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        try:
            stamp = json.loads(line).get("computed_at")
            return datetime.fromisoformat(stamp).timestamp()
        except (ValueError, TypeError, AttributeError):
            continue
    return None


def record_if_due(*, now: float | None = None, path: Path | None = None,
                  every_s: float = RECORD_EVERY_S, **compute_kwargs) -> Path | None:
    """Append one row when the newest is older than `every_s`; else None.

    Until 2026-11-22 the only writer of `scorecard.jsonl` was the `--record`
    flag and nothing called it: the file held two rows, the newer from
    2026-09-12, so no row of this report had a trend. Housekeeping calls this
    once per pass; it costs a 256 KiB tail read on every pass but one a day."""
    now = time.time() if now is None else now
    last = last_recorded_at(path)
    if last is not None and now - last < every_s:
        return None
    return record(compute(now=now, **compute_kwargs), path)


def parse_since(text: str) -> float:
    """`7d`, `36h`, `2w` or a bare number of days."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([dhw]?)\s*", text or "")
    if not m:
        raise ValueError(f"cannot parse --since {text!r}")
    n, unit = float(m.group(1)), m.group(2)
    return n / 24 if unit == "h" else n * 7 if unit == "w" else n


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Automod scorecard")
    ap.add_argument("--since", default="7d", help="window: 7d, 36h, 2w")
    ap.add_argument("--json", action="store_true", help="print the row as JSON instead of a table")
    ap.add_argument("--record", action="store_true", help="append the row to scorecard.jsonl")
    args = ap.parse_args(argv)
    row = compute(since_days=parse_since(args.since))
    print(json.dumps(row, indent=2) if args.json else render(row))
    if args.record:
        print(f"\nrecorded → {record(row)}")
    return 0


# ── 23: what became of the items each decider ruled on ───────────────────
#
#  23  verdict outcomes        per decider, over 30 d: confirmed items that landed
#                              and stayed landed, retired items that came back
#                              (scripts/automod/verdict_outcomes.py)
#
# Listed here rather than in the module docstring's table: tests and docs pin
# line numbers in this file, and three lines at the top would move all of them.

#: Row 23 is a 30-day reading and the dashboard recomputes the whole scorecard
#: every minute: the join (≈1 s over the 91,527-row store, measured 2026-11-22)
#: is reused for this long. Keyed on the ledger and the board it was read from.
VO_TTL_S = 900.0
_VO_MEMO: dict[tuple[str, str], tuple[float, dict]] = {}


def _verdict_outcomes(ledger: Path | None, backlog_dir: Path, now: float) -> dict:
    """Row 23's payload, `{}` when it cannot be read. Same 30 d window as row
    21 and for the same reason: a verdict of this week has mostly no outcome."""
    key = (str(ledger), str(backlog_dir))
    hit = _VO_MEMO.get(key)
    if hit is not None and 0 <= now - hit[0] < VO_TTL_S:
        return hit[1]
    try:
        if not backlog_dir.exists():
            return {}
        from scripts.automod import verdict_outcomes as VO
        reading = VO.compute(days=SY_WINDOW_DAYS, ledger=ledger, backlog_dir=backlog_dir, now=now)
        out = {"days": reading["days"], "verdicts": reading["verdicts"],
               "min_n": reading["min_n"], "deciders": VO.scorecard_summary(reading)}
    except Exception:
        return {}
    _VO_MEMO[key] = (now, out)
    return out


def _render_verdict_outcomes(row: dict) -> str:
    """Row 23. A decider under the minimum n reads `unmeasured`, never a rate."""
    v = row.get("verdict_outcomes")
    if not isinstance(v, dict) or not v.get("deciders"):
        return "| 23 | verdict outcomes | — | not measured for this row |"

    def rate(r: dict | None) -> str:
        if not r or not r.get("n"):
            return "none"
        if r.get("rate") is None:
            return f"unmeasured ({r['k']}/{r['n']})"
        return f"{_pct(r['rate'])} ({r['k']}/{r['n']})"

    cells = [f"{name}: confirmed→landed-kept {rate(d.get('confirm_landed_kept'))}, "
             f"retired→reopened {rate(d.get('retire_reopened'))}"
             for name, d in v["deciders"].items()]
    return (f"| 23 | verdict outcomes | {v.get('verdicts', 0)} verdicts / {v.get('days', 0):g} d | "
            + "; ".join(cells) + f"; a rate needs n ≥ {v.get('min_n')}, open items excluded |")


# ── row 24: the review grader's measured error (2026-11-22) ────────────────
#
# Rows 2 and 3 compare the grader with the author's own claim; neither says how
# often the grader is WRONG. `review_tools calibrate --set negative --set
# independent --record` grades cases whose labels the grader did not write and
# appends one row per run; this reads the newest. No recorded run is
# `unmeasured`, never 0, and a failed read costs the row and nothing else.

def _grader_error(now: float) -> dict[str, Any]:
    try:
        from scripts.automod import calibration_cases as CC
        reading = CC.scorecard_reading(now=now)
        if reading.get("measured") and "grader_model_served" not in reading:
            served = (CC.read_records() or [{}])[-1].get("grader_model_served")
            if served:
                reading["grader_model_served"] = served
        return reading
    except Exception as exc:  # the scorecard never fails on one row
        return {"measured": False, "error": type(exc).__name__}


def _render_grader_error(row: dict) -> str:
    from scripts.automod import calibration_cases as CC
    reading = row.get("grader_error") or {"measured": False}
    try:
        cells = CC.render_scorecard_reading(reading)
    except Exception:
        cells = "— | calibration reading unreadable"
    # The model that actually served the grading (review stream's
    # `grader_model_served`, 2026-12-24), when the record carries it: an error
    # rate is a measurement of one grader, and the primary changed on 2026-12-21.
    served = reading.get("grader_model_served") if isinstance(reading, dict) else None
    if served:
        cells += f"; graded by {served}"
    return f"| 24 | grader error (labels the grader did not write) | {cells} |"


# ── 25: measured closes ──────────────────────────────────────────────────
#
#  25  measured closes         improvement items with a manifest `metric`: landed,
#                              measured met, measured rejected, pending a fitness row
#                              (scripts/automod/measured_close.py)
#
# Pending is read over the whole ledger — a landing opened ten days ago and
# still unmeasured is this week's news.

def _measured_closes(ledger: Path | None, since: float) -> dict:
    try:
        from scripts.automod import measured_close as MC
        return MC.scorecard_block(_events(ledger), since)
    except Exception:
        return {}


def _render_measured_closes(row: dict) -> str:
    from scripts.automod import measured_close as MC
    return MC.render_scorecard_row(row.get("measured_closes"))


# ── honesty fixes (2026-12-24, review of 2026-12-23 finding 8; landing review 5-6) ──
#
# At the foot so no line above moves. Each helper fills one row's missing case;
# a figure that cannot be measured says so rather than reading healthy.

#: A fitness value older than this is not last night's (row 22).
FITNESS_FRESH_DAYS = 1.5


def _gauge_events(ledger: Path) -> list[dict]:
    """Row 4's gauge reads ALL-TIME judgements; the live file holds 14 days, so an
    item triaged last month read as unjudged. The rotations too, fail-open to the
    live file."""
    from scripts.automod import state as S
    try:
        return S.ledger_rows_merged(ledger)
    except Exception:  # noqa: BLE001
        return _events(ledger)


def _owed_inflow(rows: list[dict]) -> dict[str, Any]:
    """Row 4: owed-check's filings, absent from the row while it was the board's
    largest filer (324 in 30 days). Applied passes only."""
    applied = [e for e in rows if e.get("apply") and e.get("ok")]
    result = [e.get("result") or {} for e in applied]
    return {"owed_filed": sum(len(r.get("filed") or []) for r in result),
            "owed_appended": sum(len(r.get("appended") or []) for r in result),
            "owed_withheld": sum(sum((r.get("withheld") or {}).values()) for r in result)}


def _owed_closes(rows: list[dict]) -> int:
    """Row 9: items owed-check closed with an explicit `close` — "tried, not worth
    another attempt", the loop's other clean negative."""
    return sum(1 for e in rows if e.get("apply") and e.get("ok")
               and (e.get("result") or {}).get("moved") == "closed"
               and any(o.get("outcome") == "close" for o in (e.get("outcomes") or [])))


def _all_met_unlanded(finished: list[dict], close: dict) -> bool:
    """Whether a `rejected` close came from a turn whose outcome reported every
    clause met and nothing landed (the newest finished row of that item at or
    before the close)."""
    iid = close.get("item_id")
    rows = [e for e in finished if e.get("item_id") == iid and _ts(e) <= _ts(close) + 5]
    if not rows:
        return False
    oc = rows[-1].get("outcome")
    if not isinstance(oc, dict) or oc.get("landed"):
        return False
    outs = {c.get("outcome") for c in (oc.get("clause_outcomes") or [])}
    return bool(outs) and outs <= {"met"}


def _acceptance_landed(landed_rows: list[dict], reverted: set) -> dict[str, Any]:
    """Row 1 over every landing the settle sweep recorded (`item_landed`), not over
    the turns that reported an outcome. The turn-based reading dropped the landings
    whose turn timed out (20 in a fortnight, closed on the review's grade) and every
    vault landing (22), so 91 of 92 read `met` and the row could not read unhealthy."""
    rows = [e for e in landed_rows if str(e.get("commit") or "") not in reverted]
    graded = [e for e in rows if e.get("acceptance") in ("met", "not_met", "deferred")]
    met = [e for e in graded if e.get("acceptance") == "met"]
    by_source: dict[str, int] = {}
    for e in met:
        key = str(e.get("acceptance_source") or "round")
        by_source[key] = by_source.get(key, 0) + 1
    return {"recorded": len(rows), "graded": len(graded), "met": len(met),
            "rate": _rate(len(met), len(graded)),
            "vault": sum(1 for e in rows if e.get("vault")),
            "unreported": len(rows) - len(graded), "met_by_source": by_source}


def _render_acceptance(row: dict) -> str:
    a = row["acceptance"]
    al = row.get("acceptance_landed")
    turn = f"{a['met']} met of {a['with_outcome']} landed with an outcome ({a['landed']} landed)"
    if not isinstance(al, dict) or not al.get("recorded"):
        return f"| 1 | acceptance hit rate | {_pct(a['hit_rate'])} | {turn} |"
    src = ", ".join(f"{k} {v}" for k, v in sorted((al.get("met_by_source") or {}).items()))
    return (f"| 1 | acceptance hit rate | {_pct(al.get('rate'))} | {al['met']} met of "
            f"{al['graded']} graded landings ({al['recorded']} recorded, {al.get('vault', 0)} "
            f"vault, {al.get('unreported', 0)} with no verdict); met on: {src or '—'}; "
            f"by the turns' own outcomes: {turn} |")


def _exposed_touch(all_ev: list[dict], human_commits: list[dict], repo: Path, *,
                   since: float, now: float) -> dict[str, Any]:
    """Row 5 over landings with a full `HUMAN_TOUCH_DAYS` of exposure: promoted
    between `since - 7 d` and `now - 7 d`. The window's own landings have had
    less than that, so a rate over them is diluted by work nobody could yet have
    undone."""
    span = HUMAN_TOUCH_DAYS * 86400
    exposed = [e for e in all_ev if e.get("event") == "promoted" and e.get("round_id")
               and since - span <= _ts(e) <= now - span]
    touched = 0
    for p in exposed:
        pts = _ts(p)
        later = [c for c in human_commits if pts < c["ct"] <= pts + span]
        if later and _undone_by_hand(repo, p, later):
            touched += 1
    return {"exposed": len(exposed), "exposed_touched": touched,
            "exposed_rate": _rate(touched, len(exposed))}


def _render_human_touch(h: dict) -> str:
    base = (f"{h['touched_within_7d']} of {h['landed']} landed rounds had a line they added "
            f"removed by a commit the loop did not land within {HUMAN_TOUCH_DAYS} d")
    if "exposed" not in h:
        return f"| 5 | undone by hand | {_pct(h['rate'])} | {base} |"
    return (f"| 5 | undone by hand | {_pct(h.get('exposed_rate'))} | "
            f"{h['exposed_touched']} of {h['exposed']} landings with a full "
            f"{HUMAN_TOUCH_DAYS} d of exposure (the headline; unmeasured with none); "
            f"in the window: {base} |")


def _derived_refused(rows: list[dict]) -> dict[str, Any]:
    """Row 19: owed-check's derived-name refusals. The row counted derived NAMES on
    the board, and the same regex keeps those filings off the board, so it read 1
    of 143. The refusals are counted where they happen (`withheld.derived` on the
    `owed_check` row, since 2026-12-24); None — unmeasured — when no row in the
    window carries the key."""
    carried = [e for e in rows if isinstance((e.get("result") or {}).get("withheld"), dict)]
    if not carried:
        return {"derived_refused": None}
    return {"derived_refused": sum(int((e["result"]["withheld"]).get("derived") or 0)
                                   for e in carried)}


def _fitness_floor_note(benches: list[dict]) -> str:
    """Row 22's tail: which floors are stale, so "none moved" is not read as a
    measured nothing when the floor under it is missing or from another model."""
    stale = [b["bench"] for b in benches if b.get("floor_stale")]
    if not stale:
        return ""
    return (f"; floors stale or missing on {len(stale)} ({', '.join(stale)}), their moves "
            f"are not judged — `fitness floors`")


# ── row 14: what the idle minutes were waiting on ───────────────────────────

#: A decline row is in force this long after it was written: `autocode._log_decline`
#: writes one on a change of reason and again every 30 minutes while it stands.
DECLINE_IN_FORCE_S = 1800 + 120
DECLINE_EVENT = "autocode_decline"


def decline_class(why: str) -> str:
    """The idle class one decline reason belongs to."""
    w = str(why or "").lower()
    if w.startswith("nothing ready"):
        return "nothing_ready"
    if "not yet claimed" in w or "still in flight" in w:
        return "unclaimed"
    if "landing" in w or "flush" in w or "lock" in w:
        return "landing"
    if "halted" in w or "broken" in w or "rollback" in w or "automod.enabled" in w:
        return "halted"
    if "sweep" in w:
        return "sweep"
    return "declined_other"


def ledger_decline(why: str) -> None:
    """One `autocode_decline` ledger row; fail-open (a lost row costs row 14 a
    minute of attribution, never a tick)."""
    try:
        from scripts.automod import state as S
        S.append_event({"event": DECLINE_EVENT, "why": str(why)[:200],
                        "class": decline_class(why)})
    except Exception:  # noqa: BLE001
        pass


def _operator_holds(since: float, now: float) -> list[tuple[float, float]] | None:
    """Operator pause spans from `workers.db`'s `pause_journal`, read-only; None —
    unmeasured — when the store cannot be read."""
    import sqlite3
    try:
        from app import paths as P
        db = Path(P.WORKERS_DB)
        if not db.exists():
            return None
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            rows = conn.execute("SELECT id, value, at, hold_id FROM pause_journal "
                                "ORDER BY id").fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return None
    def stamp(raw) -> float | None:
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    lifts = {r[3]: stamp(r[2]) for r in rows if r[1] == "0" and r[3] is not None}
    out = []
    for rid, value, at, _hold in rows:
        if value != "1":
            continue
        a, b = stamp(at), lifts.get(rid) or now
        if a is not None and b > since and a < now:
            out.append((max(a, since), min(b, now)))
    return out


def _turn_gaps(ev: list[dict], since: float, now: float) -> list[tuple[float, float]]:
    """The idle gaps of a minute or more between implement turns — the same spans
    `_duty_cycle` classifies."""
    spans: list[tuple[float, float]] = []
    open_at: dict[int, float] = {}
    for e in ev:
        if e.get("event") != "backlog_implement":
            continue
        iid = int(e.get("item_id") or 0)
        ph = str(e.get("phase") or "")
        if ph == "started":
            open_at[iid] = _ts(e)
        elif ph in ("finished", "infra_failed", "skipped") and iid in open_at:
            spans.append((open_at.pop(iid), _ts(e)))
    spans.extend((t, now) for t in open_at.values())
    spans = sorted((max(a, since), min(b, now)) for a, b in spans if b > since and a < now)
    merged: list[list[float]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(merged[i][1], merged[i + 1][0]) for i in range(len(merged) - 1)
            if merged[i + 1][0] - merged[i][1] >= 60]


def _idle_causes(ev: list[dict], since: float, now: float, duty: dict, *,
                 holds: list[tuple[float, float]] | None) -> dict[str, Any]:
    """Row 14's idle minutes by what they were waiting on (landing review, finding
    5): an operator hold, then the decline reason in force, else unattributed.

    `promotion_gap` is a label — a gap with a `promoted` or `restart_flushed` row
    near it — and on 2026-12-21 it put a 300-minute operator hold for a bench under
    that label because a flush landed 79 s into it; 3,357 of 4,977 idle minutes in
    the fortnight were "no confirmed item". The classes here come from the
    backend's own decline reason (`autocode_decline` rows) and the pool's pause
    journal. Rows before 2026-12-24 carry no decline row, so `measured` says
    whether this reading has any evidence at all."""
    declines = sorted((_ts(e), str(e.get("class") or decline_class(e.get("why"))))
                      for e in ev if e.get("event") == DECLINE_EVENT)
    causes: dict[str, float] = {}
    for a, b in _turn_gaps(ev, since, now):
        cuts = {a, b} | {t for t, _ in declines if a < t < b}
        for h0, h1 in holds or []:
            cuts |= {t for t in (h0, h1) if a < t < b}
        edges = sorted(cuts)
        for x, y in zip(edges, edges[1:]):
            mid = (x + y) / 2
            if any(h0 <= mid <= h1 for h0, h1 in holds or []):
                cls = "operator_hold"
            else:
                prior = [c for t, c in declines if t <= mid and mid - t <= DECLINE_IN_FORCE_S]
                cls = prior[-1] if prior else "unattributed"
            causes[cls] = causes.get(cls, 0.0) + (y - x)
    return {"idle_causes": {k: round(v / 60, 1) for k, v in sorted(causes.items())},
            "idle_causes_measured": bool(declines) or holds is not None,
            "operator_holds": "unmeasured" if holds is None else len(holds)}


def _render_idle_causes(d: dict) -> str:
    causes = d.get("idle_causes")
    if not isinstance(causes, dict):
        return ""
    if not d.get("idle_causes_measured"):
        return "; idle causes unmeasured (no decline row or pause journal in reach)"
    shown = ", ".join(f"{k.replace('_', ' ')} {v:g} min" for k, v in causes.items()) or "none"
    return f"; idle by cause: {shown}"


if __name__ == "__main__":
    raise SystemExit(main())
