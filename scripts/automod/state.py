"""On-disk state for the self-modification loop.

Everything lives under ``~/.local/state/lloyd-automod/`` — deliberately
**outside the repo**, because the guardian must read it while the repo is
being rewritten. `_pipeline/` would not do: it is gitignored but still inside
the tree, so a `git clean -fdx` would take it.

Two files carry the contract, and they have different jobs:

  * ``last_known_good.json`` — one small object, read under duress by a
    stdlib-only watchdog with the backend dead. Must parse in one read.
  * ``promotions.jsonl`` — the append-only audit trail.

**LKG is advanced only by the guardian**, after a promotion survives its full
observation window. The promoter writes `current.json` and never touches
`last_known_good.json`. That invariant is what makes "last known good" mean
*observed healthy in production* rather than *passed a pre-flight*, and it
guarantees a rollback always targets a commit that already ran clean.

Why this module does not reuse ``scripts.autoresearch.common.ledger_append``:
that function is documented "best-effort — never raises", with no fsync and no
locking. Defensible for a research ledger; wrong for the audit record of what
code is running in production, where a silently dropped line means you cannot
reconstruct what landed. `append_event` here fsyncs and raises.
``tests/test_automod_state.py`` asserts the two behave differently so nobody
later refactors them together.
"""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import os
import re
import secrets
import sys
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


STATE_DIR = Path(
    os.environ.get("LLOYD_AUTOMOD_STATE", Path.home() / ".local" / "state" / "lloyd-automod")
)

LKG_PATH = STATE_DIR / "last_known_good.json"
CURRENT_PATH = STATE_DIR / "current.json"
# Written by the guardian when a promotion settles. `current.json` is DELETED
# at settle, so anything that wants to ask "what landed recently, and what did
# it replace?" after the 15-minute window has nothing to read. That is not
# hypothetical: the nightly regression check keyed on `current.json` and a
# 24-hour job therefore found a promotion under observation essentially never.
LAST_SETTLED_PATH = STATE_DIR / "last_settled.json"
# A rollback the guardian should perform on someone else's behalf. Nothing in
# the backend or the aggregator may roll back inline: both are stopped by the
# rollback itself, so the process doing it dies partway through. The guardian
# is the one component outside that failure domain, and it already owns
# evidence preservation, retry, the denylist and flap protection.
ROLLBACK_REQUEST_PATH = STATE_DIR / "rollback_request.json"
# Last measured quality baseline, written by the automod-regression worker and
# READ (never written) by the guardian, which folds it into the LKG record at
# settle. Keeps "the guardian is the only writer of last_known_good.json"
# true while still letting a venv-only measurement reach it.
EVAL_LAST_PATH = STATE_DIR / "eval_last.json"
LEDGER_PATH = STATE_DIR / "promotions.jsonl"
LOCK_PATH = STATE_DIR / "lock"
# Shared machine resources two gates cannot use at once (see `gate.Gate.run`).
GATE_TESTS_LOCK_PATH = STATE_DIR / "gate-tests.lock"
GATE_CANARY_LOCK_PATH = STATE_DIR / "gate-canary.lock"
PAUSE_PATH = STATE_DIR / "pause"
HALTED_PATH = STATE_DIR / "promotions-halted"
BROKEN_PATH = STATE_DIR / "BROKEN"
DENIED_PATH = STATE_DIR / "denied.json"
# Which tests already fail at a given base commit, as the `tests` rung's base
# probe measured them (see `read_red_set`).
RED_SET_PATH = STATE_DIR / "red_set.json"


def canary_trace_path() -> Path:
    """The last `canary_smoke` rung's structural trace (#828).

    Its own file, never a key in `last_known_good.json`: the guardian is that
    file's only writer, and this one is written by the gate on every passing
    smoke. Resolved at call time from `STATE_DIR`, so a test (or a gate run
    under another state dir) that repoints the module is honoured."""
    return STATE_DIR / "canary_trace.json"


def read_canary_trace(path: Path | None = None) -> dict | None:
    """The previous smoke's trace record, or None when none was ever written
    or it is unreadable — a missing baseline is "nothing to compare", never
    a failure."""
    rec = read_json(path or canary_trace_path())
    return rec if isinstance(rec, dict) else None


def write_canary_trace(record: dict, path: Path | None = None) -> None:
    write_json(path or canary_trace_path(), record)
BROKEN_DIR = STATE_DIR / "broken"
ROUNDS_DIR = STATE_DIR / "rounds"

SCHEMA = 1


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_dirs() -> None:
    for d in (STATE_DIR, BROKEN_DIR, ROUNDS_DIR):
        d.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Atomic JSON
# ---------------------------------------------------------------------------

