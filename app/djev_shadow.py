"""Record what djev would have decided, beside what production did decide.

Two seams record on an ordinary day: write-time backlog dedupe in
`agent_mcp/backlog.py`, and the entity SAME/DIFFERENT gate in
`scripts/memory/entity_semantic_gate.py`. The third — the recall's `rerank`
seam in `agent_mcp/vault.py` — is NOT one of them while djev is the recall's
ranker. Since #1336 djev IS that ranker (`RECALL_RERANKER = "djev"`), the
dispatch's first arm takes every call, and the hook below it sits in an `elif`
that production never reaches: **structurally dark**, not quiet. Its one live
window is the kill switch pulled to `"qmd"` with the engine still answering — a
ranker rollback, which is precisely when a djev's-order-beside-fusion's-order
row is worth having. Measured on the live log, `rerank`'s last row is
2026-09-21T08:57:40Z while `dedupe` and `entity` still run daily; `seam_log_stats`
below is what says so on `djev_status` instead of leaving it to this paragraph.

The point of one recorder rather than three hooks is that all three want the
same thing (a labelled row per real decision) and all three sit on paths where
being slow is worse than being uninstrumented.

**Nothing here can change a production decision.** `shadow()` returns `None`,
always, having done one `put_nowait`. It has no return value a caller could
branch on by accident.

WHY A BOUNDED QUEUE THAT DROPS
------------------------------
djev is `--max-num-seqs 1`: strictly serialized, with unbounded queueing in
front of it. That is the old secondary's trap, where post-session jobs queued
behind agent turns and the slot's own docstring had to warn about it. A shadow
call must never sit in front of a production decision, so the queue is bounded
and **drops on overflow**, recording the drop. Losing an observation costs a
row; blocking the recall path costs the recall.

WHY THE WORKER DOES THE READING
-------------------------------
A seam enqueues the ids and the text it already holds. Anything that needs
work — the dedupe seam's candidate heads, which are a disk read per candidate
— arrives as a zero-argument callable the WORKER runs. The hot path pays one
`put_nowait` and nothing else.

TWO PROCESS SHAPES, AND BOTH HAVE TO WORK
-----------------------------------------
In the aggregator the worker thread lives as long as the process, and
`main.lifespan` calls `flush()` with a short bound on the way down. In a
script — the entity-resolution sweep — the process exits minutes after its
last call and a daemon thread goes with it, so the sweep calls `flush()` in a
`finally`. What a landing restart still loses is counted into
`dropped_at_shutdown` on the next process's first row: the stack restarts
several times a night, and a silent loss reads exactly like a quiet seam.

MUTED UNDER THE EVAL
--------------------
`eval/run_eval.py` and the regression runner set `LLOYD_DJEV_SHADOW=0`. A
pinned-corpus run recorded as production traffic would poison the very
`label_mass` distribution this log exists to collect the floors from — and
`run_eval.py` calls `_vault_recall` directly, which is where the `rerank` seam
sits. It cannot reach the recorder from there today; a mute whose correctness
depended on that dispatch staying as it is would be a mute with a hidden
precondition, so the mute stays and the seam's condition is stated above rather
than inferred from a row count.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app import djev

logger = logging.getLogger("lloyd-djev-shadow")

#: Outside the repo, like the automod state dir: a landing rewrites the tree
#: while this is being appended to, and `graphify-out/`'s lesson is that
#: derived state inside the tree dirties it and stops the loop.
STATE_DIR = Path.home() / ".local" / "state" / "lloyd-djev"
SHADOW_LOG = STATE_DIR / "shadow.jsonl"
#: Survives the process that could not drain its queue. One integer.
PENDING_DROPS = STATE_DIR / "dropped_at_shutdown.json"

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    #: Deliberately small, and sized off the same probe as `config.yaml`'s
    #: `djev.shadow.queue_max`: 2026-10-25, read over `djev_status`'s
    #: `shadow.seam_log`. The four shadow seams in this module's `SEAMS`
    #: wrote 9,241 rows/day over the seven full UTC days
    #: 2026-10-18..2026-10-24 — 385 rows/hour — and `action_review` alone is
    #: 99.5% of the store. At ~40 ms a decision a healthy backlog is still
    #: single digits, but 385 rows/hour is deeper than 256, so this is a
    #: reporting bound and not an absorbing one: shallow enough that a real
    #: backlog reports overflow is the whole point of the number.
    "queue_max": 256,
    #: Above `djev.DEFAULT_TIMEOUT_S`, because a shadow call has no caller
    #: waiting on it and its states are the large ones (a 12-candidate rerank
    #: pool, an item body).
    "timeout_seconds": 20.0,
    #: Rows are small; this is a guard against a runaway seam, not retention.
    #: #4410 was filed because nothing read this number: the store it bounds reached
    #: 478,739,826 bytes on 2026-11-20 — 1.78x the cap the key declared — while
    #: `_write` appended unconditionally, and no logrotate stanza, tmpfiles entry or
    #: timer covered it either. It is now enforced, on the write path, by
    #: `_enforce_cap` below.
    "max_log_mb": 256,
}

#: How many dated backups a rotation may leave accumulating. The precedent on disk
#: (`shadow.jsonl.bak-20260927`, 12,477,488 bytes) is a hand rotation that has pruned
#: nothing in the seven weeks since, which is the same unbounded store moved sideways;
#: a rotation that copied that behaviour would only relocate the leak #4410 is about.
MAX_BACKUPS = 2

#: Suffix for a backup name: `shadow.jsonl.bak-<YYYYMMDD>`, and `-2`, `-3` … for a
#: second rotation the same day. The date is UTC because the name is machine-facing.
BACKUP_PREFIX = "shadow.jsonl.bak-"

#: Per-seam switches live under `djev.shadow.seams`. A seam absent from the
#: config is ON: adding a seam and forgetting its flag must not be the same as
#: switching it off, which is the failure mode of every allow-list default.
#: `action_review` (P10) is the one seam recorded from the BACKEND process —
#: every worker tool call, `app/harness/action_review.py` — which is why
#: `server.py` flushes this queue on shutdown too.
SEAMS = ("rerank", "dedupe", "entity", "action_review")

_lock = threading.Lock()
_queue: "queue.Queue[_Job] | None" = None
_worker: threading.Thread | None = None
_counters: dict[str, int] = {"enqueued": 0, "dropped": 0, "written": 0,
                             "errors": 0, "skipped": 0}


@dataclass
class _Job:
    seam: str
    #: A string, or a zero-argument callable the WORKER runs. See the module
    #: docstring: the hot path must not read disk.
    state: Any
    questions: Any
    actual: Any = None
    meta: dict = field(default_factory=dict)
    floor: float | None = None
    schema: str = ""
    enqueued_at: float = field(default_factory=time.time)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def config() -> dict:
    """`djev.shadow` over the defaults. Lazy and fail-open, like
    `backlog_similar.dedupe_config`."""
    cfg = dict(DEFAULTS)
    cfg["seams"] = {}
    try:
        from app.config import CONFIG
        block = ((CONFIG or {}).get("djev") or {}).get("shadow") or {}
        if isinstance(block, dict):
            cfg.update({k: v for k, v in block.items() if k in DEFAULTS})
            seams = block.get("seams")
            if isinstance(seams, dict):
                cfg["seams"] = {str(k): bool(v) for k, v in seams.items()}
    except Exception:  # noqa: BLE001 — fail open to the defaults
        pass
    return cfg


def _muted() -> bool:
    """`LLOYD_DJEV_SHADOW=0` — the eval's mute, read per call.

    Per call rather than at import: `run_eval.py` sets it in its own process
    before importing the handler, but the regression runner sets it for a
    child, and a module-level read would freeze whichever came first.
    """
    return os.environ.get("LLOYD_DJEV_SHADOW", "1").strip() in ("0", "false", "no")


def seam_enabled(seam: str, cfg: dict | None = None) -> bool:
    cfg = cfg or config()
    if not cfg.get("enabled", True):
        return False
    return bool((cfg.get("seams") or {}).get(seam, True))


def enabled(seam: str = "") -> bool:
    """Would a call for this seam be recorded at all?"""
    if _muted() or not djev.enabled():
        return False
    return seam_enabled(seam) if seam else bool(config().get("enabled", True))


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------

def _ensure_worker(cfg: dict) -> "queue.Queue[_Job]":
    global _queue, _worker
    with _lock:
        if _queue is None:
            _queue = queue.Queue(maxsize=int(cfg.get("queue_max", 256)))
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run, name="djev-shadow",
                                       daemon=True)
            _worker.start()
        return _queue


def shadow(*, seam: str, state: Any, questions: Any, actual: Any = None,
           meta: dict | None = None, floor: float | None = None,
           schema: str = "") -> None:
    """Record djev's answer to this decision, later, off the caller's thread.

    Returns `None` unconditionally. `state` and `questions` may each be a
    zero-argument callable, which the worker runs — that is where a disk read
    belongs.
    """
    try:
        cfg = config()
        if _muted() or not cfg.get("enabled", True) or not seam_enabled(seam, cfg):
            _bump("skipped")
            return None
        if not djev.enabled():
            _bump("skipped")
            return None
        # A seam names itself and nothing else. The floor and the schema hash
        # come from `eval/djev/schemas.py`, which is where they were measured
        # and frozen — three seams each remembering to pass their own floor is
        # three places for it to go stale after one recalibration.
        if floor is None or not schema:
            fl, sh = _schema_for(seam)
            floor = fl if floor is None else floor
            schema = schema or sh
        q = _ensure_worker(cfg)
        job = _Job(seam=seam, state=state, questions=questions, actual=actual,
                   meta=dict(meta or {}), floor=floor, schema=schema)
        try:
            q.put_nowait(job)
            _bump("enqueued")
        except queue.Full:
            # The whole point of the bound. Counted, never waited on.
            _bump("dropped")
    except Exception as exc:  # noqa: BLE001 — a recorder may never raise
        logger.debug("djev shadow enqueue failed: %s", exc)
    return None


_schema_cache: dict[str, tuple[float | None, str]] = {}


def _schema_for(seam: str) -> tuple[float | None, str]:
    """`(label_mass_floor, schema_hash)` for a seam, or `(None, "")`.

    Cached, and fail-open: `eval/` is not a package the aggregator otherwise
    imports, and a recorder that raised because a sibling tree moved would
    take the seam with it.
    """
    if seam in _schema_cache:
        return _schema_cache[seam]
    try:
        from eval.djev import schemas
        out = (schemas.floor_for(seam), schemas.hash_for(seam))
    except Exception:  # noqa: BLE001
        out = (None, "")
    _schema_cache[seam] = out
    return out


def _bump(key: str, n: int = 1) -> None:
    with _lock:
        _counters[key] = _counters.get(key, 0) + n


# ---------------------------------------------------------------------------
# The worker
# ---------------------------------------------------------------------------

def _resolve(value: Any) -> Any:
    return value() if callable(value) else value


def _digest(state: Any, questions: Any) -> str:
    try:
        blob = json.dumps([state, questions], sort_keys=True, default=str)
    except Exception:  # noqa: BLE001
        blob = repr((state, questions))
    return hashlib.sha1(blob.encode("utf-8", "replace")).hexdigest()[:16]


def _take_pending_drops() -> int:
    """The count a previous process could not drain, read once and cleared."""
    try:
        if not PENDING_DROPS.exists():
            return 0
        n = int(json.loads(PENDING_DROPS.read_text()).get("dropped", 0))
        PENDING_DROPS.unlink(missing_ok=True)
        return n
    except Exception:  # noqa: BLE001
        return 0


def _record_pending_drops(n: int) -> None:
    if n <= 0:
        return
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        prior = 0
        if PENDING_DROPS.exists():
            prior = int(json.loads(PENDING_DROPS.read_text()).get("dropped", 0))
        PENDING_DROPS.write_text(json.dumps({"dropped": prior + n,
                                             "at": time.time()}))
    except Exception as exc:  # noqa: BLE001
        logger.debug("djev shadow: could not record %d shutdown drops: %s", n, exc)


_first_row_pending = threading.Event()
_first_row_pending.set()


def _cap_bytes(cfg: dict) -> int | None:
    """`max_log_mb` as a byte count, or `None` when it is not a usable number.

    `None` means do not bound, and that has to be the answer for a broken value:
    reading a garbage `max_log_mb` as `0` would rotate on every append, and a recorder
    that renames the file per row keeps nothing while looking busy.
    """
    try:
        mb = float(cfg.get("max_log_mb", DEFAULTS["max_log_mb"]))
    except (TypeError, ValueError):
        return None
    return int(mb * 1024 * 1024) if mb > 0 else None


def _newest_row_per_seam() -> list[str]:
    """The newest raw line for each seam this build knows, oldest-first.

    A rotation that drops the whole file reports `dark` for EVERY seam, because
    `seam_log_stats` flips a seam dark on `rows == 0` — so the cut that bounds the
    store would also destroy the #1372 liveness signal, which is the one thing on this
    route a reader acts on. Carrying the newest row per seam keeps that verdict.

    Raw lines, not re-serialised rows: the row is the observation, and a rotation that
    re-dumps it rewrites the distribution the floors are read off. Selection is by the
    row's own `ts`, so a row with no usable timestamp is not carried — it is not a
    liveness signal to `seam_log_stats` either, which skips the same rows for the same
    reason. A seam this build does not know is likewise left behind, matching the
    reader's "its rows are not this build's verdict".

    `errors="replace"` is deliberate and is the one place this can rewrite a byte: a
    line holding bytes that are not valid UTF-8 cannot be emitted byte-for-byte by a
    UTF-8 text write anyway, and sanitising it is what keeps the NEW file readable by
    the strict reader `stats()` uses, which reports `rows: None` for the whole log the
    moment one byte is undecodable.
    """
    newest: dict[str, tuple[float, str]] = {}
    try:
        with SHADOW_LOG.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                raw = line.rstrip("\n")
                if not raw.strip():
                    continue
                try:
                    row = json.loads(raw)
                except Exception:  # noqa: BLE001 — a torn line is not a seam's row
                    continue
                seam = row.get("seam")
                if seam not in SEAMS:
                    continue
                ts = row.get("ts")
                if not isinstance(ts, (int, float)):
                    continue
                if seam not in newest or ts > newest[seam][0]:
                    newest[seam] = (float(ts), raw)
    except Exception as exc:  # noqa: BLE001 — carry nothing rather than lose the row
        logger.debug("djev shadow: could not read rows to carry: %s", exc)
        return []
    return [raw for _, raw in sorted(newest.values(), key=lambda t: t[0])]


def _backup_path(stamp: str) -> Path:
    """The next free backup name: `bak-<YYYYMMDD>`, then `-2`, `-3` …

    The suffix is why `_prune_backups` orders by `st_mtime` and not by name: a `-2`
    string-sorts BEFORE the plain-dated file it came after.
    """
    candidate = STATE_DIR / f"{BACKUP_PREFIX}{stamp}"
    n = 1
    while candidate.exists():
        n += 1
        candidate = STATE_DIR / f"{BACKUP_PREFIX}{stamp}-{n - 1}"
    return candidate


def _prune_backups() -> None:
    """Keep the newest `MAX_BACKUPS` backups and delete the rest, by `st_mtime`."""
    try:
        baks = [p for p in STATE_DIR.glob(f"{BACKUP_PREFIX}*") if p.is_file()]
        baks.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in baks[MAX_BACKUPS:]:
            stale.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001 — a leaked backup is not a lost row
        logger.debug("djev shadow: could not prune backups: %s", exc)


def _rotate(now: float | None = None) -> bool:
    """Rename the over-cap log aside and refill it with one row per seam.

    Rename first, then append: the recorder has a live read-only reader under `eval/`
    that walks this file's tail window, and a truncate-in-place would hand it a short
    read of a file it already measured. An append after the rename cannot clobber a
    concurrent writer either — the worst a second process can do is create the fresh
    file itself, and then both rows are in it.

    Returns whether the log moved out of the way.
    """
    carried = _newest_row_per_seam()
    stamp = datetime.fromtimestamp(time.time() if now is None else now,
                                   timezone.utc).strftime("%Y%m%d")
    backup = _backup_path(stamp)
    os.replace(SHADOW_LOG, backup)
    if carried:
        with SHADOW_LOG.open("a", encoding="utf-8") as fh:
            for raw in carried:
                fh.write(raw + "\n")
    # The rows this cut moved aside are the calibration corpus's next append (#5330):
    # the live log is now a window, and a `label_mass` floor counted off a window shrinks
    # at every cap hit. Folded after the carry so a store that cannot take the fold still
    # keeps its seams lit, and inside its own `try` so a fold failure cannot skip the
    # prune either.
    try:
        fold_into_corpus(backup, reason="rotation")
    except Exception as exc:  # noqa: BLE001 — the corpus is never worth a dark seam
        logger.debug("djev shadow: corpus fold failed after a rotation: %s", exc)
    _prune_backups()
    return True


# ---------------------------------------------------------------------------
# The calibration corpus (#5330)
# ---------------------------------------------------------------------------
#
# A rotation moves the traffic log aside and refills it with one row per seam, so the
# live file is a WINDOW and any count read off it goes DOWN at every cap hit. The
# `label_mass` floors are calibrated against row counts — `architecture/djev.md` §7.3
# froze 84 rerank answers and §6.2 897 dedupe rows — so a count a threshold was read
# off must not be shrinkable by the file that stores it. The rotated-out rows are
# therefore folded, once per file, into an append-only corpus:
#
#   shadow.jsonl            traffic log: capped, recycled  -> seam_log's liveness rows
#   shadow.corpus.jsonl     every row ever rotated out     -> `replay.py --floors`
#
# The name is deliberately OUTSIDE `BACKUP_PREFIX`: `_prune_backups` is the only
# deleter that reaches this directory and its glob is that prefix, so a corpus sharing
# the prefix would be deleted two rotations after the one that wrote it.
# `shadow.fixtures.jsonl`, the 2026-09-27 hand quarantine already in this store, is the
# file-shaped precedent; what was missing was a writer and a reader agreeing on it.
CORPUS_NAME = "shadow.corpus.jsonl"

#: One line per file folded into the corpus: digest, name, rows, why, when. Idempotence
#: lives here rather than in a per-row index — a file is folded once, so re-running the
#: seed over a seeded store adds nothing, and this stays a dozen lines a year instead of
#: two million. A fold that died before journaling duplicates rows, which is why the
#: reader (`read_unique_rows`) collapses them rather than trusting the writer.
CORPUS_SOURCES_NAME = "shadow.corpus.sources.tsv"

SHADOW_CORPUS = STATE_DIR / CORPUS_NAME
CORPUS_SOURCES = STATE_DIR / CORPUS_SOURCES_NAME


def _fold_digest(path: Path) -> str | None:
    """sha256 of a file's bytes, or None when it cannot be read.

    Content, not name: a rotation renames the log, so the same bytes arrive under two
    names and a name-keyed journal would fold one window twice.
    """
    h = hashlib.sha256()
    try:
        with Path(path).open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _folded_digests() -> set[str]:
    """The journal's digests — every file already folded into the corpus."""
    out: set[str] = set()
    try:
        with Path(CORPUS_SOURCES).open("r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    out.add(line.split("\t", 1)[0])
    except OSError:
        pass                                   # no journal yet: nothing is folded
    return out


def fold_into_corpus(path: "Path | str", *, reason: str = "fold") -> dict:
    """Append every row of one shadow-format file to the corpus, once per file.

    Returns what it did rather than raising: the caller on the rotation path must be
    able to report a fold that did not happen without losing the rotation, and the seed
    route reports one line per backup it found.

    The lines are appended verbatim (no re-dump), for the same reason `_rotate` carries
    rows verbatim: the row IS the observation and re-serialising it rewrites the
    distribution the floors are measured on. A file whose digest is already in the
    journal is skipped, so the seed is idempotent.
    """
    src = Path(path)
    digest = _fold_digest(src)
    if digest is None:
        return {"source": src.name, "folded": False, "reason": "unreadable", "rows": 0}
    if digest in _folded_digests():
        return {"source": src.name, "folded": False, "reason": "already-folded",
                "rows": 0}
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    rows = 0
    with src.open("r", encoding="utf-8", errors="replace") as fr, \
            Path(SHADOW_CORPUS).open("a", encoding="utf-8") as fw:
        for line in fr:
            line = line.rstrip("\n")
            if not line.strip():
                continue
            fw.write(line + "\n")
            rows += 1
    try:
        with Path(CORPUS_SOURCES).open("a", encoding="utf-8") as fh:
            fh.write(f"{digest}\t{src.name}\t{rows}\t{reason}\t"
                     f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}\n")
    except OSError:
        # The rows are already in the corpus; losing the journal costs idempotence on
        # the next run of the seed, and the reader collapses the duplicate rows.
        logger.debug("djev shadow: could not journal the corpus fold", exc_info=True)
    return {"source": src.name, "folded": True, "reason": reason, "rows": rows,
            "corpus": str(SHADOW_CORPUS)}


def seed_corpus(store: "Path | None" = None) -> dict:
    """Fold the store's existing rotated logs into the corpus.

    The salvage route (#5330): §7.3's 84 rerank answers and §6.2's 897 dedupe rows now
    exist only inside `shadow.jsonl.bak-*`, and `_prune_backups` deletes the oldest of
    those at the next two cap hits. It READS each backup — no rename, no rewrite, no
    delete, so a fold that went wrong still has its source on disk — and folds oldest
    first so the corpus's own order follows the traffic's. Re-running it adds no row:
    every file's digest is already journalled.
    """
    root = Path(STATE_DIR) if store is None else Path(store)
    found: list[tuple[float, Path]] = []
    for p in root.glob(f"{BACKUP_PREFIX}*"):
        try:
            found.append((p.stat().st_mtime, p))
        except OSError:
            continue
    report: dict[str, Any] = {"store": str(root), "corpus": str(SHADOW_CORPUS),
                             "found": len(found), "folded": [], "skipped": [],
                             "rows": 0}
    for _, bak in sorted(found):
        res = fold_into_corpus(bak, reason="seed")
        (report["folded"] if res["folded"] else report["skipped"]).append(res)
        report["rows"] += res["rows"]
    return report


def read_unique_rows(path: "Path | str") -> "Iterator[dict]":
    """Every DISTINCT row of a shadow-format file, in file order, each once.

    A byte-identical row twice is one observation counted twice, and the corpus holds
    some legitimately: `_rotate` carries the newest row per seam back into the live log,
    so the rotation after next folds that same row a second time. A floor percentile read
    off a duplicated sample is a different measurement, so every reader of the corpus
    comes through here — one writer and one reader agreeing on one count.

    Identity is the whole line, hashed (`sha1`) rather than held, so reading a corpus of
    two million rows costs a set of digests and not a second copy of the file.
    """
    seen: set[str] = set()
    try:
        fh = Path(path).open("r", encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            key = hashlib.sha1(line.encode("utf-8", "replace")).hexdigest()
            if key in seen:
                continue
            seen.add(key)
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                yield rec


def corpus_stats(path: "Path | None" = None) -> dict:
    """Distinct rows and `label_mass` answers per seam, counted on the corpus.

    The corpus-backed count. It is NOT `seam_log_stats()`'s `rows`: that one stays the
    LOG's count because it is the #1372 liveness signal, and a corpus-backed `rows` can
    never go dark — the whole point of the corpus is that it does not shrink.
    """
    src = Path(SHADOW_CORPUS) if path is None else Path(path)
    out: dict[str, Any] = {"corpus": str(src), "exists": src.is_file(), "rows": 0,
                           "duplicate_rows": 0, "seams": {}}
    for rec in read_unique_rows(src):
        out["rows"] += 1
        seam = str(rec.get("seam") or "-")
        s = out["seams"].setdefault(seam, {"rows": 0, "label_mass": 0})
        s["rows"] += 1
        d = rec.get("djev")
        if isinstance(d, dict):
            for a in (d.get("answers") or {}).values():
                if isinstance(a, dict) and isinstance(a.get("label_mass"),
                                                      (int, float)):
                    s["label_mass"] += 1
    try:
        with src.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.strip():
                    out["duplicate_rows"] += 1
    except OSError:
        out["duplicate_rows"] = 0
    out["duplicate_rows"] = max(0, out["duplicate_rows"] - out["rows"])
    return out


def _enforce_cap(incoming_bytes: int, cfg: dict | None = None) -> bool:
    """Rotate when the log plus this row would pass the cap. Does the bound belong
    to the recorder, and the recorder is the only thing that has ever read this key.

    The comparison is `size + incoming > cap`, not `size > cap`: a check that runs
    after the append bounds nothing at the boundary, and the incoming row's length is
    already in hand, so there is no reason to be a row late.
    """
    try:
        cap = _cap_bytes(cfg or config())
        if cap is None:
            return False
        size = SHADOW_LOG.stat().st_size
    except OSError:
        return False                      # no log yet: nothing to bound
    except Exception as exc:  # noqa: BLE001
        logger.debug("djev shadow: cap check failed: %s", exc)
        return False
    if size + incoming_bytes <= cap:
        return False
    try:
        return _rotate()
    except Exception as exc:  # noqa: BLE001 — a failed rotation never costs a row
        _bump("errors")
        logger.debug("djev shadow: rotation failed, appending over the cap: %s", exc)
        return False


def _write(row: dict) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if _first_row_pending.is_set():
            _first_row_pending.clear()
            lost = _take_pending_drops()
            if lost:
                row["dropped_at_shutdown"] = lost
        line = json.dumps(row, default=str) + "\n"
        # The cap is read here, per write, through `config()`: a value frozen at
        # import would keep bounding (or stop bounding) the log at whatever
        # `config.yaml` said when the process started.
        _enforce_cap(len(line.encode("utf-8")))
        with SHADOW_LOG.open("a", encoding="utf-8") as fh:
            fh.write(line)
        _bump("written")
    except Exception as exc:  # noqa: BLE001
        _bump("errors")
        logger.debug("djev shadow: write failed: %s", exc)


def _process(job: _Job, cfg: dict) -> None:
    started = time.time()
    try:
        state = _resolve(job.state)
        questions = _resolve(job.questions)
    except Exception as exc:  # noqa: BLE001 — a seam's own lookup failing is
        # news about that seam, not a reason to lose the row.
        _write({"ts": time.time(), "seam": job.seam, "schema": job.schema,
                "meta": job.meta, "actual": job.actual,
                "error": f"{type(exc).__name__}: {exc}"[:300],
                "queue_ms": round((started - job.enqueued_at) * 1e3, 1)})
        return
    if not questions:
        _bump("skipped")
        return
    answers = djev.ask_sync(state, questions, seam=job.seam, floor=job.floor,
                            timeout=float(cfg.get("timeout_seconds", 20.0)))
    _write({
        "ts": time.time(),
        "seam": job.seam,
        "schema": job.schema,
        "inputs_digest": _digest(state, questions),
        "n_questions": len(questions),
        "meta": job.meta,
        # What production actually decided. The whole value of the row.
        "actual": job.actual,
        "djev": answers.as_dict() if answers is not None else None,
        "queue_ms": round((started - job.enqueued_at) * 1e3, 1),
        "worker_ms": round((time.time() - started) * 1e3, 1),
    })


def _run() -> None:
    """The worker owns the queue it was STARTED with, and exits when the
    module moves off it.

    The first cut read the module global on every iteration and looped on
    `None` with no sleep — `job = _queue.get(...) if _queue else None`
    followed by `if job is None: continue`. `reset_for_tests()` sets
    `_queue = None` while the previous test's daemon thread is still alive,
    and that thread then spun a core at 100% for the life of the process.
    Caught as one pytest worker at 99% CPU starving the other seven.

    Binding `q` once is also the right shape rather than only the safe one: a
    worker draining a queue nobody enqueues into any more has nothing to do.
    """
    cfg = config()
    q = _queue
    if q is None:
        return
    while True:
        try:
            job = q.get(timeout=5.0)
        except queue.Empty:
            if _queue is not q:
                return
            continue
        except Exception:  # noqa: BLE001
            return
        if job is None:
            continue
        try:
            _process(job, cfg)
        except Exception as exc:  # noqa: BLE001 — one bad row never ends the
            # worker; a dead worker turns every later seam silent.
            _bump("errors")
            logger.debug("djev shadow: job failed: %s", exc)
        finally:
            try:
                q.task_done()
            except Exception:  # noqa: BLE001
                pass


def flush(timeout: float = 10.0) -> int:
    """Drain what is queued, up to `timeout`. Returns what was left behind.

    Called from `main.lifespan`'s shutdown with a short bound, and from the
    entity sweep's `finally` — a daemon thread takes the queue with it when a
    script exits, so without this the sweep's ~302 rows a day would be the one
    seam that never recorded anything. Whatever is still queued when the bound
    expires is written to `PENDING_DROPS` and reported on the next process's
    first row.
    """
    q = _queue
    if q is None:
        return 0
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if q.unfinished_tasks == 0:
            return 0
        time.sleep(0.05)
    left = q.unfinished_tasks
    if left > 0:
        _record_pending_drops(left)
        logger.debug("djev shadow: %d rows left at flush", left)
    return left


def stats() -> dict:
    """The recorder's block of `djev_status`. Offline; touches no socket.

    Named for its real reader rather than a list of possible ones: #1372 is a
    change about descriptions that outlived their facts, and this sentence used
    to name a second reader — a state route — that never called it. A field
    added here for a surface that never reads it is stale on arrival, so the
    reader list stays exact. Grep this function's name for the call sites;
    `tests/test_djev_doc_claims.py` pins the sentence.
    """
    q = _queue
    with _lock:
        counts = dict(_counters)
    return {
        **counts,
        "queue_depth": q.qsize() if q is not None else 0,
        "queue_max": int(config().get("queue_max", 256)),
        "worker_alive": bool(_worker and _worker.is_alive()),
        "log": str(SHADOW_LOG),
        "log_rows": _log_rows(),
        # The whole-file count above cannot answer "is THIS seam recording",
        # which is the question #1372 was filed for: 224 rows looked healthy on
        # 2026-09-22 while `rerank` had recorded nothing for a day and a half.
        "seam_log": seam_log_stats(),
        "pending_shutdown_drops": _peek_pending_drops(),
    }


#: A seam whose newest row is older than this reads as `dark` on the status
#: route (#1372 clause 5). Deliberately a day and not a week: `entity` fires
#: about once a day and `dedupe` several, so the seam that legitimately goes
#: silent the longest still fits inside it, and 2026-09-22 — `rerank` at zero
#: rows against `dedupe` 33 and `entity` 25 — sits a whole day outside it.
DARK_AFTER_S = 86400


def seam_log_stats(now: float | None = None) -> dict:
    """Per-seam rows and newest row, read from `SHADOW_LOG`.

    `stats()` has always reported one whole-file `log_rows`, which cannot answer
    the question that actually matters: is THIS seam recording? On 2026-09-22 the
    file held 224 rows and looked healthy while `rerank` had recorded nothing
    since 2026-09-21T08:57:40Z — and the two seams whose counts made the total
    look alive were the two that were fine.

    Offline like `_log_rows`, and same about a read failure: `rows` is `None`,
    not `0`, and `dark` is `None` rather than a verdict, because an unreadable
    log and an empty one are different answers and only one of them is a
    finding. Malformed rows are skipped the way `_write`'s reader skips them.

    `now` is injectable so the age boundary is testable without waiting a day
    for a fixture to go stale.
    """
    now = time.time() if now is None else now
    rows: dict[str, int | None] = {s: 0 for s in SEAMS}
    newest: dict[str, float | None] = {s: None for s in SEAMS}
    unreadable = False
    try:
        if SHADOW_LOG.exists():
            with SHADOW_LOG.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    seam = row.get("seam")
                    if seam not in rows:
                        continue          # a seam this build doesn't know: its
                                          # rows are not this build's verdict
                    ts = row.get("ts")
                    if not isinstance(ts, (int, float)):
                        continue          # no timestamp, no age claim
                    rows[seam] += 1
                    if newest[seam] is None or ts > newest[seam]:
                        newest[seam] = float(ts)
    except Exception:  # noqa: BLE001
        unreadable = True

    out: dict[str, dict] = {}
    for seam in SEAMS:
        last = newest[seam]
        out[seam] = {
            "rows": None if unreadable else rows[seam],
            "last_row_utc": (None if last is None else
                             datetime.fromtimestamp(last, timezone.utc)
                             .isoformat(timespec="seconds")),
            "age_s": None if last is None else max(0, int(now - last)),
            "dark": None if unreadable else (
                rows[seam] == 0 or (now - last) > DARK_AFTER_S),
        }
    return out


def _peek_pending_drops() -> int:
    try:
        if PENDING_DROPS.exists():
            return int(json.loads(PENDING_DROPS.read_text()).get("dropped", 0))
    except Exception:  # noqa: BLE001
        pass
    return 0


def _log_rows() -> int | None:
    """Row count, or `None` when the log cannot be read. Not zero: an
    unreadable log and an empty one are different answers."""
    try:
        if not SHADOW_LOG.exists():
            return 0
        with SHADOW_LOG.open("rb") as fh:
            return sum(1 for _ in fh)
    except Exception:  # noqa: BLE001
        return None


def reset_for_tests() -> None:
    global _queue, _worker
    _schema_cache.clear()
    with _lock:
        _queue = None
        _worker = None
        for k in _counters:
            _counters[k] = 0
    _first_row_pending.set()
