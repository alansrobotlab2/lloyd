"""Guardian-side view of the self-modification state. Stdlib only.

Reads the same files `scripts/automod/state.py` writes, but reimplements the
access rather than importing it — the guardian must be able to read its
rollback target while the repo those modules live in is mid-rewrite.

Degradation ladder for a missing or unusable LKG pointer:
  1. `last_known_good.json`
  2. the most recent `promoted` ledger record's `parent`
  3. refuse and escalate

There is deliberately no fourth step. A watchdog that *guesses* at a commit is
worse than one that pages a human.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload, indent=2))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def append_event(ledger: Path, entry: dict) -> None:
    ledger.parent.mkdir(parents=True, exist_ok=True)
    payload = {"ts": time.time(), "created_at": now_iso(), **entry}
    with open(ledger, "a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def read_events(ledger: Path, limit: int = 200) -> list[dict]:
    if not ledger.exists():
        return []
    out: list[dict] = []
    try:
        for line in ledger.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        return []
    return out[-limit:]


# The halt transition names, spelled exactly as
# `scripts.automod.state.HALT_SET_EVENT` / `HALT_CLEAR_EVENT` spells them. This
# module may not import that one (it writes state while the repo holding it is
# mid-rewrite), so the duplication is deliberate and a test pins the two pairs
# equal: `tests/test_guardian_rollback.py`
# `test_the_two_halt_writers_share_one_event_vocabulary`.
HALT_SET_EVENT = "promotion_halt_set"
HALT_CLEAR_EVENT = "promotion_halt_clear"

# The other file-gated safety-state edges (#2024), same arrangement: spelled as
# `scripts.automod.state` spells them and pinned to it by
# `tests/test_guardian_rollback.py`. `BROKEN` is set here and cleared there;
# the rollback request is created there and cleared on both sides.
BROKEN_SET_EVENT = "broken_set"
BROKEN_CLEAR_EVENT = "broken_cleared"
ROLLBACK_CLEAR_EVENT = "rollback_request_cleared"

# How far back the flap count reads. `read_events` defaults to the last 200
# rows, and at the ledger's real rate (about 1,400 rows a day, 2026-10-01) 200
# rows span roughly five hours — less than `FLAP_WINDOW_SECONDS` (6 h) — so a
# rollback could fall out of the count while still inside the window. The
# edges #2024 puts on the ledger add rows, so the count reads by a bound sized
# for the window rather than inheriting that default.
FLAP_SCAN_ROWS = 20000

# What this snapshot can judge. 2: a `current.json` carrying `commits`
# (oldest..newest, the land train's one record for several merged rounds) is
# rolled back as a batch — reset only when `rollback_target..HEAD` is exactly
# the batch, every commit reverted in place otherwise — and settles with one
# `settled` row per commit. The promoter reads this line out of the STAGED copy
# (`scripts/automod/state.py::guardian_batch_aware`) and writes no batch record
# until it says 2: a guardian running an older snapshot would reset from the
# newest commit to the oldest one's parent and take any foreign commit in
# between with it. Read as text, never imported, so keep it one plain line.
BATCH_SCHEMA = 2


def batch_commits(record: dict | None) -> list[str]:
    """The batch a record or request names, oldest first — `[]` for anything
    that is not two or more distinct well-formed shas. A one-commit batch is
    judged exactly as a record without `commits` always was."""
    raw = (record or {}).get("commits")
    if not isinstance(raw, list):
        return []
    shas = [c for c in raw if _is_sha(c)]
    if len(shas) != len(raw) or len(shas) < 2 or len(set(shas)) != len(shas):
        return []
    return shas


class AutomodState:
    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir)
        self.lkg_path = self.dir / "last_known_good.json"
        self.current_path = self.dir / "current.json"
        self.ledger = self.dir / "promotions.jsonl"
        self.pause = self.dir / "pause"
        self.halted = self.dir / "promotions-halted"
        self.broken = self.dir / "BROKEN"
        self.denied = self.dir / "denied.json"
        self.broken_dir = self.dir / "broken"
        # Written here at settle. `current.json` is deleted at that moment, so
        # without this nothing can answer "what landed recently, and what did
        # it replace?" once the window closes — which is why the nightly
        # quality check, keyed on current.json, could essentially never run.
        self.last_settled = self.dir / "last_settled.json"
        # Read-only from the guardian's side: the quality worker writes it and
        # the guardian folds it into the LKG record at settle. Keeps "only the
        # guardian writes last_known_good.json" true.
        self.eval_last = self.dir / "eval_last.json"
        # A rollback someone inside the blast radius asked for.
        self.rollback_request = self.dir / "rollback_request.json"
        # Written by _rollback_once when a reverted commit touched
        # agent-services/guardian/ (#5421). The guardian runs from a pinned
        # snapshot that is only re-staged by the unit's ExecStartPre
        # (guardian-stage.sh); this flag tells that script the snapshot is
        # stale and must be re-staged on the next unit start. The guardian
        # cannot restart itself mid-rollback, so the flag is the handoff.
        self.restage_requested = self.dir / "restage_requested"

    # ── rollback target ────────────────────────────────────────────────
    def rollback_target(self, current: dict | None = None) -> tuple[str | None, str]:
        """Where to restore to, most specific source first.

        When a promotion is under observation, its own recorded
        `rollback_target` wins. The promoter computes that at landing time and
        it means exactly one thing: the tree as it stood immediately before
        this change. That is the only commit a rollback of *this* promotion is
        entitled to reach.

        The LKG pointer is the fallback, and it is a far blunter instrument,
        because it advances only when a promotion SETTLES. Two rollbacks in a
        row leave it stranded wherever it last settled while HEAD keeps moving
        with ordinary human commits — so reverting to it discards everything
        landed in between. On 2026-09-06 that turned a single false positive
        into 26 commits of lost work: LKG had sat at 14:24 all day, so a
        rollback of a promotion whose parent was six hours newer took the
        whole evening with it.

        `current.json` recorded the right answer that day and nothing read it.
        """
        if current and _is_sha(current.get("rollback_target")):
            return current["rollback_target"], "current.json rollback_target"
        if current and _is_sha(current.get("parent")):
            return current["parent"], "current.json parent"
        lkg = read_json(self.lkg_path)
        if lkg and _is_sha(lkg.get("commit")):
            return lkg["commit"], "last_known_good.json"
        for ev in reversed(read_events(self.ledger)):
            if ev.get("event") == "promoted" and _is_sha(ev.get("parent")):
                return ev["parent"], "ledger promoted.parent"
        return None, "no usable rollback target"

    def floor(self) -> str | None:
        lkg = read_json(self.lkg_path) or {}
        return lkg.get("floor")

    def lkg(self) -> dict | None:
        return read_json(self.lkg_path)

    def current(self) -> dict | None:
        return read_json(self.current_path)

    def set_lkg(self, commit: str, *, health: dict | None = None,
                eval_baseline: dict | None = None) -> None:
        """Advance the pointer, carrying `health` and `eval` unless told otherwise.

        Pass `eval_baseline` only when the measurement was taken for THIS commit;
        otherwise the previous slot is carried over. Carrying is correct — a
        promotion that has not been measured yet must not lose the measurement
        that exists — but a carried number is not this promotion's baseline, and
        until #829 nothing in the record could tell the two apart.
        `eval_for_recorded_commit` is the record's own answer to "is the quality
        baseline beside me the one for the commit named above?", computed here
        rather than left to the reader: read 2026-09-18, the live record held
        `commit` 4a3ac776 recorded 2026-09-17T23:51Z carrying an `eval` for
        fadbc235 measured 2026-09-14T11:03Z, with nothing marking it stale.

        Stamped even when the slot is empty, so a reader can ask the question of
        every record — an absent field and a `false` look alike at a glance.
        """
        existing = read_json(self.lkg_path) or {}
        carried = eval_baseline is None
        stored = eval_baseline if eval_baseline is not None else existing.get("eval", {})
        write_json_atomic(self.lkg_path, {
            "schema": 1,
            "commit": commit,
            "recorded_at": now_iso(),
            "floor": existing.get("floor") or commit,
            "health": health if health is not None else existing.get("health", {}),
            "eval": stored,
            # Attribution of the slot, beside the slot. True only for a
            # measurement of this exact commit; False for a carry-over of an
            # earlier one; null where no measurement exists at all.
            "eval_for_recorded_commit": (
                None if not stored else
                (not carried and stored.get("commit") == commit)
            ),
            "eval_commit": stored.get("commit") or None,
            "eval_measured_at": stored.get("measured_at") or None,
        })

    def clear_current(self) -> None:
        try:
            self.current_path.unlink()
        except FileNotFoundError:
            pass

    def write_last_settled(self, payload: dict) -> None:
        write_json_atomic(self.last_settled, payload)

    def read_eval_last(self) -> dict | None:
        return read_json(self.eval_last)

    # ── rollback requests ──────────────────────────────────────────────
    def read_rollback_request(self) -> dict | None:
        return read_json(self.rollback_request)

    def clear_rollback_request(self, *, by: str = "guardian") -> bool:
        """Consume the request, on the record. True if there was one.

        The create edge has always been a `rollback_requested` row; the remove
        edge was a bare unlink, so the ledger could say a rollback was asked
        for and never that the request was taken (#2024). No row for a clear
        that removed nothing: no transition happened.
        """
        try:
            self.rollback_request.unlink()
        except FileNotFoundError:
            return False
        self._record({"event": ROLLBACK_CLEAR_EVENT, "by": str(by)[:100],
                      "path": str(self.rollback_request)})
        return True

    def _record(self, entry: dict) -> None:
        """Append a safety-state edge. The flag is the guard's input and is
        already written or removed by the time this runs; a ledger that cannot
        be written must never stop the escalation or the rollback behind it."""
        try:
            append_event(self.ledger, entry)
        except OSError:
            pass

    # ── flags ──────────────────────────────────────────────────────────
    def pause_remaining(self, cap: float) -> float:
        try:
            expiry = float(self.pause.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return 0.0
        remaining = expiry - time.time()
        # The cap is enforced HERE, from the pinned snapshot, so a forgotten or
        # over-long lease written by anything else cannot disable the watchdog.
        return max(0.0, min(remaining, cap))

    def is_broken(self) -> bool:
        return self.broken.exists()

    def is_halted(self) -> bool:
        """Promotions are halted — usually by this guardian's own flap protection.

        Read by the liveness predicate: a STOPPED backend while halted is the
        quarantine stop the guardian itself performed, not an outage.
        """
        return self.halted.exists()

    def set_broken(self, reason: str, *, by: str = "guardian") -> None:
        """Write the terminal flag and put the transition on the ledger.

        The flag was the whole record: `escalate` appends an `escalated` row
        after this returns, but that row is about the incident, and a second
        caller of `set_broken` would have left nothing (#2024). Same shape as
        `set_halted`; a re-assertion carries `already_broken: true` so the
        first row stays the start time.
        """
        already = self.broken.exists()
        self.broken.parent.mkdir(parents=True, exist_ok=True)
        self.broken.write_text(f"{now_iso()} {reason}\n", encoding="utf-8")
        self._record({"event": BROKEN_SET_EVENT, "by": str(by)[:100] or "guardian",
                      "reason": str(reason)[:2000], "already_broken": already,
                      "path": str(self.broken)})

    def set_halted(self, reason: str, *, by: str = "guardian") -> None:
        """Freeze promotions and record the freeze in the automod ledger.

        This is the only halt writer that runs in production: the flap
        quarantine and the vault tripwire both call it, and the flag they
        write is what `is_halted()` gates the liveness predicate on and what
        the dashboard publishes as `halted`. Until now the flag was the entire
        record — no ledger row named a halt transition, so the 2026-09-21
        21:44Z quarantine survived only as prose inside an `alert` row. The
        sibling `escalate` already shows the shape: set the flag, then append
        the event. A re-assertion of an already-set halt carries
        `already_halted: true` so the first set row remains the start time.
        """
        already = self.halted.exists()
        self.halted.parent.mkdir(parents=True, exist_ok=True)
        self.halted.write_text(f"{now_iso()} {reason}\n", encoding="utf-8")
        append_event(self.ledger, {"event": HALT_SET_EVENT, "by": str(by)[:100],
                                   "reason": str(reason)[:2000],
                                   "already_halted": already,
                                   "path": str(self.halted)})

    def clear_halted(self, *, by: str) -> bool:
        """Lift the freeze with a record of who lifted it. True if it was set.

        The guardian never calls this: clearing a quarantine is a human act,
        and the flap alert tells that human to delete the flag by hand, which
        leaves no trace at all. The flag this class owns therefore has to be
        liftable *with* a record from this same surface, or the only object
        that can set the freeze is not the object that can end it on the
        ledger. `by` is required for that reason — an anonymous clear is the
        gap, not an acceptable default.
        """
        try:
            self.halted.unlink()
        except FileNotFoundError:
            return False
        append_event(self.ledger, {"event": HALT_CLEAR_EVENT, "by": str(by)[:100],
                                   "path": str(self.halted)})
        return True

    def deny(self, commit: str, tree_hash: str | None = None) -> None:
        """Record a reverted change by SHA *and* by content.

        The SHA alone was never going to catch anything: a round that is
        re-cut produces a new SHA for identical content and walks straight
        past the denylist. The tree hash of the paths the promotion touched is
        the half that actually implements "do not re-land this change".
        """
        d = read_json(self.denied) or {"commits": [], "trees": []}
        if commit and commit not in d["commits"]:
            d["commits"].append(commit)
        if tree_hash and tree_hash not in d.setdefault("trees", []):
            d["trees"].append(tree_hash)
        write_json_atomic(self.denied, d)

    def recent_rollbacks(self, window_seconds: float) -> int:
        cutoff = time.time() - window_seconds
        return sum(
            1 for ev in read_events(self.ledger, limit=FLAP_SCAN_ROWS)
            if ev.get("event") == "rollback_succeeded" and float(ev.get("ts", 0)) >= cutoff
        )

    def unfinished_rollback(self) -> dict | None:
        """The last rollback_started with no terminal record after it.

        Used on startup to resume a rollback the guardian died in the middle
        of — the intent record is written before anything is touched precisely
        so this is recoverable.
        """
        started = None
        for ev in read_events(self.ledger):
            e = ev.get("event")
            if e == "rollback_started":
                started = ev
            elif e in ("rollback_succeeded", "rollback_failed"):
                started = None
        return started


def _is_sha(value) -> bool:
    return isinstance(value, str) and len(value) == 40 and all(
        c in "0123456789abcdef" for c in value.lower()
    )