def write_json(path: Path, payload: dict) -> None:
    """Write `payload` atomically, fsyncing both the file and its directory.

    The directory fsync matters: without it a crash can leave the rename
    unrecorded and the old file in place, which for `last_known_good.json`
    means rolling back to the wrong commit.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    data = json.dumps(payload, indent=2, sort_keys=False)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_verified(path: Path, payload: dict) -> dict:
    """Write `payload` and read it straight back, raising if it did not land.

    This is the direct fix for the defect class documented at
    `tests/test_autoresearch_promotion.py:362`: `snapshot_current_prompts`
    mkdirs unconditionally, never verifies the copy landed, and `promote()`
    overwrites live state anyway — 26 of 83 ledger promotions have no matching
    snapshot and therefore no rollback point. Nothing in this package mutates
    the live tree until its rollback point has been read back from disk.
    """
    write_json(path, payload)
    back = read_json(path)
    if back is None:
        raise RuntimeError(f"rollback point did not land: {path} is unreadable after write")
    for key in ("commit", "rollback_target", "round_id"):
        if key in payload and back.get(key) != payload[key]:
            raise RuntimeError(
                f"rollback point did not round-trip: {path} {key}="
                f"{back.get(key)!r} != {payload[key]!r}"
            )
    return back


# ---------------------------------------------------------------------------
# Ledger — fsyncs, and RAISES (unlike autoresearch's best-effort append)
# ---------------------------------------------------------------------------

def append_event(entry: dict, path: Path | None = None) -> None:
    """Append one JSON line to the promotions ledger. Raises on failure."""
    target = path or LEDGER_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"ts": time.time(), "created_at": now_iso(), **entry}
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with open(target, "a", encoding="utf-8") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


# ── the decoded ledger, once per change instead of once per caller ─────────
#
# Why this exists: one cold `GET /api/dashboard` called `Path.read_text` on the
# ledger **55 times** and `json.loads` 318,670 times over a 6,286,192-byte file
# / 4,808 lines (triage, 2026-09-16, at the 1,142-item board census; re-measured
# at 05:58Z on 2026-09-17 over 6,351,723 bytes: 57 reads and 333,222 decodes —
# both counts rise with the board and the ledger, which is why the test asserts a
# ceiling and not these figures). Measured by
# `tests/test_backlog_ledger_cache.py`, which now asserts at most 1 read per
# cycle against that 55-read baseline. `backlog._ledger_events` decoded
# the file from scratch on every call, and `board_health` plus
# `scorecard.compute` ask it ~55 questions per cycle — triage verdicts, gate
# findings, review records, spawn events, verdicts, sweep verdicts, grouping,
# arch reviews. 3.79 s of a 15.2 s cold cycle was re-decoding the same bytes.
#
# Invalidation is a stat, not a TTL: a cached copy is served only while
# (mtime_ns, size, inode) all match the file, so `append_event` — which grows
# the size — is visible to the next call with no cooperation from the writer.
# An inode change covers an out-of-place rewrite (compaction), which the
# (mtime, size) pair alone could miss if it landed in the same nanosecond.
# Invalidation has to be cross-*process* too, and it is: the writer is often a
# different program (the gate, the guardian, `agent_mcp/automod.py`) appending
# into the same file the backend reads, and a stat of the shared file sees that
# with no IPC. `tests/test_backlog_ledger_cache.py` pins it with a real child
# process, because a `sys.path`-shared in-process append cannot see a
# same-nanosecond rewrite.
#
# One decode is admitted at a time, and the decode runs *holding* the lock.
# That is the shape the dashboard forces: `get_dashboard` offloads `_backlog`
# and `_automod` to separate `asyncio.to_thread` workers, so two threads ask
# for these rows in the same instant, and the answer is the same rows. Check,
# decode, store is not atomic on its own: the live ledger — 6,339,461 bytes,
# 5,834 rows at 05:25Z on 2026-09-17, grown since the 04:44Z census above —
# reads and decodes in 51 ms here, so a lock-free gap admits whoever loses the
# race to decode it again. One read per cycle becomes two, and the clause this
# serves is "at most once". The blocked caller loses nothing: it would have
# spent those same 51 ms decoding, and the GIL serialises the two anyway.
#
# Rows are shared, not copied: a copy per call would be most of the cost back
# again. Nothing downstream writes into a row — the readers build their own
# dicts and sets off them — and `graph_affected` over the 58 `_ledger_events`
# call sites found no mutation. A future caller that wants to annotate a row
# must copy it first.
_ROWS_CACHE_MAX_BYTES = 64 * 1024 * 1024  # ~500 MB decoded; past this, re-decode
_rows_lock = threading.Lock()
_rows_cache: dict[str, tuple[tuple[int, int, int], list[dict]]] = {}
# path -> times this process read it off disk. Instrument, not bookkeeping: it is
# what `tests/test_backlog_ledger_cache.py` measures instead of a wall-clock
# number it cannot reproduce on a tmp_path fixture. Bumped only where the file is
# actually read — a cache hit costs nothing and does not move it.
_rows_reads: dict[str, int] = {}


def ledger_rows(path: Path | None = None) -> list[dict]:
    """Every event in ONE ledger file, decoded at most once per change to it.

    A `.gz` path decodes too — a rotation is a ledger file — but one call is
    still one file: the live-plus-rotations read is `ledger_rows_merged`, and a
    caller that wants the population the retention sweep actually leaves behind
    cannot get it from here.

    Returns the shared row objects — read-only, see the note above. A missing or
    unreadable ledger is `[]`, and a malformed line is skipped rather than
    raising: this is a read-side accelerator for a file the loop appends to
    under lock, so it must never be the reason a panel or a scorecard dies.
    """
    target = path or LEDGER_PATH
    key = str(target)
    try:
        st = target.stat()
    except OSError:
        return []  # no file: not a read, so nothing to decode and nothing to count
    version = (st.st_mtime_ns, st.st_size, st.st_ino)
    # Fast arm: the common case, and it never touches the disk. Re-checked
    # inside the lock below, because `version` was read before the lock and a
    # concurrent decode of a *newer* file may have landed in between.
    if (cached := _rows_cache.get(key)) is not None and cached[0] == version:
        return cached[1]
    with _rows_lock:
        cached = _rows_cache.get(key)
        if cached is not None and cached[0] == version:
            return cached[1]
        # Past here the file comes off disk, and the counter moves — see
        # `ledger_read_count` for why the count is of reads and not of calls.
        # The decode is under the lock: single-flight, see the note above.
        rows, decoded = _decode_ledger(target, st.st_size)
        _rows_reads[key] = _rows_reads.get(key, 0) + 1
        if decoded > _ROWS_CACHE_MAX_BYTES:
            # Decode without caching: holding a rotated-out ledger in RAM is
            # worse than re-decoding it, and the ceiling is a round 64 MiB
            # against the 6,339,461 bytes measured on 2026-09-17. Past the
            # ceiling the cost that matters is RAM, not the 51 ms, so a caller
            # after this one decodes too — one read per caller, never one per
            # question, which is the multiplication #1204 is about.
            return rows
        _rows_cache[key] = (version, rows)
        # A ledger that has been unlinked (a rotation, a test teardown) has no
        # version to match, so its rows would sit here holding their ~4 bytes of
        # dict per row forever. Forget those; the live path can never read two
        # same-named files at once.
        for stale in [k for k in _rows_cache if k != key and not Path(k).exists()]:
            _rows_cache.pop(stale, None)
    return rows


def _decode_ledger(target: Path, size: int) -> tuple[list[dict], int]:
    """(rows, decoded JSONL bytes) for one ledger file; `.gz` decodes too.

    `size` is the caller's already-taken `st.st_size`, and the returned byte count
    is what the cache ceiling is compared against — decoded bytes, not on-disk
    ones, because for a rotation those differ by a factor of four:
    `promotions-archive-202609.jsonl.gz` is 6,756,902 bytes on disk and 29,742,550
    bytes of JSONL (measured 2026-10-23). Bounding by `st_size` alone would admit a
    64 MiB `.gz` — ~300 MB of decoded text — while refusing a plain file of the
    same size, so both branches report what the cache actually holds. A plain
    file's decoded length IS its on-disk length, so `size` is that branch's answer
    rather than a re-stat or a re-encode of 27 MB of text.

    **The plain branch reads with `read_text`, and must keep doing so.**
    `tests/test_backlog_ledger_cache.py` instruments #1204's one-read-per-cycle
    property by counting `pathlib.Path.read_text` calls filtered to the ledger
    path; routing that branch through `read_bytes` scored `reads=0` and inverted
    the node's `reads >= 1` floor into a permanent failure — an instrument
    measuring nothing is worse than one measuring a cost. Only the gzip branch,
    which has no plain-text reading to lose, uses `read_bytes`.

    A `.gz` suffix is the whole gzip route, and the live ledger has never had one:
    the rotations are named `promotions-archive-<YYYYMM>.jsonl.gz` by the retention
    sweep (`scripts/groundskeeper/retention-sweep.py`). Reading one is what #3179
    needed and #3079 could not get from here — a `read_text` cannot open a gzip
    file, which is why the archives were invisible to every reader that went
    through this function. A truncated archive raises `EOFError` out of zlib, not
    `OSError`, and is swallowed here for the same reason: a read-side accelerator
    must not be the reason a panel or a scorecard dies.
    """
    if target.suffix == ".gz":
        try:
            raw = gzip.decompress(target.read_bytes())
        except (OSError, EOFError):
            return [], 0
        text, decoded = raw.decode("utf-8", errors="replace"), len(raw)
    else:
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return [], 0
        decoded = size
    out: list[dict] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out, decoded


def ledger_read_count(path: Path | None = None) -> int:
    """How many times this process has read that file off disk and decoded it.

    The instrument `tests/test_backlog_ledger_cache.py` measures, and it counts
    *reads*, not requests. The distinction is the clause: `ledger_rows` is asked
    ~55 times per cold dashboard cycle by design, which costs nothing; what
    #1204 requires is that the file comes off disk once. A counter on the calls
    could never reach 1, and a test written against one would have to be
    satisfied by something other than what it claims to check.

    Baseline, measured 2026-09-17 04:44Z before the change: **57 reads and
    331,569 `json.loads` in one cold `_backlog()` + `_automod()`** over the live
    6,317,811-byte ledger (the item's own numbers at filing: 55 calls, 3.79 s
    cumulative, 318,670 loads, 6,286,192 bytes). Post-fix that cycle is 1.
    """
    with _rows_lock:
        return _rows_reads.get(str(path or LEDGER_PATH), 0)


#: What the retention sweep names the rotations it rolls out of the live ledger
#: (`scripts/groundskeeper/retention-sweep.py`, `LEDGER_ARCHIVE_AGE_DAYS = 14`).
#: A reader that globs nothing reads one file and silently narrows its own
#: population — #3079 for the landed-outcomes report, #3179 for the review
#: contract, which lost the acceptance of every item confirmed more than 14
#: days before the round that was graded against it.
LEDGER_ARCHIVE_GLOB = "promotions-archive-*.jsonl.gz"


def ledger_archives(path: Path | None = None) -> list[Path]:
    """The rotations beside one ledger, oldest month first.

    Globs at call time, never once at import, so a sweep that lands mid-cycle is
    seen by the next read. Sorted by NAME, and the name carries `%Y%m`, which is
    chronological: `promotions-archive-202609.jsonl.gz` then `-202610.jsonl.gz`.
    """
    target = Path(path or LEDGER_PATH)
    try:
        return sorted(target.parent.glob(LEDGER_ARCHIVE_GLOB))
    except OSError:
        return []


def ledger_rows_merged(path: Path | None = None) -> list[dict]:
    """The live ledger's rows plus every rotation's, in append order.

    Each file goes through `ledger_rows` on its own path, so the single-flight
    cache and the `ledger_read_count` instrument both still hold: two calls over
    an unchanged tree take each file off disk once, and the counter for the LIVE
    path stays at 1 — #1204's one-read-per-cycle property is not traded for the
    gzip branch, it is inherited by it.

    **The live rows come LAST.** The readers this exists for
    (`backlog.confirmed_verdicts`) resolve one row per item by last-wins, so
    order is the semantics: an older archived confirmation of the same item must
    not overwrite a newer live one. `landed_outcomes.ledger_files()` returns
    `[live, *archives]`, which is right for its counts and wrong for a last-wins
    dict — an older archived row would take the item. So this is that list
    reversed, not that pattern copied.

    Rows are the shared read-only objects `ledger_rows` returns: the merged list
    is new, its dicts are not, so filter and copy, never mutate. A row the sweep
    rolled but did not finish removing from the live file appears twice; every
    consumer here resolves by last-wins or by `max(ts)`, which are both
    idempotent in a duplicate, so no dedupe pass is taken (the sweep measured 0
    such rows for #3079, and a canonical-row dedupe over 63k dicts is a cost
    none of these readers needs).

    What it costs, measured 2026-10-23 on the live state dir: 27,518,019 B of
    live JSONL plus 46,648,660 B decoded across the two rotations, held per-file
    by the row cache — one cold merge of 58,283 rows (19,988 live + 26,417 +
    11,878) in 1.55 s, and every read after that in the same process is a cache
    hit. `landed_outcomes` has paid the same shape since #3079, and `item_contract`
    is the only caller that asks.
    """
    target = Path(path or LEDGER_PATH)
    rows: list[dict] = []
    for archive in ledger_archives(target):
        rows += ledger_rows(archive)
    rows += ledger_rows(target)
    return rows


def ledger_rows_reset() -> None:
    """Forget the decoded ledger and every read count. For tests."""
    with _rows_lock:
        _rows_cache.clear()
        _rows_reads.clear()


def read_events(path: Path | None = None, limit: int = 100) -> list[dict]:
    """The newest `limit` events of one ledger file, oldest first.

    Reads through `ledger_rows`, so the file is decoded once per change to it
    and not once per call. Until 2026-11-22 this function read and decoded the
    whole file every time, whatever `limit` was: 0.44 s for the 21.5 MB live
    ledger, paid by ~230 call sites, among them `/api/automod/status` on the
    backend's event loop.

    The rows are shallow copies. `ledger_rows` hands out shared objects on the
    condition that nobody writes into them, and this function's callers were
    written against private dicts; a copy per row keeps a top-level write
    private. A nested value is still shared — copy it before changing it.
    """
    rows = ledger_rows(path or LEDGER_PATH)
    return [dict(row) for row in rows[-limit:]]


# ---------------------------------------------------------------------------
# Last known good
# ---------------------------------------------------------------------------

def read_lkg() -> dict | None:
    return read_json(LKG_PATH)


def write_lkg(commit: str, *, floor: str | None = None, health: dict | None = None,
              eval_baseline: dict | None = None) -> dict:
    """Advance the pointer. Carries the same `eval` attribution as
    `gstate.set_lkg`, which it must: two writers produce this one record — the
    guardian at settle, `bless` here — and a field one of them can erase is a field
    a reader cannot trust.

    `bless` passes no `eval_baseline`, so it carries the previous slot over, and
    without the stamp a hand-bless would sit a stale measurement beside a new
    commit with nothing marking it as somebody else's number (#829).
    """
    existing = read_lkg() or {}
    carried = eval_baseline is None
    stored = eval_baseline if eval_baseline is not None else existing.get("eval", {})
    payload = {
        "schema": SCHEMA,
        "commit": commit,
        "recorded_at": now_iso(),
        # The floor is set once, at install, and never moves: no rollback may
        # land on a tree that predates the guardian's own existence.
        "floor": floor or existing.get("floor") or commit,
        "health": health if health is not None else existing.get("health", {}),
        "eval": stored,
        # True only for a measurement of THIS commit; False for a carry-over of an
        # earlier one; null where no measurement exists at all.
        "eval_for_recorded_commit": (
            None if not stored else
            (not carried and stored.get("commit") == commit)
        ),
        "eval_commit": stored.get("commit") or None,
        "eval_measured_at": stored.get("measured_at") or None,
    }
    return write_verified(LKG_PATH, payload)


def read_current() -> dict | None:
    return read_json(CURRENT_PATH)


def clear_current() -> None:
    try:
        CURRENT_PATH.unlink()
    except FileNotFoundError:
        pass


def read_last_settled() -> dict | None:
    """The most recent promotion that survived its observation window.

    Carries the promotion's own `parent`, which is what a post-landing quality
    check must compare against — by the time it runs, the LKG pointer has
    already advanced to the promoted commit, so comparing against the LKG
    would compare a commit with itself.
    """
    return read_json(LAST_SETTLED_PATH)


def read_eval_last() -> dict | None:
    return read_json(EVAL_LAST_PATH)


def regression_measured(event: dict) -> bool:
    """Whether a `regression_check` row is a measurement at all.

    Five rows on 2026-09-18 compared 0.0 with 0.0 on every document metric — the
    pinned daemon answered nothing in EITHER arm — and recorded "no regression".
    The baseline arm's code was live and answering when it landed, so a baseline
    that retrieved nothing is the instrument, never the change. Checks written
    since refuse that as `regression_skipped`; this is how the rows written
    before it are read, by the queue (the promotion is still unmeasured) and by
    the scorecard (it was never measured). A row with no detail is believed.
    """
    hit = (event.get("detail") or {}).get("doc_hit_rate")
    return not (isinstance(hit, dict) and hit.get("before") == 0.0)


def reverted_commits(events: Iterable[dict]) -> set[str]:
    """Every promoted commit a rollback took off `main`. The one definition.

    A `rollback_succeeded` row names one commit — the promotion the guardian was
    observing, or HEAD — and seven readers took that commit as the whole of it.
    A `reset` route removes everything between HEAD and the commit it restored.
    On 2026-09-21 a regression check blamed a802b979 (#763) while 1e219da9
    (#1038) sat on top of it under observation; the guardian reset from
    1e219da9 to their common parent and wrote `commit: 1e219da9`. a802b979 was
    gone from `main` and read as settled, so #763 was closed as landed a minute
    after its change was reverted, and #939 the same way an hour later.

    So a row that says `route: reset` counts every promotion on the `parent`
    chain from `head_before` back to `restored`, plus the commit its
    `rollback_requested` named. Anything else counts its own commit only: a
    `revert` removes exactly that; the promoter's inline rollback resets to the
    commit it merged onto; and rows written before `route` existed (2026-09-06,
    09-07) name no `head_before`, so walking them would guess. Only promoted
    commits are counted. The first cut walked the 09-06 row through a human
    commit that a later hand restore put back on `main`.

    A land-train rollback (`commits` on the row, oldest first) names every
    commit it took off `main`, by either route, and every one is counted: a
    batch reverted in place removes all of them, not only the `commit` its row
    leads with.
    """
    rows = list(events)
    parent_of = {str(e.get("commit")): str(e.get("parent") or "")
                 for e in rows if e.get("event") == "promoted" and e.get("commit")}
    out: set[str] = set()
    requested = ""
    for e in rows:
        kind = e.get("event")
        if kind == "rollback_requested":
            requested = str(e.get("commit") or "")
            continue
        if kind != "rollback_succeeded":
            continue
        bad = str(e.get("commit") or "")
        if bad:
            out.add(bad)
        batch = e.get("commits")
        if isinstance(batch, list):
            out.update(str(c) for c in batch if c)
        blamed, requested = requested, ""
        stop = str(e.get("restored") or "")
        if e.get("route") != "reset" or not stop or not e.get("head_before"):
            continue
        if blamed and blamed != stop and blamed in parent_of:
            out.add(blamed)
        cur, seen = str(e["head_before"]), set()
        while cur in parent_of and cur != stop and cur not in seen:
            seen.add(cur)
            out.add(cur)
            cur = parent_of[cur]
    out.discard("")
    return out


def write_eval_last(payload: dict) -> None:
    write_json(EVAL_LAST_PATH, payload)


# ---------------------------------------------------------------------------
# Rollback requests — the only way a process inside the blast radius asks for
# a revert
# ---------------------------------------------------------------------------

def request_rollback(*, reason: str, trigger: str, target: str | None = None,
                     commit: str | None = None,
                     commits: list | None = None,
                     changed_paths: list | None = None,
                     metric_floors: dict | None = None,
                     noise_floor_stale: bool | None = None) -> dict:
    """Ask the guardian to roll back. Returns the request as written.

    `target` is optional: omitted, the guardian resolves it the way it would
    for a crash (the promotion's own recorded rollback_target first). Passing
    one is for a manual revert to a specific commit, and the guardian still
    validates it against the floor and the object store before acting.

    `metric_floors` carries the regression check's justification per triggering
    metric — floor, sigma, sigma_source, resolution, n_queries, delta and
    noise_floor_stale — so the alert this request produces can say whether any
    metric actually moved past a floor the instrument could defend, rather than
    only that a threshold was crossed (#1352). `reason` is the prose a human
    quotes; this is the copy a router can branch on, and it survives in the
    ledger event too, because the rollback that mattered most this loop ever
    performed was one whose floor nobody could re-derive afterwards.
    """
    payload = {
        "requested_at": now_iso(),
        "ts": time.time(),
        "reason": str(reason)[:2000],
        "trigger": str(trigger)[:100],
        "target": target,
        "commit": commit,
        # Carried so a request about an ALREADY-SETTLED promotion can still be
        # reverted surgically: by then `current.json` is gone, and without the
        # bad commit the guardian can only reset bluntly to the target.
        "changed_paths": list(changed_paths or []),
        # A whole batch, oldest first (the land train's flush undoing what it
        # could not verify). The guardian treats it as one rollback blaming the
        # newest; absent, the request is the single-commit one it always was.
        **({"commits": list(commits)} if commits else {}),
        "metric_floors": dict(metric_floors or {}),
        "noise_floor_stale": noise_floor_stale,
        "pid": os.getpid(),
    }
    write_json(ROLLBACK_REQUEST_PATH, payload)
    append_event({"event": "rollback_requested", "trigger": trigger,
                  "reason": str(reason)[:1000], "target": target, "commit": commit,
                  **({"commits": list(commits)} if commits else {}),
                  "metric_floors": dict(metric_floors or {}),
                  "noise_floor_stale": noise_floor_stale})
    return payload


def read_rollback_request() -> dict | None:
    return read_json(ROLLBACK_REQUEST_PATH)


# Spelled as `agent-services/guardian/gstate.py` spells it; pinned to that copy
# by `tests/test_guardian_rollback.py`, for the reason given at HALT_SET_EVENT.
ROLLBACK_CLEAR_EVENT = "rollback_request_cleared"


def _caller(depth: int = 2) -> str:
    """`<function> pid <n>` for the frame that called a ledgered edge — the
    actor when the caller named none. Nine promoter sites take the lease; a row
    that says which one is worth more than nine edited call sites."""
    try:
        name = sys._getframe(depth).f_code.co_name
    except ValueError:
        name = "unknown"
    return f"{name} pid {os.getpid()}"


def _record_edge(entry: dict) -> None:
    """Append a safety-state edge, never raising. The lease is taken and
    released around a restart — `clear_pause` from `finally` blocks — and the
    file has already been written or removed by the time this runs, so a ledger
    that cannot be written costs the row and a line on stderr, never the
    landing. (`set_halted`/`clear_halted` raise; they are not on that path.)"""
    try:
        append_event(entry)
    except OSError as exc:
        print(f"automod state: could not ledger {entry.get('event')}: {exc}",
              file=sys.stderr)


def clear_rollback_request(*, by: str | None = None) -> bool:
    """Drop the request, on the record (#2024). True if there was one.

    `request_rollback` appends `rollback_requested`; this was a bare unlink, so
    the ledger showed requests and never what became of them. The guardian's
    own clear (`gstate.AutomodState.clear_rollback_request`) writes the same
    event. A clear that removed nothing appends nothing.
    """
    try:
        ROLLBACK_REQUEST_PATH.unlink()
    except FileNotFoundError:
        return False
    _record_edge({"event": ROLLBACK_CLEAR_EVENT,
                  "by": str(by or _caller())[:100],
                  "path": str(ROLLBACK_REQUEST_PATH)})
    return True


# ---------------------------------------------------------------------------
# Flags
# ---------------------------------------------------------------------------

def is_halted() -> bool:
    return HALTED_PATH.exists()


# The event names are shared with the guardian's own halt writer
# (`agent-services/guardian/gstate.py`), which cannot import this module — it
# has to write the flag while the repo these modules live in is mid-rewrite.
# Two writers, one ledger, one vocabulary: `tests/test_guardian_rollback.py`
# pins the two constants to each other, because a reader buckets on `event`
# and a drifted spelling is a halt that silently stops being on the record.
HALT_SET_EVENT = "promotion_halt_set"
HALT_CLEAR_EVENT = "promotion_halt_clear"


def set_halted(reason: str, *, by: str = "automod") -> None:
    """Freeze promotions, and put the freeze in the ledger as well as the file.

    The file alone used to be the whole record, and `is_halted()` is a bare
    `exists()` on it, so a pass that read `halted: true` could not say when the
    freeze began, why, or who owns clearing it. The 2026-09-21 21:44Z freeze —
    3 h 36 m of no promotions — survived only as prose inside a guardian
    `alert` row and as one field of a later `recovered` row. `request_rollback`
    already appends for exactly the reason its docstring gives: the record has
    to outlive whatever file happened to be open. A re-assertion of an
    already-set halt is recorded too, with `already_halted: true`, so the first
    `promotion_halt_set` row stays the start time.
    """
    already = HALTED_PATH.exists()
    HALTED_PATH.parent.mkdir(parents=True, exist_ok=True)
    HALTED_PATH.write_text(f"{now_iso()} {reason}\n", encoding="utf-8")
    append_event({"event": HALT_SET_EVENT, "by": str(by)[:100],
                  "reason": str(reason)[:2000], "already_halted": already,
                  "path": str(HALTED_PATH)})


def clear_halted(*, by: str) -> bool:
    """Lift the freeze and record it — True only if a freeze was lifted.

    `by` is required because a clear with no actor is the exact gap this
    closes: the one production clear (``round.recover``) leaves a `recovered`
    row that names neither actor nor round, and a hand-clear left nothing at
    all. Callers that want to say who, can; nobody gets to be anonymous. The
    row is appended only when the unlink actually removed the flag — a clear
    against an unset halt records no transition, because none happened.
    """
    try:
        HALTED_PATH.unlink()
    except FileNotFoundError:
        return False
    append_event({"event": HALT_CLEAR_EVENT, "by": str(by)[:100],
                  "path": str(HALTED_PATH)})
    return True


def is_broken() -> bool:
    return BROKEN_PATH.exists()


# Shared with the guardian, which is the only production writer of the flag
# (`gstate.AutomodState.set_broken`, event `broken_set`); pinned to its copy.
BROKEN_SET_EVENT = "broken_set"
BROKEN_CLEAR_EVENT = "broken_cleared"


def clear_broken(*, by: str) -> bool:
    """Lift BROKEN and record who did — True only if the flag was set (#2024).

    The one ledgered route, and the one `round recover` uses. `rm BROKEN` still
    works and still leaves nothing, which is why the guardian's escalation
    alert names `round recover` instead of the file. `by` is required for the
    reason `clear_halted` gives.
    """
    try:
        BROKEN_PATH.unlink()
    except FileNotFoundError:
        return False
    _record_edge({"event": BROKEN_CLEAR_EVENT, "by": str(by)[:100],
                  "path": str(BROKEN_PATH)})
    return True


def pause_remaining() -> float:
    """Seconds left on the maintenance lease, 0 if none/expired."""
    try:
        expiry = float(PAUSE_PATH.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0.0
    return max(0.0, expiry - time.time())


PAUSE_SET_EVENT = "pause_set"
PAUSE_CLEAR_EVENT = "pause_clear"


def set_pause(seconds: float, cap: float = 1800.0, *,
              by: str | None = None) -> float:
    """Take a maintenance lease so the guardian observes but does not act.

    Capped so a forgotten lease cannot disable the watchdog indefinitely. The
    cap the *guardian* enforces lives in its pinned snapshot, not here — this
    one is only a courtesy to callers.

    Ledgered (#2024): the guardian only ever *reads* the lease
    (`pause_remaining`), so a watchdog-suppressed interval had no record of
    when it began, for how long, or who took it. One `pause_set` row per call:
    `started_at`, `seconds` as granted after the cap, `expires_at`, the caller,
    and `refreshed: true` when a live lease was already held, so the first row
    of a run of refreshes stays the start. A lease that simply runs out leaves
    no row — nothing unlinks an expired file, so there is no write to record;
    `expires_at` on the set row is what dates it.
    """
    seconds = max(0.0, min(float(seconds), cap))
    remaining = pause_remaining()
    refreshed = remaining > 0.0
    PAUSE_PATH.parent.mkdir(parents=True, exist_ok=True)
    started = time.time()
    expiry = started + seconds
    # Never shorten a lease somebody holds (2026-12-21, twice): `_flush_locked`
    # overwrote an 1800 s hand-session lease with its 120 s one and then
    # cleared it. A longer lease already on disk stays exactly as written, and
    # is not this process's to clear (`clear_pause` compares the text).
    kept = refreshed and started + remaining >= expiry
    if kept:
        expiry = started + remaining
    else:
        text = str(expiry)
        PAUSE_PATH.write_text(text, encoding="utf-8")
        _PAUSE_WRITTEN["text"] = text
    _record_edge({"event": PAUSE_SET_EVENT, "by": str(by or _caller())[:100],
                  "started_at": now_iso(), "seconds": seconds,
                  "expires_at": expiry, "refreshed": refreshed,
                  **({"kept_longer_lease": True} if kept else {}),
                  "path": str(PAUSE_PATH)})
    return expiry


#: The lease text this process last wrote, so `clear_pause` removes only its
#: own lease and never one a hand session or another process took (the
#: 2026-12-23 landing review, finding 8).
_PAUSE_WRITTEN: dict = {"text": None}


def clear_pause(*, by: str | None = None) -> bool:
    """Release the lease this process wrote and record it — True only if a
    lease file was removed. A lease whose text is not the one this process
    last wrote belongs to somebody else and is left standing to expire."""
    try:
        text = PAUSE_PATH.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    except OSError:
        text = None
    if text is not None and text != (_PAUSE_WRITTEN.get("text") or "").strip():
        return False
    try:
        PAUSE_PATH.unlink()
    except FileNotFoundError:
        return False
    _PAUSE_WRITTEN["text"] = None
    _record_edge({"event": PAUSE_CLEAR_EVENT, "by": str(by or _caller())[:100],
                  "path": str(PAUSE_PATH)})
    return True


def read_denied() -> dict:
    return read_json(DENIED_PATH) or {"commits": [], "trees": []}


def deny(commit: str, tree_hash: str | None = None) -> None:
    """Record a reverted commit so the same change is not re-landed.

    Keyed by SHA *and* by the tree-hash of its changed paths, so a change
    re-derived under a new SHA is caught too. This is the anti-ping-pong
    mechanism.
    """
    d = read_denied()
    if commit and commit not in d["commits"]:
        d["commits"].append(commit)
    if tree_hash and tree_hash not in d["trees"]:
        d["trees"].append(tree_hash)
    write_json(DENIED_PATH, d)


def is_denied(commit: str | None = None, tree_hash: str | None = None) -> bool:
    d = read_denied()
    return bool((commit and commit in d["commits"]) or (tree_hash and tree_hash in d["trees"]))


# ---------------------------------------------------------------------------
# Per-base red set: what already fails at a base commit
# ---------------------------------------------------------------------------

# How many base commits the red set remembers. A base is a live-`main` sha, and
# a round only ever gates against the one it was cut from or rebased onto, so
# the newest few cover every open round with room to spare.
RED_SET_KEEP = 8


def read_red_set(base: str, max_age_s: float | None = None) -> dict | None:
    """The recorded red set for exactly `base`, or None.

    `{"nodes": [...], "by": round_id, "ts": epoch}`. `nodes` may be empty: that
    is a measurement too (a full green run at that base). None when there is no
    entry, the file is unreadable, or the entry is older than `max_age_s`.

    Keyed by the exact base sha, so a preflight rebase is a new entry. The set is
    only ever consulted for nodes that failed at HEAD — a stale or wrong entry
    can at worst skip a probe for a node it names, never hide a failure.
    """
    if not base:
        return None
    d = read_json(RED_SET_PATH) or {}
    entry = (d.get("bases") or {}).get(base)
    if not isinstance(entry, dict):
        return None
    try:
        ts = float(entry.get("ts") or 0)
    except (TypeError, ValueError):
        return None
    if max_age_s is not None and time.time() - ts > float(max_age_s):
        return None
    nodes = entry.get("nodes")
    if not isinstance(nodes, list):
        return None
    return {"nodes": [str(n) for n in nodes], "by": entry.get("by"), "ts": ts}


def write_red_set(base: str, nodes: Iterable[str], by: str = "",
                  merge: bool = True) -> None:
    """Record which tests fail at `base`, keeping the newest `RED_SET_KEEP` bases.

    `merge=True` unions `nodes` into what is already recorded for that base (a
    probe asked about some files, not the whole suite). `merge=False` replaces
    it — a full green run at `base` proves the set is empty. Written atomically
    but unlocked: two gates racing can lose one entry, which costs a probe.
    A caller treats any exception here as "no cache".
    """
    if not base:
        return
    d = read_json(RED_SET_PATH) or {}
    bases = d.get("bases") if isinstance(d.get("bases"), dict) else {}
    prev = bases.get(base) if isinstance(bases.get(base), dict) else {}
    merged = set(str(n) for n in nodes)
    if merge:
        merged |= set(str(n) for n in (prev.get("nodes") or []))
    bases[base] = {"nodes": sorted(merged), "by": by, "ts": time.time()}
    newest = sorted(bases.items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0),
                    reverse=True)[:RED_SET_KEEP]
    write_json(RED_SET_PATH, {"bases": dict(newest)})


def changed_tree_hash(repo, commit: str, paths: list[str]) -> str | None:
    """Content hash of `paths` as they stand at `commit`.

    This is the half of the denylist that makes it mean something. Keying only
    on the SHA catches re-landing the *same commit*, which nothing was ever
    going to do — a round that is re-cut produces a new SHA for identical
    content and sails straight past. Hashing the blob ids of the paths the
    promotion touched catches the change however it is re-derived.

    Returns None when git cannot answer, and callers must treat that as "not
    denied" rather than as a denial: refusing to promote because git hiccuped
    would be a worse failure than the one this prevents.
    """
    if not paths:
        return None
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), "ls-tree", "-r", "--full-tree", commit, "--", *paths],
            capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    return hashlib.sha1(r.stdout.encode("utf-8", "replace")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Detached execution
# ---------------------------------------------------------------------------

def write_gate_report(round_id: str, report: dict) -> Path:
    """`gate.json` is what `land` reads its base and head from. Written by
    `run_gate` and, after a rebase-and-retest inside the promoter, by
    `promote` — one writer for the shape, or the two drift."""
    out = ROUNDS_DIR / round_id
    out.mkdir(parents=True, exist_ok=True)
    path = out / "gate.json"
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# The gate-in-progress marker
# ---------------------------------------------------------------------------
#
# One gate per round at a time. On 2026-09-11 the MCP transport's 300 s read
# timeout fired under a running gate, the pool re-sent the request, and the
# same round was gated twice concurrently — each run spending one of the two
# review attempts on the same commit while the model saw neither. The marker
# is what `automod_gate` checks before spawning and what `automod_gate_wait`
# polls; `run_gate` owns it for the life of the process and clears it in a
# `finally`, so a marker whose pid is dead means the gate died mid-ladder.

def gate_marker_path(round_id: str) -> Path:
    return ROUNDS_DIR / round_id / "gate.running"


def pid_alive(pid) -> bool:
    """A process that exists and is not a zombie. The detached gate and land
    children are never waited on by the lloyd-mcp that spawned them, so one
    that died stays a zombie — `kill(pid, 0)` succeeds on it — until that
    process spawns again or restarts, and its marker would read as live."""
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, ValueError, TypeError, OverflowError):
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{int(pid)}/stat").read_text()
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


#: When a marker's pid has an unreadable cmdline, the most recently it may have
#: started and still be taken for the marker's owner: 5 seconds. `started_at` is
#: wall clock and the kernel's starttime is boot-relative, so the two are
#: reconciled through `/proc/uptime` plus whatever slack that leaves and the
#: interpreter's own seconds-to-import. A recycled pid is a pid the counter came
#: back round to, so it started minutes-to-months after the stamp, never 5 seconds.
MARKER_START_SLACK_S = 5.0


def read_proc_cmdline(pid) -> str | None:
    """`/proc/<pid>/cmdline` with its NULs intact, or None when it cannot be
    read. Distinct from an empty string, which is a readable cmdline with
    nothing in it — a kernel thread or a non-dumpable process — and belongs on
    the starttime leg rather than being taken for identity."""
    try:
        return Path(f"/proc/{int(pid)}/cmdline").read_bytes().decode("utf-8", "replace")
    except (OSError, ValueError, TypeError):
        return None


def _proc_start_epoch(pid) -> float | None:
    """The wall-clock instant `pid` began, or None when any step is unreadable.
    Field 22 of `/proc/<pid>/stat` is clock ticks since boot; `/proc/uptime` is
    what rebases it onto the epoch. Stdlib only — there is no psutil here."""
    try:
        stat = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
        ticks = float(stat.rsplit(")", 1)[1].split()[19])
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    try:
        hz = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):
        hz = 0
    if not hz or hz < 0:
        hz = 100  # the POSIX default; an unusable hz must not fake a start time
    return time.time() - uptime + ticks / float(hz)


def _marker_time(value) -> float | None:
    """A marker's own start stamp in epoch seconds. `started_at` is written as a
    float; the lock payload's `since` and every `started_iso` are `now_iso()`
    text. None when there is nothing to compare against, which is what lets the
    identity leg alone decide."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def identity_is_automod(cmdline: str) -> bool:
    """Whether a `/proc/<pid>/cmdline` names one of this loop's own processes.

    Both launch forms are accepted, and each is matched on an argv POSITION
    rather than as a substring of the whole line, so a process that merely
    mentions the path — `grep scripts.automod gate.log`, `tail
    .../scripts/automod/gate.log` — is not mistaken for the loop: the module
    form (`-m scripts.automod`, or a submodule like `scripts.automod.round`), or
    a `.py` file inside `scripts/automod/`. The `-m` token is matched
    space-free because argv elements are NUL-separated here, unlike
    `app/harness/service_control.py`, which folds two argv words into one
    identity string before matching.

    Every legitimate marker writer is one of these, checked writer by writer on
    2026-11-08: the gate and land children are spawned as
    `[python, "-m", "scripts.automod.round", <verb>, …]` (`round.gate_detached`,
    `round.land_detached`, `round.flush_detached`), `run_gate` and `round.land`
    rewrite their marker with their own pid, and the flush marker is written by
    `promote.flush_pending`, which is reachable only through `round flush`. No
    writer runs inside `lloyd-mcp` or `lloyd-backend`, so an identity check can
    never declare a real holder dead."""
    args = [a for a in str(cmdline or "").split("\0") if a]
    for i, arg in enumerate(args):
        if arg == "-m" and i + 1 < len(args):
            nxt = args[i + 1]
            if nxt == "scripts.automod" or nxt.startswith("scripts.automod."):
                return True
        name = arg.rsplit("/", 1)[-1]
        if name.endswith(".py") and "scripts/automod/" in arg:
            return True
    return False


def marker_pid_is_live(pid, started_at=None) -> bool:
    """Whether `pid` is a live process that could be the automod process owning
    a marker stamped `started_at`.

    `pid_alive` alone is not enough, because pids are recycled: this box runs
    `kernel.pid_max = 4194304` and the pid counter wraps, so a marker outlives
    its process and later names somebody else's. That is not rare — on
    2026-11-08 `gate_in_progress("SM_20261016_164802")` returned a 23-day-dead
    gate because pid 4694 was alive, and `/proc/4694/cmdline` was
    `/usr/lib/thunderbird/thunderbird -contentproc`; a hand-run calibrate
    launcher held for its whole 700 s on `SM_20261105_154814/land.running`
    (pid 367826) for the same reason. The process behind a recycled pid keeps
    changing, which is why the check is "is this one of ours" and never a match
    against a known engine.

    So: the pid exists and is not a zombie (`pid_alive`, whose zombie leg is
    untouched), AND the process at it names `scripts.automod`. When a live
    pid's cmdline cannot be read, the fallback is timing rather than a bare
    "alive": the pid counts as the marker's owner only if it began at or before
    the marker's stamp (plus `MARKER_START_SLACK_S`), since a process that
    started after the marker was written cannot be the one that wrote it. A pid
    with no marker time to compare against keeps the old, weaker verdict — no
    legitimate marker is written without one, so this is the lock payload's
    case, not a hole for a recycled one.
    """
    if not pid_alive(pid):
        return False
    cmdline = read_proc_cmdline(pid)
    if cmdline:
        return identity_is_automod(cmdline)
    started = _marker_time(started_at)
    if started is None:
        return True
    started_now = _proc_start_epoch(pid)
    if started_now is None:
        return True
    return started_now <= started + MARKER_START_SLACK_S


def write_gate_marker(round_id: str, *, pid: int, head: str = "", by: str = "") -> dict:
    path = gate_marker_path(round_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"pid": int(pid), "started_at": time.time(), "started_iso": now_iso(),
           "head": head or "", "by": by or ""}
    path.write_text(json.dumps(rec), encoding="utf-8")
    return rec


def read_gate_marker(round_id: str) -> dict | None:
    path = gate_marker_path(round_id)
    if not path.exists():
        return None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def clear_gate_marker(round_id: str) -> None:
    try:
        gate_marker_path(round_id).unlink()
    except FileNotFoundError:
        pass


def gate_in_progress(round_id: str) -> dict | None:
    """The marker when its process is still a live automod process, else None.
    A dead or recycled-pid marker is left on disk: whether that gate finished
    or died is the reader's call (`gate.json` newer than the marker says
    finished), and no reader here unlinks one (#3926)."""
    rec = read_gate_marker(round_id)
    if rec is None or not marker_pid_is_live(rec.get("pid") or 0, rec.get("started_at")):
        return None
    return rec


# A landing in flight, the same shape as the gate marker and for the same
# kind of reader. `automod_land` returns at once and the turn ends, while the
# detached promoter can spend minutes before it writes `current.json` — a
# re-gate when `main` moved, then up to 15 minutes in `wait_idle`. The
# implement source's reaper used to be kept off such a round only by its
# 20-minute grace; once it runs at turn end, this marker is what says "the
# round is not abandoned, it is being landed". `_land_detached` writes it with
# the child's pid the moment it spawns; `round.land` rewrites it with its own
# and clears it in a `finally`.

def land_marker_path(round_id: str) -> Path:
    return ROUNDS_DIR / round_id / "land.running"


def write_land_marker(round_id: str, *, pid: int, by: str = "") -> dict:
    path = land_marker_path(round_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"pid": int(pid), "started_at": time.time(), "started_iso": now_iso(), "by": by or ""}
    path.write_text(json.dumps(rec), encoding="utf-8")
    return rec


def read_land_marker(round_id: str) -> dict | None:
    path = land_marker_path(round_id)
    if not path.exists():
        return None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def clear_land_marker(round_id: str, *, pid: int | None = None) -> None:
    """Remove the marker. With `pid`, only a marker that process owns."""
    if pid is not None:
        rec = read_land_marker(round_id)
        if rec is not None and int(rec.get("pid") or 0) != int(pid):
            return
    try:
        land_marker_path(round_id).unlink()
    except FileNotFoundError:
        pass


def land_in_progress(round_id: str) -> dict | None:
    """The marker when its process is still a live automod process, else None.
    The recycled-pid case matters most here: `rounds_landing` runs this read over
    every round directory, so one `land.running` naming a pid the kernel handed
    to something else freezes the whole loop, not one round (#3926)."""
    rec = read_land_marker(round_id)
    if rec is None or not marker_pid_is_live(rec.get("pid") or 0, rec.get("started_at")):
        return None
    return rec


def rounds_landing() -> list[str]:
    """Round ids with a LIVE land marker: a landing waiting for the other
    rounds' turns, for the lock, for idle, or restarting. One glob over the
    rounds directory, cheap enough for the worker pool to ask on a claim."""
    out: list[str] = []
    try:
        # One scandir and a stat per round: ~5x cheaper than pathlib's
        # `glob("*/land.running")`, which lists every round's directory.
        rids = sorted(e.name for e in os.scandir(ROUNDS_DIR)
                      if os.path.exists(os.path.join(e.path, "land.running")))
    except OSError:
        return out
    for rid in rids:
        try:
            if land_in_progress(rid):
                out.append(rid)
        except Exception:  # noqa: BLE001 — an unreadable marker is not a landing
            continue
    return out


# ---------------------------------------------------------------------------
# Landing hold (`round hold` / `round unhold`)
# ---------------------------------------------------------------------------
#
# The one bounded input the reaper's passed-gate rescue reads. Before #5260 the
# rescue refused on five things and nothing else, so a landing *order*
# constraint — "not before the next nightly packet exists" — had no surface at
# all: #5258's round carried that sentence in its own report, was rescued at
# 2026-12-16T23:42, landed at 00:46 about 3 h early, and erased the retraction
# line its item was owed before it was ever published. The alternative was
# disabling the rescue, which throws away every green gate.
#
# Per-round, not per-item: the thing being withheld is one round's landing, and
# a round outlives none of its item's verdicts. Per-item would need the reaper to
# load the item, which `_land_if_passed` has never done.
#
# Deliberately NOT `workers/pool.py`'s `_round_hold`, which `tests/test_round_hold.py`
# pins: that one holds *worker jobs* back while a round runs, to protect the
# round's KV prefix, and the pool only ever asks "is a landing running". This
# marker has no process and holds nothing but the rescue.

#: Longest hold a caller can be granted. `set_pause`'s courtesy cap is 1800 s
# because a lease there suppresses the watchdog across one restart; a landing
# hold waits behind a nightly artifact, so the useful unit is hours — but it
# still cannot be unbounded, because a round left open holds every other
# implement poll back twice over (its worktree counts against `round_depth`,
# default 1, and `_rounds_about_to_land` holds the loop for a gated round).
# 12 h covers a full nightly cycle and cannot strand the loop past a day; the
# re-offer that waits behind it costs one round, not a queue.
LANDING_HOLD_MAX_SECONDS = 12 * 3600.0

LANDING_HOLD_SET_EVENT = "landing_hold_set"
LANDING_HOLD_CLEAR_EVENT = "landing_hold_cleared"


def landing_hold_path(round_id: str) -> Path:
    return ROUNDS_DIR / round_id / "land.hold"


def set_landing_hold(round_id: str, seconds: float, reason: str = "", *,
                     by: str | None = None,
                     cap: float = LANDING_HOLD_MAX_SECONDS) -> dict:
    """Withhold the passed-gate rescue from this round for `seconds`, capped.

    Capped so a forgotten hold cannot park a green gate forever — the cap is the
    anti-strand guarantee, since the reaper has no other clock to time a hold
    against. Ledgered like the pause lease: one `landing_hold_set` row per call
    with the granted seconds, the expiry, the caller and `refreshed: true` when
    a live hold was already there. Re-setting rewrites the marker whole, so a
    renewed hold is a new hold and earns its own decline row.
    """
    requested = float(seconds)
    granted = max(0.0, min(requested, cap))
    refreshed = landing_hold(round_id) is not None
    started = time.time()
    expiry = started + granted
    rec = {"round_id": round_id, "seconds": granted, "requested_seconds": requested,
           "capped": granted != requested, "cap_seconds": float(cap),
           "started_at": started, "started_iso": now_iso(),
           "expires_at": expiry,
           "expires_iso": datetime.fromtimestamp(expiry, timezone.utc).strftime(
               "%Y-%m-%dT%H:%M:%SZ"),
           "reason": str(reason or "")[:300], "by": str(by or _caller())[:100],
           "declined_at": 0.0}
    path = landing_hold_path(round_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec), encoding="utf-8")
    _record_edge({"event": LANDING_HOLD_SET_EVENT, "round_id": round_id, "by": rec["by"],
                  "started_at": rec["started_iso"], "seconds": granted,
                  "expires_at": expiry, "expires_iso": rec["expires_iso"],
                  "reason": rec["reason"], "capped": rec["capped"],
                  "refreshed": refreshed, "path": str(path)})
    return rec


def clear_landing_hold(round_id: str, *, by: str | None = None) -> bool:
    """Lift the hold and record it — True only if a marker was removed."""
    try:
        landing_hold_path(round_id).unlink()
    except FileNotFoundError:
        return False
    _record_edge({"event": LANDING_HOLD_CLEAR_EVENT, "round_id": round_id,
                  "by": str(by or _caller())[:100], "path": str(landing_hold_path(round_id))})
    return True


def read_landing_hold(round_id: str) -> dict | None:
    path = landing_hold_path(round_id)
    if not path.exists():
        return None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def landing_hold(round_id: str, now: float | None = None) -> dict | None:
    """The hold while its expiry is still ahead, else None.

    Liveness is the stored `expires_at` and nothing else. `marker_pid_is_live`
    is the right instrument for `gate.running` and `land.running`, which name a
    process, and the wrong one here: a hold has no process, so a pid — or its
    absence — says nothing about whether the constraint still stands. An expired
    marker is left on disk exactly as an expired pause lease is; nothing unlinks
    either, and `expires_at` on the set row is what dates the interval.

    `now` is for a caller that fixed one instant for its whole pass — the reaper
    does — so the hold is judged by the same clock as the turn age beside it.
    """
    rec = read_landing_hold(round_id)
    if rec is None:
        return None
    try:
        expiry = float(rec.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        return None
    if expiry - (time.time() if now is None else float(now)) <= 0.0:
        return None
    return rec


def stamp_landing_hold_declined(round_id: str) -> bool:
    """Mark the hold as announced, and say whether THIS call announced it: True
    once per hold, False on every later pass while it stands.

    The dedup lives on the marker, not on a ledger read, because the reaper's
    ledger read is a tail window (`read_events(limit=500)`): a decline row that
    has scrolled out of that window would then be written again, and the row
    that says "the loop chose not to land this" is the one that must not drift.
    A renewed hold rewrites the marker, `declined_at` included, so a fresh
    constraint earns a fresh row.
    """
    rec = read_landing_hold(round_id)
    if rec is None:
        return False
    try:
        if float(rec.get("declined_at") or 0.0) > 0.0:
            return False
    except (TypeError, ValueError):
        pass
    rec["declined_at"] = time.time()
    rec["declined_iso"] = now_iso()
    try:
        landing_hold_path(round_id).write_text(json.dumps(rec), encoding="utf-8")
    except OSError:
        return False
    return True


# ---------------------------------------------------------------------------
# The land train (`automod.landing.defer_restart`): merged, not yet running
# ---------------------------------------------------------------------------
#
# A deferrable landing fast-forwards `main`, writes `promoted`, and appends
# itself here instead of restarting the services and opening a window. A
# flush (`promote.flush_pending`, `round flush`) restarts once for everything
# listed and writes the ONE `current.json` the guardian judges, carrying
# `commits`. Every write is made under the automod lock (a landing's or the
# flush's), and the guardian never reads or writes this file.

PENDING_PATH = STATE_DIR / "pending_restart.json"
FLUSH_MARKER_PATH = STATE_DIR / "flush.running"


def read_pending(path: Path | None = None) -> list[dict]:
    """The merged-but-not-restarted landings, oldest first. `[]` when none,
    and when the file is unreadable — a flush that cannot read it has nothing
    it could safely claim to be observing."""
    rec = read_json(path or PENDING_PATH)
    entries = (rec or {}).get("entries")
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, dict) and e.get("commit")]


def write_pending(entries: list[dict], path: Path | None = None) -> None:
    target = path or PENDING_PATH
    if not entries:
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        return
    write_verified(target, {"schema": 1, "updated_at": now_iso(), "entries": list(entries)})


def append_pending(entry: dict, path: Path | None = None) -> list[dict]:
    """Add or replace (by `round_id`) one entry; returns the list as written."""
    entries = [e for e in read_pending(path)
               if not (entry.get("round_id") and e.get("round_id") == entry.get("round_id"))]
    entries.append(dict(entry))
    write_pending(entries, path)
    return entries


def remove_pending(commits, path: Path | None = None) -> list[dict]:
    """Drop the entries naming any of `commits`; returns what is left."""
    gone = {str(c) for c in commits or []}
    entries = [e for e in read_pending(path) if str(e.get("commit")) not in gone]
    write_pending(entries, path)
    return entries


def write_flush_marker(*, pid: int, by: str = "") -> dict:
    FLUSH_MARKER_PATH.parent.mkdir(parents=True, exist_ok=True)
    rec = {"pid": int(pid), "started_at": time.time(), "started_iso": now_iso(), "by": by or ""}
    FLUSH_MARKER_PATH.write_text(json.dumps(rec), encoding="utf-8")
    return rec


def read_flush_marker() -> dict | None:
    rec = read_json(FLUSH_MARKER_PATH)
    return rec if isinstance(rec, dict) else None


def clear_flush_marker(*, pid: int | None = None) -> None:
    """Remove the marker. With `pid`, only a marker that process owns."""
    if pid is not None:
        rec = read_flush_marker()
        if rec is not None and int(rec.get("pid") or 0) != int(pid):
            return
    try:
        FLUSH_MARKER_PATH.unlink()
    except FileNotFoundError:
        pass


def flush_in_progress() -> dict | None:
    """The flush marker when its process is a live automod process, else None.
    Held by the implement source (no new round starts under a flush) and by the
    worker pool's round hold, exactly like a live land marker — which is why
    this one reads through the identity check too: it is one global file, so a
    recycled pid in it stops every round, not one (#3926)."""
    rec = read_flush_marker()
    if rec is None or not marker_pid_is_live(rec.get("pid") or 0, rec.get("started_at")):
        return None
    return rec


#: The staged snapshot the guardian unit actually executes. Only it decides
#: what a rollback can do; the repo copy is a candidate until staged.
def guardian_bin_dir() -> Path:
    base = os.environ.get("LLOYD_GUARDIAN_STATE",
                          str(Path.home() / ".local" / "state" / "lloyd-guardian"))
    return Path(base) / "bin"


#: The `gstate.BATCH_SCHEMA` a snapshot must declare before a batch is written.
GUARDIAN_BATCH_SCHEMA = 2


def guardian_batch_aware(bin_dir: Path | None = None) -> bool:
    """Whether the STAGED guardian can roll back a batch record.

    Read from `~/.local/state/lloyd-guardian/bin/gstate.py` — the snapshot the
    unit runs — as text, never imported (it is stdlib and pinned, but
    importing it here would put its module state in the promoter's process).
    False on anything unreadable. This is the interlock: while it is false
    `automod.landing.defer_restart` reads as off, so the promoter never writes
    a record the running guardian would roll back by resetting from the newest
    commit to the oldest one's parent — over whatever foreign commit sits
    between. A guardian change lands in the repo long before it is staged.
    """
    import re
    try:
        text = ((bin_dir or guardian_bin_dir()) / "gstate.py").read_text(encoding="utf-8")
    except OSError:
        return False
    m = re.search(r"^BATCH_SCHEMA\s*=\s*(\d+)\s*$", text, re.M)
    return bool(m) and int(m.group(1)) >= GUARDIAN_BATCH_SCHEMA


def batch_suspended_until(window_s: float, events: Iterable[dict] | None = None) -> float:
    """When landings may batch again after a batch rollback: the latest
    `rollback_succeeded` that took two or more commits off `main`, plus
    `window_s`. 0.0 when there is none.

    A batch rollback blames every landing in it, and most of them did nothing
    wrong — every rollback this loop has performed has been a false positive.
    Re-landing them one at a time for a while is what lets each be judged on
    its own window again, so the next rollback, if any, names one change.
    """
    rows = ledger_rows() if events is None else list(events)
    latest = 0.0
    for e in rows:
        if e.get("event") != "rollback_succeeded":
            continue
        batch = e.get("commits")
        if isinstance(batch, list) and len(batch) >= 2:
            latest = max(latest, float(e.get("ts") or 0))
    return latest + float(window_s) if latest else 0.0


def update_run_spec_base(round_id: str, base: str) -> bool:
    """Move the round's recorded base after a rebase.

    `run_gate` reads `code.base_commit` from `run_spec.yaml`, and `changed_paths`
    is `base...HEAD`. Leave the old base in place after a rebase and the next
    `automod_gate` call computes the round's diff against a commit that is no
    longer its parent — sweeping every file the human committed in between
    into the round's changed paths, and from there into scope checks, the
    tree hash and the promotion record. False if there is no spec to update.
    """
    path = ROUNDS_DIR / round_id / "run_spec.yaml"
    if not path.exists():
        return False
    import yaml
    spec = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    code = spec.setdefault("code", {})
    if code.get("base_commit") == base:
        return True
    code["base_commit"] = base
    path.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    return True


def spawn_detached(argv: list[str], log_path: Path, cwd=None) -> int:
    """Run `argv` in its own session, and return its pid.

    A landing restarts `lloyd-mcp` and `lloyd-backend`. When it is driven from
    an MCP tool the promoter is running *inside* `lloyd-mcp`, and both confs
    set `stopasgroup`/`killasgroup` — so supervisord signals the whole process
    group and kills the promoter mid-flight. What that leaves behind is the
    worst of all the states: the tree fast-forwarded onto the new commit, the
    aggregator stopped (an intentional stop is not auto-restarted), the backend
    still serving old code with no tools, and `current.json` frozen at
    `landing`, which the guardian is specifically told to ignore. Nothing is
    watching, and nothing rolls back.

    `start_new_session=True` puts the child in a new session and therefore a
    new process group, which is exactly what a group signal cannot reach. The
    CLI path survived this by accident, because the Bash tool already spawns
    its children that way.
    """
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(log_path, "ab", buffering=0)
    try:
        proc = subprocess.Popen(
            [str(a) for a in argv],
            cwd=str(cwd) if cwd else None,
            stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True,
        )
    finally:
        fh.close()
    return proc.pid


# ---------------------------------------------------------------------------
# The master switch
# ---------------------------------------------------------------------------

class AutomodDisabled(RuntimeError):
    """`automod.enabled` is false in config.yaml."""


def is_enabled(repo=None) -> bool:
    """Read `automod.enabled` straight from config.yaml.

    Read raw rather than through `app.config` so this works from a stdlib-ish
    context and cannot be affected by overlay expansion. It is an interlock
    against accident, not a sandbox: anything holding the Bash tool can edit
    config.yaml. Its value is that neither the MCP tools NOR the CLI can be
    invoked into a live promotion without a deliberate human edit — before,
    only the tool wrapper checked, and the CLI is what the skill's own worked
    examples use.
    """
    root = Path(repo) if repo else Path(__file__).resolve().parent.parent.parent
    try:
        import yaml
        raw = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8")) or {}
    except Exception:
        return False
    return bool((raw.get("automod") or {}).get("enabled", False))


def chamber_enabled(repo=None) -> bool:
    """Read `automod.chamber` straight from config.yaml, like `is_enabled`.

    On, the next round may start while a promotion is under observation — the
    turn and gate touch only the worktree and the canary ports — and its
    landing waits for that promotion to settle (`promote.wait_for_settle`).
    Off, or unreadable, the loop keeps one promotion's whole window closed to
    new rounds, as it always has.
    """
    root = Path(repo) if repo else Path(__file__).resolve().parent.parent.parent
    try:
        import yaml
        raw = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8")) or {}
    except Exception:
        return False
    return bool((raw.get("automod") or {}).get("chamber", False))


_landing_cfg_cache: dict[str, tuple[tuple, dict]] = {}


def landing_cfg(repo=None) -> dict:
    """`automod.landing` straight from config.yaml, `{}` when unreadable.

    Read raw like `is_enabled`: the promoter runs detached from the backend
    and must not pull `app.config` in behind it.

    Decoded at most once per change to the file, on the `ledger_rows` pattern
    and for the same reason: config.yaml is 89 KB and `yaml.safe_load` on the
    pure-Python loader costs **45 ms** a call, while the promoter's settings
    are read one scalar at a time — the idle budget alone took two, before the
    window keys added four more per landing. Keyed on the resolved path so a
    worktree's config and the live one never share an entry, and on
    `(mtime_ns, size)` so a hand edit is picked up by the next landing without
    a restart. A fresh `dict` is returned each call: the promoter mutates
    nothing here today, and a shared mutable settings dict is a trap to leave
    lying around.
    """
    root = Path(repo) if repo else Path(__file__).resolve().parent.parent.parent
    path = root / "config.yaml"
    try:
        st = path.stat()
    except OSError:
        return {}
    version = (st.st_mtime_ns, st.st_size)
    cached = _landing_cfg_cache.get(str(path))
    if cached is not None and cached[0] == version:
        return dict(cached[1])
    try:
        import yaml
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    cfg = (raw.get("automod") or {}).get("landing")
    cfg = dict(cfg) if isinstance(cfg, dict) else {}
    _landing_cfg_cache[str(path)] = (version, cfg)
    return dict(cfg)


def require_enabled(action: str, repo=None) -> None:
    if not is_enabled(repo):
        raise AutomodDisabled(
            f"automod.enabled is false in config.yaml — refusing to {action}. "
            "The loop ships inert; enabling it is a deliberate human decision.")


# ---------------------------------------------------------------------------
# Lock — one round / promotion / rollback at a time
# ---------------------------------------------------------------------------

class LockHeld(RuntimeError):
    """Another self-modification operation holds the lock.

    `acquire_wait` fills the three attributes when it gives up, so a caller can
    report the wait as a queue rather than as its own failure: `waited_s` (how long
    it queued), `ahead` (live waiters still in front of it, FIFO locks only) and
    `holder` (the lock file's `{pid, owner, since}` payload, or None)."""

    waited_s: float = 0.0
    ahead: int = 0
    holder: "dict | None" = None


class Lock:
    """flock-based mutex whose holder is identifiable and stealable when dead.

    `flock` releases automatically if the holder dies, so staleness is handled
    by the kernel; the JSON payload exists so a human (or an alert) can see
    *who* holds it.
    """

    def __init__(self, path: Path | None = None, owner: str = ""):
        self.path = path or LOCK_PATH
        self.owner = owner
        self._fd: int | None = None

    def acquire(self) -> "Lock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            holder = ""
            try:
                holder = os.read(fd, 4096).decode("utf-8", "replace").strip()
            except OSError:
                pass
            os.close(fd)
            raise LockHeld(f"self-modification lock held: {holder or 'unknown holder'}")
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps(
            {"pid": os.getpid(), "owner": self.owner, "since": now_iso()}
        ).encode())
        os.fsync(fd)
        self._fd = fd
        return self

    def acquire_wait(self, max_wait: float, poll: float = 5.0, *,
                     fifo: "bool | None" = None, ticket: "LockTicket | None" = None,
                     keep_waiting=None, hard_max: "float | None" = None) -> "Lock":
        """`acquire`, queued for up to `max_wait` seconds; `LockHeld` after.

        A FIFO lock (`fifo=True`, or by default a lock whose file name is in
        `FIFO_LOCK_NAMES`) queues by ticket: only the oldest live, polling waiter
        tries the flock, so a waiter that arrived later can no longer take it first.
        Before 2026-12-24 the queue was unordered polling — gates every 5 s, the
        vault probe every 2 s — and SM_20261221_115115 timed out twice while holders
        that began waiting after it held the lock. See `LockTicket` for why a dead
        or stalled waiter cannot block the queue.

        `ticket` is a place already taken with `enqueue()` (the gate's `tests` rung
        enters the queue before its fast tier, so the tier's minutes count as queue
        time); this call consumes it. `keep_waiting(waited_s) -> bool` is asked once
        `max_wait` has passed and the wait goes on while it says yes, up to
        `hard_max` seconds in all — how a caller keeps queueing behind a holder that
        is alive and inside a normal hold instead of giving up on a stale constant.
        """
        started = time.time()
        deadline = started + max_wait
        ceiling = started + max(float(max_wait), float(hard_max or 0.0))
        queued = bool(ticket) or (fifo if fifo is not None
                                  else self.path.name in FIFO_LOCK_NAMES)
        if queued and ticket is None:
            ticket = self.enqueue()
        try:
            while True:
                if ticket is not None:
                    ticket.touch()
                if ticket is None or ticket.ahead() == 0:
                    try:
                        got = self.acquire()
                    except LockHeld:
                        pass
                    else:
                        return got
                now = time.time()
                if now >= deadline:
                    waited = now - started
                    if not (keep_waiting is not None and now < ceiling
                            and _keep_waiting_says_yes(keep_waiting, waited)):
                        exc = LockHeld(
                            f"lock {self.path.name} still held after {waited:.0f}s: "
                            f"{read_lock_payload(self.path) or 'unknown holder'}")
                        exc.waited_s = round(waited, 1)
                        exc.ahead = ticket.ahead() if ticket is not None else 0
                        exc.holder = read_lock_payload(self.path)
                        raise exc
                time.sleep(poll)
        finally:
            if ticket is not None:
                ticket.close()

    def enqueue(self) -> "LockTicket":
        """Take a place in this lock's FIFO queue without waiting (see `LockTicket`)."""
        return LockTicket(self.path)

    def queue_depth(self) -> int:
        """Live waiters queued for this lock right now (0 for an unqueued lock)."""
        return len(LockTicket.live_names(self.path))

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> "Lock":
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()


#: Locks whose `acquire_wait` queues FIFO by default, by file NAME so a test that
#: moves `GATE_TESTS_LOCK_PATH` under tmp keeps the behaviour. `gate-tests.lock` has
#: three consumers (the gate's `tests` rung, the vault-land probe, and through the
#: gate the promoter's under-lock re-gate), all of which call `acquire_wait`.
FIFO_LOCK_NAMES = frozenset({"gate-tests.lock"})

#: A queued waiter that has not touched its ticket for this long is passed over
#: (not removed): it is alive — its flock says so — but not polling, so it cannot
#: take the lock when its turn comes. It keeps its place for when it polls again.
TICKET_STALE_S = 60.0

_TICKET_RE = re.compile(r"^\d{20}-\d+-[0-9a-f]{8}\.t$")


def _keep_waiting_says_yes(fn, waited: float) -> bool:
    try:
        return bool(fn(waited))
    except Exception:  # noqa: BLE001 — a broken policy ends the wait, it never hangs it
        return False


class LockTicket:
    """A place in a lock's FIFO queue: one file in `<lock>.queue/`, flocked by its owner.

    The name sorts by arrival (`time_ns`, zero-padded), so the queue order is the
    directory listing. Robust to a dead waiter by the same kernel fact `Lock`
    relies on: the owner holds `LOCK_EX` on its ticket for as long as it lives,
    so a ticket whose flock anyone else can take belongs to a process that has
    exited, and any reader drops it. The file is created under a temporary name,
    flocked, and only then renamed into the queue, so a visible ticket is always
    already locked. A live waiter that stops polling (a gate running its fast tier,
    a stopped process) is passed over after `TICKET_STALE_S` without losing its
    place. Removal is by exact name match inside the queue directory only.
    """

    def __init__(self, lock_path: Path):
        self.lock_path = Path(lock_path)
        self.dir = Path(str(lock_path) + ".queue")
        self.dir.mkdir(parents=True, exist_ok=True)
        name = f"{time.time_ns():020d}-{os.getpid()}-{secrets.token_hex(4)}.t"
        tmp = self.dir / f".{name}.new"
        fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, json.dumps({"pid": os.getpid(), "since": now_iso()}).encode())
        os.rename(tmp, self.dir / name)
        self.name = name
        self.path = self.dir / name
        self._fd: int | None = fd

    def touch(self) -> None:
        try:
            os.utime(self.path)
        except OSError:
            pass

    def ahead(self) -> int:
        """Live, polling waiters queued in front of this ticket."""
        return sum(1 for n in self.live_names(self.lock_path, fresh_only=True)
                   if n < self.name)

    def close(self) -> None:
        if self._fd is None:
            return
        try:
            self.path.unlink()
        except OSError:
            pass
        try:
            os.close(self._fd)
        finally:
            self._fd = None

    @staticmethod
    def live_names(lock_path: Path, *, fresh_only: bool = False) -> list[str]:
        """Ticket names whose owner is alive, oldest first; dead ones are dropped."""
        qdir = Path(str(lock_path) + ".queue")
        try:
            names = sorted(n for n in os.listdir(qdir) if _TICKET_RE.match(n))
        except OSError:
            return []
        out: list[str] = []
        now = time.time()
        for n in names:
            p = qdir / n
            try:
                fd = os.open(p, os.O_RDONLY)
            except OSError:
                continue
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except OSError:
                    alive = True
                else:
                    alive = False
                    fcntl.flock(fd, fcntl.LOCK_UN)
                if not alive:
                    try:
                        p.unlink()
                    except OSError:
                        pass
                    continue
                if fresh_only:
                    try:
                        if now - os.fstat(fd).st_mtime > TICKET_STALE_S:
                            continue
                    except OSError:
                        continue
                out.append(n)
            finally:
                os.close(fd)
        return out


def read_lock_payload(path: Path | None = None) -> dict | None:
    """Who `Lock.acquire` last wrote into the lock file, or None.

    The payload outlives the lock: `acquire` rewrites it and `release` never
    clears it, so a holder that died leaves its `{pid, owner, since}` behind
    for a human to read. Treat it as a claim, never as a hold — the hold is
    the `flock`, which the kernel dropped the moment the holder exited. What
    makes it useful anyway is that a *live* pid naming itself the owner is
    evidence no other read gives: see `landing_lock`.
    """
    try:
        raw = (path or LOCK_PATH).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        rec = json.loads(raw)
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def landing_lock(path: Path | None = None) -> dict | None:
    """The payload while a landing's pid claims to hold the automod lock.

    `round.land` takes the lock (`round.py`) before the promoter writes
    `current.json` as `landing`, and holds it across the under-lock re-gate
    and `wait_idle` — measured 449 s on 2026-09-17, tests rung 408 s of it.
    (With `automod.landing.chase_outside_lock` the re-gate runs under the
    landing-queue lock instead, `land_queue_lock_path`, and this one is held
    only for the merge — and, on an eager landing, its idle wait.)
    Through that whole window the two reads the implement loop had —
    `read_current()` and `git worktree list` — both said nothing was landing,
    and the round it dispatched at 18:22:05Z could not open while its own
    turn was the one `wait_idle` was waiting out. This read is taken from the
    same file `automod_start` refuses on, so it cannot disagree with the
    refusal.

    Deliberately weaker than a hold, and that is the point: a dead pid means
    a killed landing, not a landing — and so does a live pid that is not an
    automod process, which is the same kill followed by the pid counter coming
    round (`Lock.acquire` stamps `since`, which is what the unreadable-cmdline
    leg compares). Only `land-*` owners count — a `round-start` or `gate-*`
    holder does not have an idle wait to starve. The only holder in the tree is
    `round.py`'s `Lock(owner=f"land-{round_id}")`, i.e. `round land` itself, so
    the identity leg can never misdeclare a real holder dead.
    """
    rec = read_lock_payload(path)
    if not rec or not str(rec.get("owner") or "").startswith("land-"):
        return None
    return rec if marker_pid_is_live(rec.get("pid") or 0, rec.get("since")) else None


# ---------------------------------------------------------------------------
# A vault land in flight (#4583)
# ---------------------------------------------------------------------------
#
# `automod_vault_land` runs synchronously inside lloyd-mcp: validate, the second
# reader's review, the code-agreement probe — which queues behind a running gate's
# tests lock — then the commit and its `vault_land` row. Measured on #4429:
# `seconds: 1529` against `budget: 900`, `lock_wait_s: 629`, so the land outlived the
# 660 s tool-call ceiling and its caller saw a transport error while it was healthy,
# and #4599's implement finalizer wrote "no landing in flight" eleven minutes before
# the row arrived. This marker is the in-flight signal both of them lacked: written
# when `vault_round.land` starts, removed when it returns or raises, keyed by item (or
# by session for an item-less land). Its owner is the lloyd-mcp process, not an
# automod child, so liveness is pid + start time, never `identity_is_automod`.

#: None = beside the ledger the marker announces (`LEDGER_PATH.parent / "vault_lands"`),
#: so whatever isolates a ledger — a test's scratch `LEDGER_PATH` — isolates the marker.
VAULT_LAND_DIR: Path | None = None


def _vault_land_dir() -> Path:
    return VAULT_LAND_DIR if VAULT_LAND_DIR is not None else LEDGER_PATH.parent / "vault_lands"


def _vault_land_key(item_id=None, session_id: str | None = None) -> str | None:
    if item_id is not None and str(item_id).strip():
        try:
            return f"item-{int(item_id)}"
        except (TypeError, ValueError):
            return None
    sid = "".join(c for c in str(session_id or "") if c.isalnum() or c in "_-")
    return f"session-{sid}" if sid else None


def vault_land_marker_path(item_id=None, session_id: str | None = None) -> Path | None:
    key = _vault_land_key(item_id, session_id)
    return _vault_land_dir() / f"{key}.json" if key else None


def write_vault_land_marker(*, item_id=None, session_id: str | None = None,
                            paths: list[str] | None = None, pid: int | None = None) -> dict | None:
    """Record that a vault land for this item (or session) has started. Fail-open."""
    path = vault_land_marker_path(item_id, session_id)
    if path is None:
        return None
    rec = {"pid": int(pid or os.getpid()), "started_at": time.time(),
           "started_iso": now_iso(), "item_id": item_id,
           "session_id": session_id or "", "paths": list(paths or [])}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(rec), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return None
    return rec


def read_vault_land_marker(item_id=None, session_id: str | None = None) -> dict | None:
    path = vault_land_marker_path(item_id, session_id)
    if path is None or not path.exists():
        return None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def clear_vault_land_marker(*, item_id=None, session_id: str | None = None,
                            pid: int | None = None) -> None:
    """Remove the marker; with `pid`, only one that process wrote."""
    path = vault_land_marker_path(item_id, session_id)
    if path is None:
        return
    if pid is not None:
        rec = read_vault_land_marker(item_id, session_id)
        if rec is not None and int(rec.get("pid") or 0) != int(pid):
            return
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _vault_land_marker_live(rec: dict) -> bool:
    pid = rec.get("pid") or 0
    if not pid_alive(pid):
        return False
    started = _marker_time(rec.get("started_at"))
    began = _proc_start_epoch(pid)
    if started is None or began is None:
        return True
    return began <= started + MARKER_START_SLACK_S


def live_vault_land_markers() -> list[dict]:
    """Every marker in the land dir whose land is STILL in flight, oldest stamp first.

    `vault_land_in_progress` answers for ONE item or session, which is the question a
    retried `automod_vault_land` asks. The door that has to ask about all of them at
    once is `scripts/util/vault-commit.sh`'s whole-tree sweep (#5202): with no pathspec
    it stages every dirty path in the vault, and a path a live land is about to commit
    is dirty by definition — so the snapshot takes the land's content under its own
    subject and the land's commit step then truthfully reports "nothing to commit on
    those paths" (35 such `vault_land ok:false` rows since 2026-11-30).

    Liveness is `_vault_land_marker_live` and nothing else, deliberately: a marker that
    read as live to the retry refusal but dead to the sweep would let the snapshot
    commit content the refusal is protecting, and a marker keyed on file existence
    would freeze the nightly snapshot forever, because 5 of the 5 markers on disk when
    #5202 was triaged were dead — a land whose process died leaves its marker behind
    for the next writer (`clear_vault_land_marker` runs only in the land's own
    `finally`). A corrupt or unreadable marker is not live, matching
    `read_vault_land_marker`, so a half-written file cannot hold a path hostage; a
    missing directory is simply no lands in flight.
    """
    out: list[dict] = []
    try:
        candidates = sorted(_vault_land_dir().glob("*.json"))
    except OSError:
        return out
    for path in candidates:
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and _vault_land_marker_live(rec):
            out.append(rec)
    out.sort(key=lambda rec: float(rec.get("started_at") or 0.0))
    return out


def vault_land_in_progress(*, item_id=None, session_id: str | None = None,
                           events: list[dict] | None = None) -> dict | None:
    """The live marker for this item's (or session's) vault land, with its stage, or None.

    A marker whose pid is gone — lloyd-mcp restarted under the land — is not a land in
    flight; it is left on disk for the next writer to overwrite. The returned record
    carries `elapsed_s`, `stage` (`review` until a `vault_review` row for the item lands
    after the marker's start, then `committing`: the code-agreement probe and the commit),
    and, when the gate's tests lock is held, `tests_lock_holder` — the queue the probe is
    waiting in, which is where #4429's 629 s went.
    """
    rec = read_vault_land_marker(item_id, session_id)
    if rec is None or not _vault_land_marker_live(rec):
        return None
    out = dict(rec)
    started = float(rec.get("started_at") or 0)
    out["elapsed_s"] = round(max(0.0, time.time() - started), 1)
    stage = "review"
    try:
        rows = events if events is not None else read_events(limit=300)
        for ev in rows:
            if (ev.get("event") == "vault_review" and rec.get("item_id") is not None
                    and ev.get("item_id") == rec.get("item_id")
                    and float(ev.get("ts") or 0) >= started):
                stage = f"committing (review {ev.get('kind') or '?'})"
    except Exception:  # noqa: BLE001 — a stage is a nicety, the marker is the fact
        pass
    out["stage"] = stage
    try:
        holder = read_lock_payload(GATE_TESTS_LOCK_PATH)
        # The payload outlives the flock, so only a live holder is a queue.
        if holder and marker_pid_is_live(holder.get("pid") or 0, holder.get("since")):
            out["tests_lock_holder"] = {k: holder.get(k) for k in ("owner", "pid", "since")
                                        if holder.get(k) is not None}
    except Exception:  # noqa: BLE001
        pass
    return out


#: How many of the newest ledgered lands the duration reference reads. The same window
#: `gate_duration_stats` takes for a gate: long enough to be a distribution, short enough
#: that a change in what a land costs shows up within a few lands.
VAULT_LAND_STATS_WINDOW = 20


def vault_land_duration_stats(ledger: Path | None = None,
                             *, last: int = VAULT_LAND_STATS_WINDOW) -> dict:
    """How long a vault land takes now: `{n, median_s, p90_s, max_s}` over the newest
    `last` of them, or `{"n": 0}` with no history.

    A number a run is told has to be measured where it is read — the shape
    `backlog.gate_duration_stats` established for the gate. A caller handed back at
    `agent_mcp.automod.VAULT_LAND_HANDBACK_SECONDS` holds its own `elapsed_s` and nothing
    to compare it against: the only durations in the tree were a prose comment inside the
    module that answers it, invisible to the run reading the answer. #4762 was filed 499 s
    into a land that committed at 900 s, its body claiming "13+ min later", because the
    one figure the run could see was the 120 s wait bound.

    The duration is `guards.seconds`, the leg the land measures about itself, taken from
    every `vault_land` row that carries a numeric one. A refused land stays in the
    population: the land a caller is waiting on may yet be refused, and its cost comes
    off the same legs. The reference is derived here on every call rather than written
    down anywhere, because the median here is not a centre either: the long leg is
    `lock_wait_s` — the probe queued behind a running gate's tests lock — and that queue,
    not the land's own compute, is the variable half of what a land costs. So the newest
    window spans an order of magnitude and the median moves with whichever lands happened
    to wait, which is why the spread comes back with it and why a stall is judged against
    `max_s` and never against the median. No probe budget figure belongs in that
    explanation: the ceiling is a constant that has been raised since this helper was
    written, a measured window straddles it either way, and a number written here would
    only go stale the next time it moves.
    """
    secs: list[float] = []
    for row in ledger_rows(ledger or LEDGER_PATH):
        if row.get("event") != "vault_land":
            continue
        guards = row.get("guards")
        value = guards.get("seconds") if isinstance(guards, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            secs.append(float(value))
    recent = secs[-max(1, int(last)):]
    if not recent:
        return {"n": 0}
    ordered = sorted(recent)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    return {"n": len(ordered),
            "median_s": round(median, 1),
            "p90_s": round(ordered[min(len(ordered) - 1,
                                        int(0.9 * (len(ordered) - 1) + 0.5))], 1),
            "max_s": round(ordered[-1], 1)}


def vault_land_duration_note(stats: dict | None = None,
                             ledger: Path | None = None) -> str:
    """The derived duration as one clause, so every surface a run reads states it alike.

    The labels `median of` and `at most` are load-bearing: `tests/test_vault_land_in_flight.py`
    reads the figure back out of a sentence a caller is holding and compares it to the
    payload key, which is the only way to show the handback and the refusal cannot
    disagree. Keep them, and keep the numbers out of this function's own text — they come
    from `vault_land_duration_stats`, and a literal here would be the second unmeasured
    figure #4763 is about.
    """
    st = vault_land_duration_stats(ledger) if stats is None else stats
    if not st or not st.get("n"):
        return ("the ledger holds no finished `vault_land` row yet, so there is no "
                "measured duration to compare this land against")
    return (f"the last {st['n']} ledgered lands took a median of {st['median_s']} s "
            f"(p90 {st['p90_s']} s) and at most {st['max_s']} s")


def vault_land_over_measured_maximum(rec: dict, stats: dict | None = None,
                                     ledger: Path | None = None) -> bool:
    """Whether a live marker has run past the slowest land the ledger records.

    The only verdict elapsed time alone can give: a below-maximum elapsed on a live
    marker is a land still working, because the long leg is `lock_wait_s` — the probe
    queued behind another round's gate tests, named by the marker's own
    `tests_lock_holder` — and not the land's own compute. With no history this is False:
    there is nothing measured to be past, and an absent reference is not evidence of a
    stall, which is the asymmetry #4763 exists to hold.
    """
    st = vault_land_duration_stats(ledger) if stats is None else stats
    top = st.get("max_s") if st else None
    if not st or not st.get("n") or top is None:
        return False
    try:
        return float(rec.get("elapsed_s")) > float(top)
    except (TypeError, ValueError):
        return False


def vault_land_in_flight_text(rec: dict, stats: dict | None = None) -> str:
    """One sentence for a caller holding a live marker: what is running, how long a land
    normally takes, and that a second call now is not safe."""
    who = (f"item #{rec['item_id']}" if rec.get("item_id") is not None
           else f"session {rec.get('session_id') or '?'}")
    lock = rec.get("tests_lock_holder") or {}
    queue = (f"; the gate's tests lock is held by {lock.get('owner') or lock.get('pid')}, "
             f"which the code-agreement probe queues behind" if lock else "")
    st = vault_land_duration_stats() if stats is None else stats
    head = (f"a vault land for {who} is already in flight (started {rec.get('started_iso')}, "
            f"{rec.get('elapsed_s')} s ago, stage: {rec.get('stage')}{queue}; paths: "
            f"{', '.join(rec.get('paths') or [])[:300]}). Do not call it again: it will "
            f"write its own `vault_land` row to promotions.jsonl when it finishes, and "
            f"`git -C ~/obsidian log -1 -- <path>` shows its commit. ")
    if vault_land_over_measured_maximum(rec, st):
        return head + (f"This land is past the slowest land the ledger records — "
                       f"{vault_land_duration_note(st)} — which is the one elapsed that "
                       f"says stalled: read the queue above, and if nothing is queued ahead "
                       f"of it this land is hung and not waiting.")
    if st and st.get("n"):
        return head + (f"A land can outlast the tool-call ceiling, so a timed-out call is "
                       f"usually this one, still running. {vault_land_duration_note(st)}, "
                       f"so this elapsed is a land in progress.")
    return head + ("A land can outlast the tool-call ceiling, so a timed-out call is "
                   f"usually this one, still running. {vault_land_duration_note(st)}; its "
                   "live marker is what proves it is running, and this land has one.")


def vault_land_outcome(*, item_id=None, session_id: str | None = None,
                       paths: list[str] | None = None,
                       ledger: Path | None = None) -> dict:
    """The durable answer to ``automod_vault_land`` for one item/session and path set.

    #5287: the marker answers only while its process lives. Once the land returns, its
    terminal row in ``promotions.jsonl`` is the durable record. Match the newest row for
    the same item (or, when no item was supplied, session) whose requested ``paths`` are
    exactly this request's paths. A successful row answers ``committed`` with its commit;
    a refusal answers ``refused`` and keeps ``reverted`` and ``review_reason`` visible.
    With a live marker and no terminal row the answer is ``in_progress``. Empty git log
    output is never treated as a verdict: before the row is written, both a running land
    and a land that has not reached its commit look identical there.
    """
    wanted = list(paths or [])
    live_marker = vault_land_in_progress(item_id=item_id, session_id=session_id)
    rows = [row for row in ledger_rows(ledger or LEDGER_PATH)
            if row.get("event") == "vault_land"
            and row.get("paths") == wanted
            and ((item_id is not None
                  and str(row.get("item_id") or "") == str(item_id))
                 or (item_id is None and session_id
                     and str(row.get("session_id") or "") == str(session_id)))]
    if rows:
        row = dict(rows[-1])
        committed = row.get("ok") is True and bool(row.get("commit"))
        return {
            "status": "committed" if committed else "refused",
            "ok": row.get("ok"),
            "commit": row.get("commit"),
            "item_id": row.get("item_id"),
            "session_id": row.get("session_id"),
            "paths": row.get("paths"),
            "reverted": row.get("reverted", []),
            "review_reason": row.get("review_reason"),
            "recorded_at": row.get("created_at") or row.get("ts"),
            "row": row,
        }
    return {
        "status": "in_progress" if live_marker is not None else "not_found",
        "commit": None,
        "marker": live_marker,
        "item_id": item_id,
        "session_id": session_id,
        "paths": wanted,
        "ledger": str(ledger or LEDGER_PATH),
    }


# ---------------------------------------------------------------------------
# The landing queue (the 2026-12-23 landing review, finding 1)
# ---------------------------------------------------------------------------
#
# A landing whose `main` moved re-runs the whole gate (the chase). Until this
# lock it did so holding the automod lock, which `round start` takes without
# waiting: 754 lock-held minutes in the week to 2026-12-23, 471 of them the loop
# at zero turns. With `automod.landing.chase_outside_lock` on, `round.land`
# holds THIS lock across the chase and takes the automod lock only for the
# merge, re-checking live HEAD inside it. One landing chases at a time, as
# before; rounds start meanwhile.
#
# Lock order, everywhere: land-queue, then automod, then gate-tests, then
# gate-canary. Nothing that holds a later lock in that list waits for an
# earlier one, so no wait-for cycle exists (tests/test_automod_ar_land_queue.py
# replays it). A non-blocking `acquire` cannot deadlock and may be taken in any
# order.

def land_queue_lock_path() -> Path:
    """Beside the automod lock, derived from it so a test that redirects
    `LOCK_PATH` (conftest does, for every test) redirects this too."""
    return LOCK_PATH.parent / "land-queue.lock"


def round_gates_unlanded(*, exclude: str = "", work_root: Path | None = None) -> list[str]:
    """Round ids whose gate is running, or passed and not yet landed, or whose
    landing is running. One `scandir` of the open round worktrees (`~/lloyd-work`),
    never the 2,000-odd round directories.

    What a commit onto live `main` would force to re-run its whole suite at
    landing: `arch_review` defers on it (finding 4 — in 9 of 19 chases the first
    moved commit was an arch-review doc commit, and in all 19 the moved range
    shared no path with the round). A passed gate is one whose `gate.json` is
    `ok` and names the head the worktree still holds; a round that already
    `promoted` has had its worktree removed. Never raises: an unreadable round
    is not counted.
    """
    from scripts.automod import worktree as W
    root = work_root or W.WORK_ROOT
    out: list[str] = []
    try:
        names = sorted(e.name for e in os.scandir(root) if e.is_dir())
    except OSError:
        return out
    for rid in names:
        if rid == exclude or not W.valid_round_id(rid):
            continue
        try:
            if gate_in_progress(rid) or land_in_progress(rid):
                out.append(rid)
                continue
            report = read_json(ROUNDS_DIR / rid / "gate.json") or {}
            if report.get("ok") is not True or not report.get("head"):
                continue
            wt = root / rid / "home" / "lloyd"
            if wt.is_dir() and W.head(wt) == str(report.get("head")):
                out.append(rid)
        except Exception:  # noqa: BLE001 — an unreadable round is not a gate
            continue
    return out
