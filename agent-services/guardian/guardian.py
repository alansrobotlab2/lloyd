#!/usr/bin/env python3
"""Lloyd self-modification guardian.

Watches the backend and the MCP aggregator and, when a promoted commit breaks
them, restores the last known good tree and restarts the stack. Runs as a
systemd --user unit rather than a supervisord program, for three reasons:

  * `agent-supervisord.service` sets `KillMode=control-group`, so every
    supervisord child dies when that unit restarts or supervisord crashes —
    exactly the scenario a watchdog exists for.
  * Its remediation set includes "restart supervisord". A child cannot restart
    its own supervisor and survive.
  * supervisord parks a program in FATAL after `startretries` and never
    un-parks it. systemd `Restart=always` with `StartLimitIntervalSec=0` never
    gives up. A watchdog that can permanently give up is not a watchdog.

Stdlib only, run from `/usr/bin/python3` (not the venv), from a **pinned
snapshot** outside the repo — so a `uv pip install` that wrecks the venv, or a
SyntaxError Lloyd writes into this file, cannot stop the running guardian.
See `agent-services/bin/guardian-stage.sh`.

Three invariants the code below enforces and the tests assert:

  1. **`HEAD == last_known_good` ⇒ never roll back.** Everything on fire with
     nothing promoted is infrastructure, not a bad change. Rewriting history
     there would destroy a working tree.
  2. **supervisord unreachable is never a code trigger.** It restarts the unit.
  3. **LKG only advances here**, after a promotion survives its full window.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import detect            # noqa: E402
import gstate            # noqa: E402
import logtail           # noqa: E402
import notify as notify_mod  # noqa: E402
import policy            # noqa: E402
import poolwatch         # noqa: E402
import probes            # noqa: E402
import rollback as rb    # noqa: E402
import speak             # noqa: E402
import vaultwatch        # noqa: E402
import datawatch         # noqa: E402
import memwatch          # noqa: E402
import tmpwatch          # noqa: E402
import voiceloss          # noqa: E402
import windowwatch       # noqa: E402
from supervisor import SupervisorClient, SupervisordUnreachable  # noqa: E402


#: The head of the reason `evaluate_data_damage` gives when the KG store could
#: not be counted, and the prefix the tick call site matches on to decide that
#: the verdict has to reach the journal even though nothing was damaged. One
#: constant on both sides: the guard and its reader cannot drift apart, which is
#: the same rule that took the path out of `policy.KG_DB` (#1525).
KG_UNREADABLE_MARK = "knowledge graph UNREADABLE"

#: The actor each tripwire puts on the pause it takes (#2846). `pause_journal`'s
#: `actor` column answers "who held the fleet", and since `3b438c45`/`62404b6d` it
#: answers it as `unattributed` for every guardian trip, because the one helper
#: both trips share sent no name. Each trip names ITSELF and the helper takes the
#: name as a required argument: a data-root halt journalled under a vault name
#: would be an invented attribution, which is worse than the empty one. Neither
#: name is paired with a `holder_kind` — see `_pause_workers`.
VAULT_TRIP_ACTOR = "guardian-vault-trip"
#: The data-root tripwire's own name, for the same reason and with the same
#: no-`holder_kind` rule. The two strings must stay distinguishable to a reader of
#: one journal row, which is why neither contains the other's subject.
DATA_TRIP_ACTOR = "guardian-data-trip"

# ── the two latch-backed alert titles (#3019) ──────────────────────────────
# Each is spelled ONCE and named by both the tick that raises it, the tick that
# retracts it, and `reconcile_stranded_alert` below, which has to recognise the
# title out of ALERT.md's H1 without having raised it. They were string literals at
# four call sites until this: the reconciliation is exactly the site where a second
# copy of a title would silently stop sealing anything, because a drifted string
# looks like "no guard owns this incident" and is silently left alone. The third
# member of the set needs no constant here — `tmpwatch.ALERT_TITLE` already is one.
SUPERVISOR_ALERT_TITLE = "supervisord was unreachable"
SERVICE_DOWN_ALERT_TITLE = "Service down, but no promotion to revert"

# ── the two tripwire alert titles (#3106) ──────────────────────────────────
# The same rule for the same reason, and these two are the incident that proves
# it. Each was spelled exactly once in the tracked tree — inside its own emitting
# `self.alert(...)` call, at no other line — so the one process that CAN measure
# their recovery (`vaultwatch` / `datawatch`: the trip marker absent and the
# watch's own baseline evaluating clean) had no title to hand `notifier.resolve`,
# and neither watch named the notifier at all. The consequence was inverted
# rather than merely missing: the two families whose alert body orders a human to
# restore a tree into a side directory and swap it in with the stack stopped were
# exactly the two that could never be retracted, while the runtime-data family —
# whose remedy is moving one stray file — has been retracted dozens of times.
# A drifted string here reads as "no guard owns this incident" and is silently
# left alone, which is #3019's sentence about the pair above, and the reason
# `clear()` on either watch is not enough: it unlinks the marker, re-baselines
# and persists without touching the notifier, so clearing the incident and
# closing the alarm are two operations only `resolve` performs.
VAULT_TRIP_ALERT_TITLE = "Vault mass deletion — sync stopped"
DATA_TRIP_ALERT_TITLE = "Lloyd data root damaged — promotions halted"
#: Coalesced, and with a measured clear condition — both of them #3882, both of
#: them reversing #3132's reading of #3106 ("a measured clear condition to the two
#: critical tripwires, and only those two", which #3132 took to mean a snapshot
#: alarm crossing back to fresh closes nothing). The page refuted that: three
#: uncleared sections of this title stood in `memory/2026-11-04.md` at filing, each
#: still ordering a restore. `_vault_snapshot_stream` carries the two causes.
VAULT_SNAPSHOT_ALERT_TITLE = "Vault snapshots are not arriving"

#: #4360: the counter for the window the data rail above creates. `check_data` does not
#: raise `Data snapshots are not arriving` while the data tripwire stands, on the design
#: assumption that the critical trip page starts a repair inside the
#: `policy.SNAPSHOT_MAX_AGE_SECONDS` the store may go without a copy. Measured 2026-11-19:
#: a trip paged at 01:01Z and still stood at 13:16Z, so for roughly nine of those hours the
#: second protection layer was down past its own bound with nothing saying so — the age
#: alarm was railed, the trip's page had aged at the first minute, and `tripped_at` had no
#: reader anywhere in tracked code. This title is that missing reader. Deliberately a title
#: of its own rather than a second copy of the age alarm: `tests/test_data_home.py` pins the
#: rail precisely because a second page for one refusal is how an alert gets ignored, and a
#: distinct title is what lets `Guardian.alert`'s same-title suppression and
#: `Notifier.resolve` tell the two claims apart.
DATA_TRIP_SNAPSHOT_AGE_TITLE = "Data snapshot layer down while the data tripwire stands"


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [guardian] {msg}", flush=True)


def sd_notify(message: str) -> None:
    """Ping systemd's watchdog. Catches a *hung* guardian, not just a dead one."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(message.encode())
    except OSError:
        pass


def rollback_title(current: dict | None, bad: str | None, expected: str) -> str:
    """The rollback alert's headline — what was reverted, in words.

    The promoter writes the item's name onto `current.json` as `title` when it
    lands, because this process is stdlib-only and cannot look it up. Read
    aloud, "Rolled back 1a2b3c4d to 5e6f7a8b" is sixteen letters of noise; the
    hashes stay in the body and the ledger. A record without a title (a
    landing from before the field existed, or a hand-driven round with no
    item) falls back to the hashes rather than to the round id.
    """
    title = str((current or {}).get("title") or "").strip()
    if title:
        return f"Rolled back: {title}"
    return f"Rolled back {(bad or '?')[:8]} → {expected[:8]}"


#: The runtime-data stray alert's title, and therefore the daily-note section
#: heading its incident is coalesced under. One constant because the check that
#: raises it and the check that clears it must agree on the string byte for byte —
#: `notify.resolve()` matches headings literally, and a retitled alarm whose
#: retraction still says the old words leaves the stale instructions standing as the
#: only readable record of the incident (#1536).
#:
#: This wording is reserved for a check that found something in the CODE TREE, and it is
#: not renamed (#3124). Both halves of the coalesced incident used to share it, so every
#: heading a previous guardian wrote — for a stray or for a data-root shadow — is this
#: string, and retracting an open section needs exactly these bytes. Renaming it would
#: strand the sections it is the only record of, which is #1536's failure standing in the
#: daily note as a standing instruction; keeping it is free, because a stray really IS a
#: runtime file written into the tree.
RUNTIME_DATA_ALERT_TITLE = "Runtime data is being written into the code tree"

#: The same hourly check's title when the DATA root is all it found (#3124), and the
#: reason it exists. `datawatch.data_root_shadows` reports a regular file at 0 bytes,
#: untouched for `INERT_MIN_AGE_SECONDS`, with no `-wal`/`-shm` beside it, whose name a
#: populated store deeper under the same root answers with bytes. #3109's residue was a
#: wrong-cwd `sqlite3` (it creates the file on connect), #4244's a test's scratch root, so the
#: shared title above was asserting two things this finding never measured: that the file
#: is in the code tree, and that something is writing it. On 2026-10-21 it toasted hourly
#: from 06:49 to 10:49 PT over four files all dated Oct 1-19 and every path under
#: `/home/alansrobotlab/lloyd-data`, and the operator read the heading as a live writer in
#: `~/lloyd` and went looking for one. The wording below is the measurement and nothing
#: past it: it may say the file is empty and that a populated store of that name exists,
#: and may not name who made it or where the empty one sits relative to the repo — the
#: same rule `_WRITER_CLAIM` states for the stray alert's cause sentence (#2057).
#: AMENDED by #3481. The old words were "A 0-byte database under the data root is shadowing
#: a populated store", and the check that raised it could only ever find a 0-byte one. Once
#: the predicate measures rows, a finding may be the 81,920-byte `kg.sqlite` the live root
#: carries — provisioned with the shipped schema, one `meta` row, and nothing a reader would
#: call content — and a heading asserting 0 bytes about it is false at the moment it prints.
#: #3124's rule is that the heading is the condition, and a condition-dependent heading is
#: only allowed to depend on what the check actually measured.
RUNTIME_DATA_SHADOW_ALERT_TITLE = (
    "Content-empty databases under the data root are shadowing Lloyd's populated stores")

#: The heading the one above replaced, retired by #3481 and kept reachable for the whole
#: life of any note that was opened under it (#3124's rule, stated on the tuple below).
RUNTIME_DATA_SHADOW_ALERT_TITLES_RETIRED = (
    "A 0-byte database under the data root is shadowing a populated store",
)



#: Every heading this one incident could have been opened under, and the complete set an
#: all-clear has to walk (#3124). `Notifier.resolve` is title-scoped and matches the
#: heading literally, so a clearance carrying one string retracts one heading and leaves
#: every other still claiming `_(still open on the next check)_`: the retired heading a
#: pre-#3124 shadows-only section carries is `RUNTIME_DATA_ALERT_TITLE` byte for byte,
#: which is why the set names both constants rather than the current condition's title
#: alone. `resolve` writes nothing when no section of its title is open, so walking the
#: set on an already-clear note is silent and the hourly idempotence contract holds.
#: A future retitle adds its retired string to `RUNTIME_DATA_SHADOW_ALERT_TITLES_RETIRED`
#: below; deleting the live entry from it is what orphans a section, and
#: `tests/test_guardian_alert_retraction.py` holds the code-tree wording as its OWN
#: literal so a rename cannot quietly drop a heading that is still standing somewhere.
#:
#: One `alert` call per check is unchanged (`_runtime_data_incident`), and the title is
#: chosen there in this one place: `Guardian.alert` suppresses a same-title repeat inside
#: `ALERT_REPEAT_SECONDS` keyed on the title, so a condition-dependent title means a
#: condition that flips between hourly checks is two titles and two toasts where one
#: coalesced call used to give one — which is why the flip is only allowed between checks,
#: never within one.
RUNTIME_DATA_ALERT_TITLES = (RUNTIME_DATA_ALERT_TITLE,
                             RUNTIME_DATA_SHADOW_ALERT_TITLE,
                             *RUNTIME_DATA_SHADOW_ALERT_TITLES_RETIRED)

#: The third condition reported by the same hourly leg, and deliberately NOT in the tuple
#: above (#3210). That tuple exists because #3124 found ONE heading's retraction sealing
#: the other's section, which is a hazard born of the two conditions sharing a title; the
#: arrivals leg has a title of its own, so the fix for that hazard is precisely not to
#: share it. An arrivals all-clear that resolved the shadow heading would close a live
#: "0-byte shadow of a real store" section on the strength of a root with no NEW names —
#: and the shadow pair at the live root's top level is by definition NOT new, which is the
#: whole reason this leg had to be added beside that one rather than inside it.
RUNTIME_DATA_ARRIVALS_ALERT_TITLE = "A new name appeared at the data root's top level"

#: What `notify.py` allows a heading to be on the board: `_backlog_task` names the item
#: `f"[guardian] {title}"[:120]` (notify.py:1152, and the same expression in the body at
#: :1183). A heading over 109 chars is sliced there, silently and mid-word, and two
#: different name sets can then collide on the TRUNCATED name — which is the exact
#: collapse #3424 exists to remove, reintroduced by its own fix. So the arrivals heading
#: is BUILT to fit and never sliced into shape.
ARRIVALS_BOARD_NAME_CAP = 120
ARRIVALS_BOARD_NAME_PREFIX = "[guardian] "

#: Hex characters of the set digest that BOTH compact shapes of `arrivals_alert_title`
#: carry — shape 2's `first (+N more) [digest]` and shape 3's `N new name(s) [digest]`.
#: Chosen to leave the count form room: the tail is `2 new name(s) [12 hex]` = 28 characters
#: against the 59 the cap leaves, so the digest can never be what pushes a heading over
#: the cap. It is in shape 2 as well as shape 3 because the shape that only names the first
#: name and a count is not a function of the set: the review rung of round
#: SM_20261102_223914 produced ['false', 'workers-board-steward-extract.db',
#: 'workers-board-steward-export.db'] and ['false', 'research-board-steward-export.db',
#: 'research-board-steward-wal.db'], which share their sorted-first name and their size, fit
#: shape 2's budget at 15 of its 59 characters, and both posted
#: `…: false (+2 more)` under the digest-less form — one heading, one suppressed decision,
#: inside the very shape built to stop that.
#: 48 bits is not a proof of distinctness — it is the point past which a collision needs
#: 2**24 distinct arrivals to be merely likely, against the ~21 names this root has ever
#: reported in total, and it is what makes the fallback per-SET rather than per-COUNT.
ARRIVALS_TITLE_DIGEST_CHARS = 12


def arrivals_alert_title(names) -> str:
    """The arrivals heading for one pass, carrying the names that pass found (#3424).

    The heading IS the incident's identity on every surface at once: the daily-note
    section, ALERT.md's one slot, and — via `f"[guardian] {title}"` — the board item's
    `name`, which `_open_duplicate_on_board` compares for exact equality before filing.
    One constant therefore made every arrivals report the same incident: `#3227` filed
    for `research.db-wal`/`-shm` at 05:05 on 2026-10-24 and `#3231` for
    `failure-ledger.db-wal`/`-shm` at 06:05 under byte-identical names, and the second
    one reached the board only because the first had been closed at 05:22. One open
    draft is one suppressed decision, and the two decisions are not the same decision.

    Three shapes, longest first, chosen by the budget the board cap leaves after the
    prefix and the `": "` — never by slicing:

    1. `{heading}: false, sqlite3` — every name, sorted, while they fit.
    2. `{heading}: workers-board-steward-extract.db (+3 more) [9baf1c2d4e5f]` — the first
       sorted name, the count, and the same set digest shape 3 carries, when the full list
       does not fit. The FIRST name is a real name a reader can `ls`, the count says how many
       more, and the omitted ones are all in the body and the evidence, which carry every
       finding. The digest is not decoration there: without it this shape keys on one name
       and a size, so two sets sharing their sorted-first name and their count — the review
       rung's `['false', 'workers-board-steward-extract.db', 'workers-board-steward-export.db']`
       and `['false', 'research-board-steward-export.db', 'research-board-steward-wal.db']`,
       both at 15 of the 59 characters shape 2 has room for — posted one heading and silenced
       second arrival behind the first's open draft. Pinned by
       `test_two_sets_sharing_their_first_name_and_count_never_share_shape_two`.
    3. `{heading}: 4 new name(s) [9baf1c2d4e5f]` — when even shape 2 does not fit, which
       a name over the budget (a data root will accept one) makes reachable. The count is
       the form this leg's own `reason` already uses; the bracketed digest is the sorted
       set's sha256 prefix, and it is what makes the heading a function of the SET. A
       count alone is not: two sets that share their alphabetically-first name and their
       size (['aaa.db', 'zzz.db'] and ['aaa.db', 'qqq.db']) share the count too, so a
       count-only fallback posted ONE heading for two different incidents and silenced
       the second behind the first's open draft — the exact collapse this change removes,
       reintroduced by the one branch of its own fix that only an over-long name reaches.

    Shape 2 and shape 3 are why no name is ever cut mid-word: a truncated
    `workers-board-stewa…` is a string that looks like a name, is not one, and would collide
    with any other name sharing its prefix — the failure mode this whole change is about. The
    sort is what makes an identical re-fire of the SAME name set produce the SAME heading,
    which is what keeps the board's exact-name dedup suppressing it (#2080's rule,
    untouched), and it is applied to the digest too, so one set makes one string however the
    scan happened to notice it. Both compact shapes therefore carry the digest, and so each
    is a function of the WHOLE set: shape 2 alone keyed on a sorted-first name and a count,
    which the review rung of the previous round showed collapsing two real decisions into one
    heading. What remains is the 48-bit digest in `ARRIVALS_TITLE_DIGEST_CHARS`, and only for
    a set that overflows shape 1: two SETS must share a digest to share a posted name, and one
    SET never does — it always rebuilds the same sorted list. Shape 1's exactness is pinned
    structurally against notify's real slice by
    `test_two_arrivals_with_different_names_file_two_items_while_the_first_stays_open`, which
    fails if a third shape is ever added that can name every name yet collide.
    """
    found = sorted({str(n) for n in names if str(n)})
    room = (ARRIVALS_BOARD_NAME_CAP - len(ARRIVALS_BOARD_NAME_PREFIX)
            - len(RUNTIME_DATA_ARRIVALS_ALERT_TITLE) - 2)               # len(": ")
    if not found:
        return RUNTIME_DATA_ARRIVALS_ALERT_TITLE
    full = ", ".join(found)
    if len(full) <= room:
        return f"{RUNTIME_DATA_ARRIVALS_ALERT_TITLE}: {full}"
    digest = hashlib.sha256("\0".join(found).encode()).hexdigest()[
        :ARRIVALS_TITLE_DIGEST_CHARS]
    if len(found) > 1:
        short = f"{found[0]} (+{len(found) - 1} more) [{digest}]"
        if len(short) <= room:
            return f"{RUNTIME_DATA_ARRIVALS_ALERT_TITLE}: {short}"
    return (f"{RUNTIME_DATA_ARRIVALS_ALERT_TITLE}: {len(found)} new name(s) "
            f"[{digest}]")

#: The one cause sentence the stray alert may print, and the only reading of its
#: own numbers that earns it: a stray `mtime` inside the window between this
#: check and the previous one. Before #2057 this sentence sat in a constant body
#: printed next to a 0-byte stub whose mtime predated the window, so the alert
#: asserted a mechanism it had not measured — and the file it wrote is read as
#: fact by the next session (`~/.local/state/lloyd-guardian/ALERT.md`).
_WRITER_CLAIM = ("something on this box still resolves a data path off the code "
                 "instead of app.paths.DATA_ROOT")


def _stamp(ts: float) -> str:
    """Offset-bearing local stamp for a measured time.

    Never naive: a local time with no offset in this body is read as UTC by every
    later reader, and these bytes are read by sessions as well as by people
    (#1912, `notify._alert_file`)."""
    return datetime.fromtimestamp(ts).astimezone().isoformat()


def _measure_strays(tree: str, names) -> list[tuple[str, str, float | None]]:
    """`(name, rendered, mtime)` per named stray, one row per name, in order.

    `lstat`, not `stat`, for two reasons, both of them the "the number, not a
    story about the number" half of #2057 clause 1: `stray_in_tree` reports a path
    on `lexists`, so a dangling symlink is a stray that `stat` would answer
    `ENOENT` for and drop, and a symlink's `st_size` is the length of its target
    path — printed bare, 87 bytes of link reads like 87 bytes of data. So the link
    is named as one and its target is printed.

    One name's failure never decides another's: the row list is always as long as
    `names`, and a path that vanished between the check and this call is printed as
    unmeasurable rather than omitted. `mtime` is `None` exactly when the render says
    `unmeasurable`, which is what keeps the writer claim off an unmeasured path
    (#2057 clause 4)."""
    rows: list[tuple[str, str, float | None]] = []
    for name in names:
        path = os.path.join(tree, name)
        try:
            st = os.lstat(path)
        except OSError as exc:
            rows.append((name, f"unmeasurable (lstat: "
                               f"{exc.strerror or exc.__class__.__name__})", None))
            continue
        link = (f", symlink → {os.readlink(path)}"
                if stat.S_ISLNK(st.st_mode) else "")
        rows.append((name,
                     f"{st.st_size} bytes, mtime {_stamp(st.st_mtime)}{link}",
                     st.st_mtime))
    return rows


def _stray_alert_body(tree: str, names, now: float,
                      prev_check: float | None) -> str:
    """The stray alert's whole body, built from nothing but this check's numbers.

    Three sections, each derived from the same `_measure_strays` rows the check
    took (#2057): the named paths with their measured size and mtime; a cause
    sentence only if a measured mtime falls inside the window this check actually
    observed; and the remedy routing, which refuses to offer a retained runtime
    store for deletion or for the exclusion list. The deletion instruction and the
    `KNOWN_GOOD_TOPLEVEL` offer used to be unconditional text, and for a retained
    store both are wrong: the first orders someone to delete a store, the second
    asks a name-list to close a property the check holds over the open set of the
    tree's top level — the standing 2026-09-20 rule.
    """
    rows = _measure_strays(tree, names)
    window = (f"({_stamp(prev_check)} → {_stamp(now)})"
              if prev_check is not None else None)
    written = [name for name, _, mtime in rows
               if prev_check is not None and mtime is not None
               and prev_check < mtime <= now]
    if written:
        cause = (f"Written inside the window this check observed {window}: "
                 f"{', '.join(written)}. That mtime is this check's own "
                 f"measurement, so the cause it carries is measured: "
                 f"{_WRITER_CLAIM} ({policy.DATA_ROOT}).")
    elif prev_check is None:
        cause = ("This check does not identify a writer: it is the first stray "
                 "check since this guardian started, so no window bounds when "
                 "the mtimes above were written.")
    else:
        cause = (f"This check does not identify a writer: no mtime above falls "
                 f"inside the window it observed {window}, so those bytes say "
                 f"nothing about what is writing now.")

    retained = [n for n in names if n in datawatch.RUNTIME_NAMES]
    free = [n for n in names if n not in datawatch.RUNTIME_NAMES]
    paras = ["These exist inside the tree again:\n"
             + "\n".join(f"  {os.path.join(tree, name)} — {rendered}"
                         for name, rendered, _ in rows),
             cause]
    if free:
        # The widened check (#1541) reports anything at the top of the tree git
        # does not track, so a name here may be tooling or a rebuildable cache
        # rather than a writer; the residual of an open-set check is a human
        # deciding which side of the list it is on, and say so where they read it
        # or the cheapest answer to a new `.mypy_cache` is to switch the check off.
        # Named individually and *only* the non-retained ones: a retained path must
        # never appear in the same breath as either offer (#2057 clause 3).
        paras.append(f"Not on the watch list: {', '.join(free)}. If it is tooling "
                     "or a rebuildable cache and not a writer, it belongs in "
                     "KNOWN_GOOD_TOPLEVEL in agent-services/guardian/datawatch.py "
                     "— adding its name there is what stops this alert; deleting "
                     "the directory is not.")
    if retained:
        paras.append(f"Retained ({', '.join(retained)}): already on this check's "
                     "own watch list (`RUNTIME_NAMES`, "
                     "agent-services/guardian/datawatch.py), so neither response "
                     "applies to it: it is not offered for deletion, and it is "
                     "not offered for the exclusion list either — no name-list "
                     "closes a check that enumerates the tree's top level, which "
                     "is an open set. The size and mtime above are where a hunt "
                     "for the writer starts.")
    return "\n\n".join(paras)


def _shadow_alert_body(data_root: str, shadows, now: float) -> str:
    """The daily-note body for a 0-byte database shadowing a populated store (#3109).

    A second root for the same coalesced title as the code-tree stray alert, and one
    paragraph, deliberately. `Notifier._vault_note` appends under `## Self-mod guardian:
    {title}` and seals with the NEXT `## `, so a body carrying a heading of its own is a
    body whose tail silently does not reach the note — the shape clause 2 of #2061 exists
    to catch — and `resolve` is title-scoped, so one heading is also what lets the
    clearance retract the whole incident. Everything else here is a bullet.

    Both halves of every pair are named because the hazard is the PAIR, not the file: the
    empty one answers a count with 0 instead of failing, and the reader needs the store to
    trust named with the bytes it holds to tell a store from a stand-in. The root that was
    measured is named too — a reader chasing a stale section has to be able to tell which
    root it was measured against, which is #1536's second finding.

    Deletion is the reader's, never the guardian's. `datawatch.quarantine_inert` MOVES
    code-tree residue into the quarantine directory; these files sit in the DATA root,
    where the item's own reasoning says a removal reads as data loss and needs an owner,
    so the wording asks a person and the raise carries `needs_human=True`. Whether that
    stays report-only is a ruling no round makes (owed on #3109).
    """
    paras = [
        f"A content-empty database inside {data_root} has the same name as a populated "
        f"database elsewhere under that same root ({len(shadows)} such "
        f"file{'s' if len(shadows) != 1 else ''}, checked "
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))}). An empty database is a "
        "valid SQLite database, so opening one answers a count with 0 instead of failing: "
        "a probe that resolves to the empty file reports an empty store while the real one is "
        "populated. Emptiness is measured as rows, not bytes — the file can hold a full "
        "schema and every page of it, and a byte size is not a statement about its "
        "content (#3481). This check moves and deletes NOTHING — a file under the data "
        "root is a person's call, and this alert is the whole action.",
        "",
        "Each empty file, with the bytes and the rows it was measured at, beside the "
        "populated store to trust under the same name:",
    ]
    for f in shadows:
        # #3481 clause 4: bytes are how big the file is, rows are whether it holds
        # anything, and only the second is the reason the finding exists. `(0 bytes)` used
        # to be true of every finding here because the predicate could only find 0-byte
        # files; naming an 81,920-byte provisioned database with those words is a sentence
        # a person would act on. The `get` defaults are for a finding carried over from an
        # older ledger, not for `data_root_shadows`, which sets all three fields — and
        # `data_rows == 0` is what makes the finding, so the value is pinned against the
        # measured ones by `test_an_80_kib_schema_only_copy_of_the_declared_store_is_a_shadow`.
        # The plural is as much a fact as the number: a one-data-table store printed
        # "0 rows in 1 tables", which is the shape a single-table shadow really has, and an
        # alert whose own numbers are ungrammatical is one a reader discounts. Same pattern
        # as the file count in the paragraph above.
        rows = f.get("data_rows", 0)
        tables = f.get("data_tables") or 0
        empties = f"{rows} row{'s' if rows != 1 else ''}"
        if tables:
            empties += f" in {tables} table{'s' if tables != 1 else ''}"
        line = (f"- empty `{f['shadow']}` ({f.get('shadow_size', 0):,} bytes, {empties}) "
                f"— trust `{f['trusted']}` ({f['trusted_size']:,} bytes)")
        if f.get("declared"):
            line += (" — the store `app/data_root.py` declares for that name through its "
                     "*_DB_RELATIVE constant")
        paras.append(line)
    # #3481: the check names files that DO print tables, so the step asks the question the
    # finding was measured on — rows, not the table list. #3577 took the command line out:
    # every store this leg meets is WAL-mode, and any open but the immutable one re-stamps
    # its `-shm` index, the evidence `datawatch.py:647-653` reasons from (#3559, #3481).
    paras.append(
        "Before removing one, confirm the rows, not the table list: open the file with the query"
        " `mode=ro&immutable=1` — what `datawatch._read_open` picks when its `-wal` holds no"
        " bytes, because it takes no lock and writes nothing — and `select count(*) from <table>`"
        " must answer 0 for every data table (`meta`'s lone `schema_version` row is creation, not"
        " content). No other open, and no shell step either: any other one re-stamps the store's"
        " `-shm` index, which is the writer evidence this check reasons from (#3559). If the"
        " `-wal` holds bytes an immutable read calls a populated store empty — treat the file as"
        " live and do not verify it by hand. Nothing here says what made the file: this check"
        " measures bytes, rows and paths, and #3124's rule is that it may not name a writer.")
    return "\n\n".join(paras)


class Guardian:
    # Defaults for the three fields #2221 added, declared on the CLASS and not only in
    # `__init__`, because two tests in `test_guardian_rollback.py` build a Guardian with
    # `Guardian.__new__` and assign the subset of attributes their scenario needs — the
    # same reason `_PERSISTED_STATES` below is a class attribute. Declaring them here is
    # the difference between a partial object that answers "nothing is open" and one that
    # raises AttributeError inside `tick()`, which would read as a guardian crash rather
    # than as a test that never set the field. `_down_programs` is a FROZEN set for that
    # reason and every write replaces it with a fresh `set` rather than mutating in place:
    # a mutable class-level default would be shared by every instance in the process.
    _down_programs: frozenset = frozenset()
    _sup_unreachable_open = False
    liveness_fail_streak = 0

    def __init__(self, args):
        self.repo = args.repo
        self.state = gstate.AutomodState(Path(args.state))
        self.gdir = Path(args.guardian_state)
        self.gdir.mkdir(parents=True, exist_ok=True)
        self.sup = SupervisorClient(args.supervisor_sock,
                                    timeout=policy.SUPERVISOR_RPC_TIMEOUT)
        self.backend_url = args.backend_url
        self.mcp_url = args.mcp_url
        self.programs = tuple(p for p in args.programs.split(",") if p)
        self.interval = args.interval
        self.notifier = notify_mod.Notifier(
            ledger=self.state.ledger, state_dir=self.gdir,
            vault_root=policy.VAULT_ROOT,
            backend_url=args.backend_url.rsplit("/health", 1)[0],
            external=not getattr(args, "no_external_alerts", False),
            voice_window=policy.VOICE_REPEAT_SECONDS,
        )
        self._alert_seen: dict[str, float] = {}
        self.cursor = logtail.LogCursor(self.gdir / "logcursors.json")
        self.vault = vaultwatch.VaultWatch(policy.VAULT_ROOT, self.gdir)
        self.data = datawatch.DataWatch(policy.DATA_ROOT, self.gdir)
        self._strays_checked_at = 0.0
        # When the stray check last ran, which is the only window the stray alert
        # is allowed to cite as evidence of a live writer. `None` until it has run
        # twice, and the alert says "first check" rather than guessing (#2057).
        self._strays_prev_check_at: float | None = None
        self._snapshots_checked_at = 0.0
        # The vault's own half of the same reading (#3132): the data root's stamp
        # and the vault's backup repo are two different mechanisms on two different
        # schedules, so they get two counters and neither can silence the other.
        self._vault_snapshots_checked_at = 0.0
        # Per tripwire title: whether the last tick already journalled that its clear
        # condition did NOT hold. A quiet one-way dict, never an open/closed latch —
        # the verdict comes from `tripwire_is_clear` on every tick, and this only
        # decides whether to say it twice (#3106). `_retract_tripwire_alert` also
        # tolerates it missing, because several test homes build a Guardian with
        # `__new__` and set only the fields they use.
        self._tripwire_still_open: dict[str, bool] = {}
        self.mem = memwatch.MemWatch(self.gdir, memwatch.unit_cgroup(policy.SUPERVISORD_UNIT))
        self.tmp = tmpwatch.TmpWatch()
        # The weekly-window watchdog (#4695): the latch is an attribute because the
        # retraction must be able to tell "cleared" from "never went stale", and the
        # interval stamp is read through `getattr` below so a test home built with `__new__`
        # and only the fields it uses still gets a first reading instead of an
        # AttributeError swallowed by the try.
        self._window_stale_open = False
        self._window_stale_checked_at = 0.0
        self._window_stale_read = ""
        # Every alarm the worker fleet has lives inside `WorkerPool._scheduler_loop`
        # (#1682), so the one that notices those alarms being switched off cannot
        # live there too. Same backend, same state dir, this process: no new
        # service, no new endpoint, no new config key. Built once per guardian
        # process, which is what makes its grace streak mean "consecutive ticks".
        self.pool = poolwatch.PoolWatch(
            self.gdir, base_url=self.backend_url.rsplit("/health", 1)[0])
        # A spoken alert that never reached the speakers leaves `voice-loss.md`
        # (#1806), and for two days nothing read it — an artefact in the state dir
        # where an alarm should have been (#1904). Same backend, same state dir,
        # this process, and deliberately NOT the child that failed: the route this
        # posts to is `[program:lloyd-backend]`, which shares `agent-supervisord`
        # with the TTS server that just refused, so a post from inside that child
        # would die with the sound. This unit outlives that outage.
        self.voiceloss = voiceloss.VoiceLossEscalator(
            self.gdir, base_url=self.backend_url.rsplit("/health", 1)[0])

        self.tick_n = 0
        self._tick_events: list[dict] = []
        self._tick_overflow = False
        self.probe_fail: dict[str, int] = {p: 0 for p in self.programs}
        self.probe_timeout: dict[str, int] = {p: 0 for p in self.programs}
        self.probe_http: dict[str, int] = {p: 0 for p in self.programs}
        self.mcp_fatal_streak = 0
        self.start_history: dict[str, list[float]] = {p: [] for p in self.programs}
        self.sup_down_streak = 0
        # #2221. Which programs the CURRENT round of `Service down, but no promotion to
        # revert` has been journalled for, so the retraction on the first healthy tick can
        # NAME them. The daily-note section is coalesced — one section per incident — but a
        # section is opened by the incident's first tick and a later tick of the same
        # incident may find a second program gone, so the set accumulates rather than
        # holding the first name. Emptied by the retraction, which is what makes the second
        # healthy tick write nothing. Held in the process rather than read back out of the
        # note deliberately: a guardian restart mid-incident loses the names, and `resolve`
        # then reports "no open section" for a section it could seal only by inventing a
        # program — the honest failure.
        self._down_programs: set[str] = set()
        # Whether `supervisord was unreachable` has a section open. A boolean, not a set:
        # this family's recovery condition is one fact (the supervisor answered), and the
        # streak cannot serve — `sup_down_streak` is zeroed by the alerting tick, so the
        # tick that would resolve has no memory of the outage.
        self._sup_unreachable_open = False
        # #2221 clause 4: how many consecutive ticks the liveness read has come back
        # down. `FATAL` is a state supervisord PERSISTS across a restart of itself, so the
        # word in an alert body says nothing about when the process stopped; the streak is
        # the only age this loop can state without reading a clock into the note, and it is
        # the age that distinguishes "down since the last tick" from "has been FATAL on the
        # supervisor's say-so for two days".
        self.liveness_fail_streak = 0
        self.quiet_until = 0.0
        self.started_ts = time.time()
        self.last_selftest = 0.0
        self.selftest_ok: bool | None = None
        self._selftest_alerted = 0.0
        self.chronic: set[str] = set()
        self._chronic_built_ts = 0.0
        self.last_alert = ""

    def _beat(self) -> None:
        """Ping systemd's watchdog from inside a long-running step.

        `WATCHDOG=1` is otherwise sent once per loop iteration, and a rollback
        is one iteration: two blocking stops (stopwaitsecs=15 each), a writer
        drain, and up to 90s waiting for the backend to come back. That is
        comfortably past the unit's WatchdogSec=90, so systemd killed the
        guardian partway through the rescue, restarted it, and the resume path
        began the same rollback again — a loop that can never reach BROKEN, in
        precisely the case BROKEN exists to report. The beat stays tied to
        real progress rather than a background thread, so a genuinely *hung*
        guardian is still caught.
        """
        sd_notify("WATCHDOG=1")

    # ── heartbeat ──────────────────────────────────────────────────────
    def heartbeat(self, state: str, extra: dict | None = None) -> None:
        payload = {
            "ts": time.time(), "state": state, "tick": self.tick_n,
            "selftest": self.selftest_ok, "pid": os.getpid(),
            "lkg": (self.state.lkg() or {}).get("commit"),
            "head": rb.head_commit(self.repo),
            "last_alert": self.last_alert,
        }
        if extra:
            payload.update(extra)
        try:
            gstate.write_json_atomic(self.gdir / policy.HEARTBEAT_NAME, payload)
        except Exception:
            pass

    # ── probing ────────────────────────────────────────────────────────
    def _url_for(self, program: str) -> str | None:
        """The endpoint that says whether this program is SERVING, not started.

        The synthesiser (`policy.TTS_PROGRAM`) gets one for two reasons #2256 turns on.
        State cannot be its health signal: the process is RUNNING for minutes before its
        port answers anything at all (`policy.BOOT_GRACE`), so "the supervisor says it is up" and
        "the box can speak" are different claims about it — and a recovery has to be
        confirmed by the second, not the first, which is `#1816`'s rule applied to a new
        program. It is also what lets the tick see a port that stopped answering while
        supervisord had nothing to complain about. The `status` word that counts as
        healthy is per-endpoint — see `probes.ok_statuses_for`.
        """
        if program.endswith("lloyd-backend"):
            return self.backend_url
        if program.endswith("lloyd-mcp"):
            return self.mcp_url
        if program == policy.TTS_PROGRAM:
            return policy.TTS_HEALTH_URL
        return None

    def collect(self) -> dict:
        """One immutable snapshot per tick."""
        snap: dict = {"now": time.time(), "supervisord": "ok", "procs": {}, "probes": {}}
        try:
            snap["procs"] = self.sup.all_process_info()
        except SupervisordUnreachable as exc:
            snap["supervisord"] = "unreachable"
            snap["supervisord_error"] = str(exc)[:200]
            snap["backend_health"] = self._backend_health(snap)
            return snap

        for program in self.programs:
            info = snap["procs"].get(program)
            if info:
                start = float(info.get("start") or 0)
                hist = self.start_history.setdefault(program, [])
                if start and (not hist or hist[-1] != start):
                    hist.append(start)
                    del hist[:-10]
            url = self._url_for(program)
            if url:
                snap["probes"][program] = probes.probe(url, policy.PROBE_TIMEOUT_SECONDS)
        snap["backend_health"] = self._backend_health(snap)
        return snap

    def _backend_health(self, snap: dict) -> dict:
        """This tick's verdict for the backend's own `/health`, published for
        whatever downstream has to know whether the backend is answering before it
        concludes anything about what the backend is doing (#1747: a backend that
        is down is not a worker pool that is stopped, and the pool watch that
        cannot tell those apart pages twice per outage).

        Reuses the program probe that already hit this URL rather than asking twice
        a moment apart — the two readings must agree, and `poolwatch` is handed one
        value, not two chances to disagree. Probed directly only when no watched
        program maps to this backend, which is the case a guardian started with
        `--programs` narrowed still has to survive.
        """
        for program, result in snap["probes"].items():
            if result is not None and self._url_for(program) == self.backend_url:
                return result
        return probes.probe(self.backend_url, policy.PROBE_TIMEOUT_SECONDS)

    _PERSISTED_STATES = ("FATAL", "STOPPED", "EXITED", "BACKOFF", "STARTING")
    def _down_program_names(self, reason: str) -> set[str]:
        """Which watched programs a liveness reason string names, as the alert stated them.

        Read off the reason rather than from `detect.process_down` because the reason is
        what the note quotes: `evaluate_liveness` returns the FIRST failure only, so the
        alert body and the retraction must agree on one name per tick, and re-deriving a
        set from the snapshot would let the two disagree. Matching against `self.programs`
        rather than splitting on `":"` is necessary, not tidy: the watched names carry
        colons themselves (`lloyd-mc:lloyd-backend`), so a split yields `lloyd-mc`.

        The consequence of one-name-per-tick is stated plainly: when two programs are down
        and one is earlier in the tuple, only that one is ever named, so the retraction of
        a multi-program incident can name fewer programs than it cleared. That is the alert
        body's limitation, not the retraction's, and a `cleared:` line naming one program of
        two is closer to the truth than the standing instruction that replaces nothing.
        """
        return {name for name in self.programs if reason.startswith(f"{name}: ")}


    def _describe_down(self, reason: str) -> str:
        """Say how long a quoted supervisor state has stood, next to the state itself.

        #2221 clause 2's whole live case is this: `memory/2026-09-29.md` still tells a human
        "lloyd-mc:lloyd-backend: FATAL: can't find command
        '/home/alansrobotlab/lloyd/.venvs/lloyd/bin/python' … this needs a human", while
        `supervisorctl status` has answered `lloyd-mc:lloyd-backend RUNNING` for days and
        the interpreter that file names exists. `FATAL` is what supervisord PERSISTS about a
        process — it is not a probe of the cause, and it says nothing about when the state
        was last true. Streaking the failing liveness reads beside the quote turns the body
        from "the program is FATAL" into "the program has reported FATAL for N consecutive
        reads at a M-second interval", which is a claim a reader can date, and the
        difference between acting on an outage and re-reporting one.

        Only the states that are persisted get the age. `RUNNING` with a failed HTTP probe
        is a live observation made this tick, and dressing that up as a persisted state
        would understate it.
        """
        streak = max(1, self.liveness_fail_streak)
        if any(state in reason for state in self._PERSISTED_STATES):
            return (f"{reason}\n"
                    f"- supervisor state as read on this tick, and it has been read down "
                    f"for {streak} consecutive liveness tick(s) at {self.interval:g}s "
                    f"(a persisted state, not a live probe of its cause)")
        return reason

    def _recoverable_down(self, live_reason: str) -> list:
        """The programs this tick's liveness reason names that the guardian may restart
        itself, rather than report or roll back for.

        Read off the reason with the same helper the retraction uses, because
        `evaluate_liveness` returns the FIRST failure only: the alert body, the retraction
        and this dispatch have to agree on one name per tick, and a second derivation from
        the snapshot is how they would start disagreeing. The one-name-per-tick limit
        `_down_program_names` documents applies here too — a second recoverable program
        down in the same tick waits for the tick after the first one serves again.
        """
        return [p for p in sorted(self._down_program_names(live_reason))
                if p in policy.RECOVERABLE_INFRA]

    def _recover_infra(self, live_reason: str) -> str:
        """Restart the down `RECOVERABLE_INFRA` program(s) and report what happened.

        Two outcomes reach a human. A voice channel that comes back is said out loud as
        `RECOVERED:` — the same shape the code review asked of an unattended recovery as
        everywhere else in this file — and a voice channel that cannot be brought back is
        an error with `needs_human=True`, because at that point the guardian has spent
        its restart budget on the box's only alert route and cannot fix it again.
        """
        out = "recovered"
        for program in self._recoverable_down(live_reason):
            ok, detail = self.recover_service(program, live_reason)
            if ok:
                log(f"{program} recovered: {detail}")
                # One read, then a state derived from it and one cursor write, and the
                # SAME `loss` record feeds both the re-speak and the sentence below.
                # Reading it twice would let the alert body and the utterance disagree
                # about which burst they are describing. `loss_replay_state` is the one
                # predicate that holds the age bound too (#3171): a burst older than
                # `speak.LOSS_REPLAY_MAX_AGE` answers `aged`, so neither branch below
                # fires for it and the body stays the uneventful one.
                loss = speak.read_loss_record(self.gdir) or {}
                state = speak.loss_replay_state(loss, self.gdir)
                resaid = (speak.replay_latest_loss(
                    loss, self.gdir, window=self.notifier.voice_window)
                    if state == speak.REPLAY_OWED else False)
                self.alert("info", f"Recovered: {program}",
                           self._recovery_body(program, live_reason, detail, loss,
                                               state, resaid),
                           coalesce=True)
                # The incident note this alert opened is sealed by the retraction pass at
                # the top of the next tick — which is now reachable, because the program
                # serves again — rather than here, where the seal would have to assume the
                # restart holds.
            else:
                out = "needs_human"
                log(f"{program} NOT recovered: {detail}")
                self.alert("error", f"Voice alert channel cannot be recovered: {program}",
                           self._describe_down(live_reason) +
                           f"\n\nThe guardian restarted {program} and it did not come back: "
                           f"{detail}\n"
                           f"Spoken alerts are not reaching the room, so this message is "
                           f"here rather than out loud. It needs a human — a restart is all "
                           f"this guardian can do to a synthesiser, and it has done it.",
                           needs_human=True, coalesce=True)
        return out

    @staticmethod
    def _recovery_body(program: str, live_reason: str, detail: str,
                       loss: dict, state: str, resaid: bool) -> str:
        """The `Recovered:` alert body (#2264).

        With no loss record this is what every recovery row on this box has said since
        #1904, byte for byte, and `tests/test_guardian_recovery_respeak.py` pins it at
        that: an uneventful restart must not acquire a paragraph about an outage nobody
        had, which is the state this box is in nearly always.

        The number is `occurrences`, the burst's own tally, and NOT `len(loss["said"])`.
        The two differ by design: `_record_loss` keeps only the newest
        `speak.LOSS_TEXT_KEEP` (5) texts while the counter keeps counting, so on
        2026-10-05 a burst of five filled the text list exactly and a burst of six would
        report five texts while six alerts went missing. The sentence's job is the
        second number, and it is the reason the count and the words are read from one
        record by the caller rather than looked up twice.

        The body carries the COUNT rather than the lost words themselves, because
        `utterance_for` truncates the whole spoken text at `max_chars` — 240, from
        `speak.DEFAULTS`; the live `~/.local/state/lloyd-guardian/voice.json` holds no
        `max_chars` key, so that default is this box's cap — before the detached worker
        ever sees it. Quoting one swallowed alert inside a sentence that is then cut
        mid-word would make the recovery alert the second arbitrary truncation applied to
        that record, and a count cannot be truncated into meaning something else.

        Every sentence here is true in every state `loss_replay_state` answers, because
        this is the record a human reads after the room has already heard or not heard the
        re-speak, and the sentence is chosen from the `state` the caller derived rather
        than from the record a second time — the body and the utterance must not disagree:
        `resaid` reports the utterance this call actually dispatched, `REPLAY_SPOKEN`
        credits an earlier recovery with a burst this cursor has spent, and only a burst
        nobody ever said gets "None of them has been said again".

        **`REPLAY_AGED` returns the head alone, as of 2026-10-23 (#3171).** A burst older
        than `speak.LOSS_REPLAY_MAX_AGE` (21600.0 s = `policy.FLAP_WINDOW_SECONDS`, the
        guardian's own restart budget) is not this recovery's outage, so the count
        sentence goes: `"<N> spoken alerts did not reach the speakers while it was down"`
        would attribute a silence from before this downtime to the downtime that just
        ended, which is the false statement the state split exists to prevent. That is
        what the live record was — burst `1791248736.184`, last seen 2026-10-05T18:13:26,
        16.97 days old and still answering `owed` the day #3171 measured it. The losses
        remain facts in `voice-loss.md` and on #1904's escalator; they are simply not news
        to a recovery hours or days later.

        `REPLAY_NONE` is NOT the same case and must not be collapsed into it: a burst of
        `occurrences: 2` whose record names no words is `none`, cannot be re-spoken, and
        still swallows the count sentence as it always has — the box did lose those
        alerts, during this downtime. Age, not speakability, is what drops the sentence.
        """
        head = f"{program} was {live_reason}.\nRestarted; {detail}."
        if state == speak.REPLAY_AGED:
            return head
        try:
            lost = int(loss.get("occurrences") or 0)
        except (TypeError, ValueError):
            lost = 0
        if lost < 1:
            return head
        if resaid:
            again = "The newest has just been said again."
        elif state == speak.REPLAY_SPOKEN:
            again = "The newest was said again on an earlier recovery."
        else:
            again = "None of them has been said again."
        return (f"{head}\n{lost} spoken alert{'s' if lost != 1 else ''} did not reach the "
                f"speakers while it was down. {again}")

    def _recent_recoveries(self, program: str) -> int:
        """Recovery restarts of `program` inside the flap window. The same ledger read
        flap protection uses, counting a different event instead of rollbacks."""
        cutoff = time.time() - policy.FLAP_WINDOW_SECONDS
        return sum(
            1 for ev in gstate.read_events(self.state.ledger, limit=gstate.FLAP_SCAN_ROWS)
            if ev.get("event") == "service_recovery"
            and ev.get("program") == program
            and float(ev.get("ts", 0)) >= cutoff
        )

    def recover_service(self, program: str, reason: str,
                        cfg: dict | None = None) -> tuple[bool, str]:
        """Bring one `RECOVERABLE_INFRA` program back, and confirm it by its endpoint.

        Not `restart_services`: that one stops and starts `RESTART_ORDER`, which is the
        set a rollback moves, and this program is deliberately not in it (see the
        `policy.RECOVERABLE_INFRA` comment). What it does share with that path is the
        rule it ends on — a supervisor state is not health, so a restart counts only
        once `policy.TTS_HEALTH_URL` answers (`supervisor.py`'s docstring says the same about the
        backend). Stop-then-start rather than `restartctl` because a FATAL or a wedged
        RUNNING process answers neither, and the box's own 2026-10-05 lesson is that a
        process supervisord has *stopped* stays stopped until someone owns it.

        Bounded by the same numbers flap protection gives the backend: 
        `FLAP_HALT_AFTER` restarts inside `FLAP_WINDOW_SECONDS`, and past that this
        returns False with a reason that names the budget, so the loop never turns a
        four-minute synthesiser boot into a restart storm on a box where the model
        genuinely cannot load. The ledger row is written BEFORE the attempt — same
        reason `recent_rollbacks` counts `rollback_succeeded`: an attempt that hangs is
        an attempt that must still be counted.

        Blocks for up to `HEALTH_WAIT_TTS`. That is a real cost, so the wait is
        announced in `heartbeat.json` first — a reader who finds a seven-minute gap in
        that file should find this program's name in the last row before it — and
        `on_tick=self._beat` is what keeps `WatchdogSec=90` off the guardian's back
        while it waits.
        """
        spent = self._recent_recoveries(program)
        if spent >= policy.FLAP_HALT_AFTER:
            return False, (f"restart budget spent ({spent} of {policy.FLAP_HALT_AFTER} "
                           f"allowed in "
                           f"{policy.FLAP_WINDOW_SECONDS / 3600:.0f}h); not restarting again. "
                           f"The fix is a human's `supervisorctl start {program}` — what the "
                           f"guardian will not do is keep spawning a process that will not "
                           f"serve, nor reach for a rollback, whose route acts on "
                           f"RESTART_ORDER and cannot touch this program.")

        gstate.append_event(self.state.ledger, {
            "event": "service_recovery", "program": program, "cause": reason[:300]})
        log(f"recovering {program} ({reason}) — attempt {spent + 1}/"
            f"{policy.FLAP_HALT_AFTER} in {policy.FLAP_WINDOW_SECONDS / 3600:.0f}h")
        try:
            self.sup.stop(program, wait=True)
        except Exception as exc:                      # already stopped: fine
            log(f"stop {program}: {type(exc).__name__}: {exc}")
        self._beat()
        try:
            started, msg = self.sup.start(program, wait=False)
        except Exception as exc:
            return False, f"supervisord refused to start {program}: {exc}"
        if not started:
            return False, f"supervisord could not start {program}: {msg}"
        log(f"start {program}: {msg} — waiting up to {policy.HEALTH_WAIT_TTS:.0f}s "
            f"for {policy.TTS_HEALTH_URL}")
        self.heartbeat("recovering", {
            "recovering": program,
            "recovering_until": time.time() + policy.HEALTH_WAIT_TTS,
            "recovering_reason": reason[:200]})
        ok, last = probes.wait_healthy(policy.TTS_HEALTH_URL,
                                       policy.HEALTH_WAIT_TTS,
                                       policy.PROBE_TIMEOUT_SECONDS,
                                       on_tick=self._beat)
        if not ok:
            return False, (f"started ({msg}) but {policy.TTS_HEALTH_URL} never answered "
                           f"within {policy.HEALTH_WAIT_TTS:.0f}s "
                           f"(last: {(last or {}).get('kind', 'no probe')})")
        # The second stage of one verdict, #2282. The endpoint answering is the first
        # claim and not the one that matters: measured 2026-10-06, `:8090/health`
        # returned 200 `healthy` in 0.00085 s while every stock-voice synthesis 500'd,
        # and `_url_for`'s own docstring above says a recovery has to be confirmed by
        # "the box can speak". The endpoint stage stays exactly where it is because it
        # is the cheaper question and the more specific answer — a server that never
        # answers is not a server that cannot speak, and a POST issued during the
        # four-minute cold compile would be refused at connect time and report the
        # wrong reason.
        #
        # What skipping this costs is not the wording. The `service_recovery` ledger
        # row is written BEFORE the attempt, `policy.FLAP_HALT_AFTER` is 2 in a 6 h
        # window, and `_recover_infra` re-speaks on the strength of the True returned
        # here — so two confirmations of a box that cannot speak lock the guardian out
        # of the only alert route it has AND advance the replay cursor over the
        # swallowed alert, while the alert it does send tells a human to run
        # `supervisorctl start <policy.TTS_PROGRAM>`.
        #
        # The voice is the caller's config when it has one — the same dict
        # `_recover_infra` reads off `voiceconfig` for every alert — and the guardian
        # state dir's `voice.json` otherwise, through the loader the alert worker
        # itself uses. Either way it is a loaded config, never a name typed here: a
        # catalog voice like `Vivian` would confirm a capability the alerts do not
        # have, and that path measures 500 on this box today.
        cfg = cfg or speak.load_config(self.gdir)
        try:
            seconds, rms = speak.confirm_speech(cfg, self.gdir)
        except speak.SpeechProbeFailed as exc:
            return False, (f"started ({msg}) and {policy.TTS_HEALTH_URL} answers healthy, "
                           f"but the box cannot speak: {exc}")
        return True, (f"{msg}; {policy.TTS_HEALTH_URL} answering, and `{cfg['voice']}` "
                      f"synthesized {seconds:.2f}s at rms={rms}")

    def evaluate_liveness(self, snap: dict) -> tuple[bool, str]:
        # The Services tab's GPU switch: what it stopped is stopped on purpose,
        # and the synthesiser must not be "recovered" behind it (`app/gpu_power.py`).
        gpu_off = speak.gpu_off_programs(getattr(self, "gdir", None))
        for program in self.programs:
            info = snap["procs"].get(program)
            result = snap["probes"].get(program)
            is_mcp = program.endswith("lloyd-mcp")
            if result is not None:
                kind = result.get("kind")
                if kind != "timeout" or result["ok"]:
                    self._timeout_streak_ended(program)
                elif not self.probe_timeout.get(program):
                    self.probe_timeout_since = {**(self.probe_timeout_since or {}),
                                                program: time.monotonic()}
                if result["ok"]:
                    self.probe_fail[program] = 0
                    self.probe_timeout[program] = 0
                    self.probe_http[program] = 0
                elif kind == "timeout":
                    # Alive but slow. Counted, but on its own long budget.
                    self.probe_timeout[program] = self.probe_timeout.get(program, 0) + 1
                    self.probe_fail[program] = 0
                    self.probe_http[program] = 0
                elif kind == "http_error":
                    # It ANSWERED. That is not "nothing is listening", and
                    # counting it as one is how a merely degraded aggregator
                    # got three ticks to look like a dead one — the careful
                    # newly-degraded-since-LKG check below sits *after* the
                    # down predicate and so never got a vote. The aggregator's
                    # 503 is judged there instead, and contributes nothing
                    # here; the backend's own 503 (a router that failed to
                    # mount, a startup that never completed) is real, and gets
                    # its own much wider budget.
                    self.probe_fail[program] = 0
                    self.probe_timeout[program] = 0
                    if not is_mcp:
                        self.probe_http[program] = self.probe_http.get(program, 0) + 1
                else:
                    self.probe_fail[program] = self.probe_fail.get(program, 0) + 1
                    self.probe_timeout[program] = 0
                    self.probe_http[program] = 0

            grace = policy.BOOT_GRACE.get(program, policy.DEFAULT_BOOT_GRACE)
            down, reason = detect.process_down(
                info,
                now=snap["now"],
                grace=grace,
                probe_fail_streak=self.probe_fail.get(program, 0),
                probe_threshold=policy.PROBE_FAIL_STREAK,
                probe_timeout_streak=self.probe_timeout.get(program, 0),
                probe_timeout_seconds=self._timeout_streak_seconds(program),
                probe_timeout_budget=policy.PROBE_TIMEOUT_BUDGET_SECONDS,
                probe_timeout_min_ticks=policy.PROBE_TIMEOUT_MIN_TICKS,
                probe_http_streak=self.probe_http.get(program, 0),
                probe_http_threshold=policy.PROBE_HTTP_ERROR_STREAK,
                start_history=self.start_history.get(program, []),
                crash_loop_starts=policy.CRASH_LOOP_STARTS,
                crash_loop_window=policy.CRASH_LOOP_WINDOW_SECONDS,
                # A STOPPED process while promotions are halted is one WE
                # stopped: flap protection quarantines the backend by design.
                # Reading our own deliberate stop as death produced a "service
                # down" alert every 15 minutes for as long as the quarantine
                # lasted. EXITED is never excused this way.
                #
                # Scoped to the programs this guardian can actually stop —
                # `RESTART_ORDER`, which is what flap protection and a rollback
                # stop and nothing else — because the flag means "we stopped this
                # on purpose" and cannot honestly excuse a program no guardian
                # path ever touches. #2256: `agent-tts` sat STOPPED unowned for
                # 45 minutes, and an unqualified flag would have hidden it for as
                # long as an unrelated backend quarantine happened to last.
                intentional_stop=((self.state.is_halted()
                                   and program in policy.RESTART_ORDER)
                                  or program in gpu_off),
            )
            if down:
                return True, f"{program}: {reason}"

            # A degraded aggregator is usually an external-app bridge being
            # absent, not a bad promotion. Only newly-degraded modules count.
            if is_mcp and result and result.get("kind") == "http_error":
                body = result.get("body") or {}
                baseline = ((self.state.lkg() or {}).get("health") or {}).get("mcp_degraded_modules")
                fatal, why = detect.mcp_degraded_is_fatal(body, baseline)
                if fatal:
                    # Confirm across ticks before acting. This verdict fires on
                    # a body reporting zero tools, and an aggregator answering
                    # 500 mid-restart parses to exactly that — so a single bad
                    # response would have reverted code on its own. Every other
                    # detector here requires a streak; this one was reached
                    # only on a 503 before, which hid how sharp it was.
                    self.mcp_fatal_streak += 1
                    if self.mcp_fatal_streak >= policy.MCP_FATAL_STREAK:
                        return True, (f"{program}: {why} "
                                      f"({self.mcp_fatal_streak} consecutive ticks)")
                    log(f"{program}: {why} — {self.mcp_fatal_streak}/"
                        f"{policy.MCP_FATAL_STREAK}, waiting for confirmation")
                else:
                    self.mcp_fatal_streak = 0
            elif is_mcp:
                self.mcp_fatal_streak = 0
        return False, "all watched processes healthy"

    # Class defaults below `evaluate_liveness`, not beside `_down_programs`:
    # `architecture/threat-model.md` T-26 cites that method's line. A Guardian
    # built with `__new__` in a test reads them as "nothing open".
    # Monotonic time of each program's first timed-out probe in the current
    # streak; replaced, never mutated in place.
    probe_timeout_since: dict | None = None
    # The (commits, HEAD) whose revert was last refused by the dry run, so a
    # crash re-detected every tick reports it once.
    _revert_refused_key = None
    # The commit whose settle is being deferred on open probe streaks, since
    # when (monotonic), and whether the long deferral has alerted.
    _settle_deferred: str | None = None
    _settle_deferred_since = 0.0
    _settle_defer_alerted = False

    def _timeout_streak_ended(self, program: str) -> None:
        since = self.probe_timeout_since or {}
        if program in since:
            self.probe_timeout_since = {k: v for k, v in since.items() if k != program}

    def _timeout_streak_seconds(self, program: str) -> float:
        since = (self.probe_timeout_since or {}).get(program)
        if since is None or not self.probe_timeout.get(program):
            return 0.0
        return max(0.0, time.monotonic() - since)

    def probe_streaks_open(self) -> list[str]:
        """Every probe failure streak still running on a program a promotion
        restarts, named for the log. The synthesiser is not one: the GPU switch
        stops it for hours, and its refusals say nothing about the tree."""
        open_ = [f"{name}:{program}={n}"
                 for name, counts in (("refused", getattr(self, "probe_fail", {})),
                                      ("timeout", getattr(self, "probe_timeout", {})),
                                      ("http_error", getattr(self, "probe_http", {})))
                 for program, n in counts.items()
                 if n and program in policy.RESTART_ORDER]
        if getattr(self, "mcp_fatal_streak", 0):
            open_.append(f"mcp_fatal={self.mcp_fatal_streak}")
        return open_

    # ── error-rate ─────────────────────────────────────────────────────
    def ensure_chronic(self) -> None:
        # In-process expiry as well as on-disk: the guardian runs for weeks at
        # a time, so a load-once guard would pin the set for the life of the
        # process and make the on-disk TTL unreachable.
        if self._chronic_built_ts and (
                time.time() - self._chronic_built_ts) < policy.CHRONIC_REFRESH_SECONDS:
            return
        cache = self.gdir / "signatures.json"
        cached = gstate.read_json(cache)
        # The cache EXPIRES, and that is not housekeeping. Learned once and
        # kept forever, the chronic set describes the box as it was on the
        # first boot after the state dir was created — so every recurring
        # error that starts happening *later* stays "novel" indefinitely, and
        # the next promotion is reverted for a steady-state failure it had
        # nothing to do with. That is the same shape as the stale log cursor:
        # a detector quietly judging a new commit by old evidence.
        age = time.time() - float((cached or {}).get("built_ts") or 0)
        fresh = bool(cached and isinstance(cached.get("chronic"), list)
                     and age < policy.CHRONIC_REFRESH_SECONDS)
        if fresh:
            self.chronic = set(cached["chronic"])
        else:
            self.chronic = logtail.bootstrap_chronic(
                list(policy.LOG_FILES),
                max_bytes=20 * 1024 * 1024,
                min_distinct_hours=policy.CHRONIC_MIN_DISTINCT_HOURS,
            )
            gstate.write_json_atomic(cache, {
                "chronic": sorted(self.chronic), "built_at": gstate.now_iso(),
                "built_ts": time.time(),
            })
        self._chronic_built_ts = float((cached or {}).get("built_ts") or 0) if fresh else time.time()
        log(f"chronic signature set: {len(self.chronic)} entries (never trigger)"
            f"{'' if fresh else ' — rebuilt'}")

    def drain_logs(self) -> None:
        """Advance the log cursor and buffer this tick's error events.

        Called on EVERY tick, whatever state the guardian is in, and that is
        the whole point. Reading used to happen inside `evaluate_errors`,
        which only runs while a promotion is under observation — so between
        rounds the cursor stood still and the first tick of a new observation
        window read *everything since the last one*.

        On 2026-09-06 that reverted a healthy promotion four seconds after it
        landed, on nine `ConnectError` lines from 11:47–11:56 that morning:
        eight hours stale, produced by an unrelated incident, and attributed
        to a commit that had existed for four seconds. A window that observes
        a commit must only ever see errors that happened while it was open.

        Errors are still *judged* only during an observation window. What
        changed is that the tape always moves.
        """
        events: list[dict] = []
        overflowed = False
        for path in policy.LOG_FILES:
            text, over = self.cursor.read_new(path, policy.LOG_READ_CAP_BYTES)
            overflowed = overflowed or over
            if text:
                events.extend(detect.extract_events(text))
        self.cursor.save()
        self._tick_events = events
        self._tick_overflow = overflowed

    def evaluate_errors(self, current: dict) -> tuple[bool, str]:
        self.ensure_chronic()
        changed = current.get("changed_paths") or []
        events = self._tick_events
        overflowed = self._tick_overflow
        if overflowed:
            return True, "log overflow: >4MiB of stderr in one tick"
        if not events:
            return False, "no new error events"
        return detect.error_spike(
            events,
            chronic=self.chronic,
            changed_paths=changed,
            novel_threshold=policy.NOVEL_SIGNATURE_THRESHOLD,
            fatal_distinct_threshold=policy.NOVEL_FATAL_DISTINCT_THRESHOLD,
            changed_path_threshold=policy.NOVEL_IN_CHANGED_PATH_THRESHOLD,
        )

    def evaluate_data_damage(self, current: dict) -> tuple[bool, str]:
        before_rows = current.get("kg_rows")
        before_files = current.get("vault_files")
        rows_now, kg_read = count_kg_rows(policy.KG_DB)
        files_now = count_vault_files(policy.VAULT_ROOT)
        hit, why = detect.data_damage(before_rows, rows_now, policy.DATA_DROP_FRACTION)
        if hit:
            return True, f"knowledge graph rows {why}"
        hit, why = detect.data_damage(before_files, files_now, policy.DATA_DROP_FRACTION)
        if hit:
            return True, f"vault files {why}"
        # A count that could not be taken is not a store that is intact. The
        # predicate answers "no baseline" both for a missing baseline and for a
        # missing count, and this call site threw the reason away — so until #1525
        # a knowledge graph that could not be opened at all, including one whose
        # data root had moved out from under a restated path, reached the journal
        # as "data intact". The vault tripwire above is still the thing that stops
        # a lost store being shrugged off; this only names which store it could not
        # read, and still rolls back nothing. The branch that NAMED the path goes
        # in too, because the resolver and the fallback agree on the deployed box:
        # `fallback-literal` in this line means the resolver was not loadable,
        # which is a different incident from a root that moved.
        if rows_now is None:
            where = kg_read or "no path given"
            if kg_read:
                where += f" (path from the {policy.KG_DB_SOURCE} branch)"
            return False, (KG_UNREADABLE_MARK
                           + (" (no baseline written yet)" if not before_rows else "")
                           + f": {where}")
        return False, "data intact"

    # ── rollback ───────────────────────────────────────────────────────
    def do_rollback(self, trigger: str, reason: str, *,
                    explicit_target: str | None = None,
                    explicit_commit: str | None = None,
                    explicit_changed: list | None = None,
                    explicit_commits: list | None = None,
                    resumed: bool = False) -> bool:
        current = self.state.current() or {}
        # A request may name a whole batch (the land train's promoter undoing
        # a flush it could not verify); its newest commit is then the blame.
        requested_batch = gstate.batch_commits({"commits": explicit_commits})
        # A request naming ONE commit and no `commits` blames that commit only,
        # even when it is the newest member of the observed batch.
        explicit_single = gstate._is_sha(explicit_commit) and not requested_batch
        if requested_batch and not gstate._is_sha(explicit_commit):
            explicit_commit = requested_batch[-1]
        # Which commit this request BLAMES, decided once, here, before anything
        # else reads `current.json`. It is a different question from "which
        # promotion is under observation", and running the two together is what
        # discarded two promotions on 2026-09-21: a detached regression check
        # asked for a revert of an older, already-settled commit while a newer
        # promotion sat in `current.json`, the requested commit was read only
        # when that file was absent, and so the observed promotion was the one
        # blamed — HEAD *was* that promotion, the reset route deleted both, and
        # the ledger row named the wrong one (`commit=a802b979` in the request,
        # `commit=1e219da9 route=reset` in the result; then `dbec85aa` →
        # `edc8ec60` an hour later).
        blamed = (explicit_commit if gstate._is_sha(explicit_commit)
                  else current.get("commit"))
        blamed_is_observed = bool(blamed) and blamed == current.get("commit")
        changed = (list(current.get("changed_paths") or [])
                   if blamed_is_observed and not (explicit_single and explicit_changed)
                   else list(explicit_changed or []))
        # The batch this rollback takes off `main`, oldest first: the observed
        # record's own `commits` when it is the one blamed, a request's when it
        # names them, else none — and with none, everything below is exactly
        # the single-commit rollback it always was. A request blaming ONE
        # commit of an observed batch (the detached regression check) reverts
        # that commit only, and the batch's window closes unjudged.
        if explicit_single:
            batch = []
        elif blamed_is_observed:
            batch = gstate.batch_commits(current)
        else:
            batch = requested_batch
        if batch and batch[-1] != blamed:
            batch = []

        if explicit_target and gstate._is_sha(explicit_target):
            target, source = explicit_target, "explicit rollback request"
        elif explicit_single:
            # One commit named and no target: its own parent, never the
            # observed batch's base (that resets the whole batch).
            target, source = rb.parent_of(self.repo, blamed), f"parent of {blamed[:8]}"
        elif blamed_is_observed or not blamed:
            target, source = self.state.rollback_target(current)
        else:
            # The request names a commit that is NOT the promotion under
            # observation. That record's `rollback_target` is the tree as it
            # stood before some *other* promotion, so it is not this rollback's
            # to reach; fall through the ladder as if nothing were observed.
            target, source = self.state.rollback_target(None)
        head = rb.head_commit(self.repo)
        floor = self.state.floor()

        def early(why: str, *, escalated: bool = False) -> bool:
            # A resumed rollback may have stopped the services before the
            # guardian died: close its intent row and bring them back.
            if resumed:
                extra = {}
                if gone:
                    # The interrupted run already moved the tree past the blamed
                    # commit: finish its bookkeeping, or LKG names a dead commit.
                    extra = self._record_reverted(blamed, batch, changed, current, head)
                self._close_resumed_rollback("resume_abandoned", why, blamed=blamed,
                                             target=target, restart=not escalated,
                                             **extra)
            return False

        gone = False

        if not target:
            self.escalate("no rollback target", f"{reason}\n\n{source}")
            return early("no rollback target", escalated=True)

        # The blamed commit may already be gone — reverted by hand, or by a
        # promoter that failed after its merge and undid itself inline. Its
        # `rollback_target` still points somewhere real, so every check below
        # passes and the guardian would happily rewind the tree a second time,
        # discarding whatever landed since. Absence from history is the tell,
        # and it has to be asked of the commit being BLAMED: asked of the record
        # on disk instead, a stale duplicate request naming an already-reverted
        # commit passes every gate while a live `current.json` vouches for
        # someone else — which is how one rollback could become two.
        if blamed and head and blamed != head and not rb.is_ancestor(
                self.repo, blamed, head):
            self.alert("error", "Promotion is no longer in this history",
                       f"{reason}\n\n{blamed[:8]} is not an ancestor of HEAD "
                       f"({head[:8]}), so it has already been reverted or was never "
                       "landed here. Not rewinding again — that would discard work "
                       "this loop never touched.")
            if blamed_is_observed:
                # The vanished commit is the record on disk, so that record is
                # the stale thing and it goes. Otherwise the window still open
                # belongs to a promotion this request never touched.
                self.state.clear_current()
            gone = True
            return early(f"{blamed[:8]} is not an ancestor of HEAD {head[:8]}")
        if batch and head:
            # A batch commit already gone from this history is not reverted
            # twice. What is left keeps the batch rule even if it is one
            # commit: the record's target is the OLDEST entry's parent, so a
            # plain reset from HEAD could reach past what is still here.
            batch = [c for c in batch if c == head or rb.is_ancestor(self.repo, c, head)]
        if target == head:
            # Invariant 1. Nothing was promoted; this is infrastructure.
            self.alert("error", "Failure with nothing to revert",
                       f"{reason}\nHEAD is already the last known good ({target[:8]}). "
                       "Not rewriting history — this needs a human.",
                       needs_human=True)
            return early("HEAD is already the rollback target")
        if not rb.commit_exists(self.repo, target):
            self.escalate("rollback target missing", f"{target} is not in the object store")
            return early("rollback target missing", escalated=True)
        if floor and target != floor and not rb.is_ancestor(self.repo, floor, target):
            self.escalate("rollback target below floor",
                          f"{target[:8]} predates the guardian floor {floor[:8]}")
            return early("rollback target below floor", escalated=True)

        # A revert that cannot apply must be found out BEFORE the services
        # stop: stopping first turned a conflicting quality-regression revert
        # into a full outage left BROKEN. Checked in the object store only.
        if self._route_is_surgical(target, blamed, batch, head):
            verdict, why = rb.revert_dry_run(self.repo, batch or [blamed], head)
            if verdict == rb.REVERT_EMPTY and resumed:
                # The interrupted run's revert commit is already on HEAD.
                return self._resume_found_reverted(trigger, reason, why, blamed=blamed,
                                                   target=target, batch=batch,
                                                   changed=changed, current=current,
                                                   head=head)
            if verdict in (rb.REVERT_CONFLICT, rb.REVERT_EMPTY):
                return self._revert_refused(trigger, reason, why, blamed=blamed,
                                            target=target, batch=batch, head=head,
                                            resumed=resumed, current=current)
            if verdict == rb.REVERT_UNKNOWN:
                log(f"revert dry run inconclusive, proceeding: {why}")

        stamp = time.strftime("%Y%m%d_%H%M%S")
        gstate.append_event(self.state.ledger, {
            "event": "rollback_started", "trigger": trigger, "reason": reason[:1000],
            "from": head, "to": target, "stamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),  # marked, unlike the name
            # What a resume needs to take the same route: never re-derived
            # from whatever `current.json` holds after a restart.
            "blamed": blamed, "changed_paths": changed,
            **({"commits": batch, "batch": len(batch)} if batch else {}),
        })

        for attempt in range(1, policy.ROLLBACK_MAX_ATTEMPTS + 1):
            try:
                self._rollback_once(target, stamp, trigger, reason, current,
                                    blamed=blamed, changed=changed, batch=batch)
                return True
            except rb.RevertConflict as exc:
                # Deterministic: the same commits against the same tree
                # conflict the same way on every attempt.
                log(f"rollback attempt {attempt} failed, not retrying: {exc}")
                break
            except Exception as exc:
                log(f"rollback attempt {attempt} failed: {exc}")
                if attempt < policy.ROLLBACK_MAX_ATTEMPTS:
                    # Beat through the wait. A bare sleep here is 60s of
                    # silence against a 90s watchdog, immediately after a
                    # failed attempt has already spent most of the budget.
                    waited = 0.0
                    while waited < policy.ROLLBACK_RETRY_SECONDS:
                        self._beat()
                        time.sleep(min(5.0, policy.ROLLBACK_RETRY_SECONDS - waited))
                        waited += 5.0

        gstate.append_event(self.state.ledger, {
            "event": "rollback_failed", "trigger": trigger, "to": target,
        })
        self.escalate("ROLLBACK FAILED", reason)
        return False

    def _rollback_once(self, target: str, stamp: str, trigger: str, reason: str,
                       current: dict | None = None, *,
                       blamed: str | None = None,
                       changed: list | None = None,
                       batch: list | None = None) -> None:
        head_before = rb.head_commit(self.repo)
        batch = list(batch or [])
        current = current if current is not None else (self.state.current() or {})
        if blamed is None:
            blamed = current.get("commit")
        if changed is None:
            changed = list(current.get("changed_paths") or [])
        boot_before = current.get("boot_id")
        observed = current.get("commit")

        # Which ROUTE back, decided by whether HEAD *is* the commit being
        # blamed — never by whether a `current.json` happens to exist.
        # `reset --hard` to the promotion's parent is only correct while HEAD
        # still *is* that promotion. Nightly jobs commit straight to live
        # `main`, and a detached quality check can ask for a commit that
        # SETTLED hours ago, so the tree has often moved on: resetting past
        # that destroys commits nobody asked the guardian to judge, and — when
        # the blame and the observation are different commits — destroys the
        # promotion under observation along with the blamed one, which is what
        # happened twice on 2026-09-21. When HEAD is not the blamed commit,
        # revert exactly that commit and leave the rest standing.
        #
        # A batch (the land train: several merged rounds, one record) resets
        # only when HEAD is its newest commit AND `target..HEAD` is exactly the
        # batch. Otherwise something the loop never promoted sits inside or on
        # top of it, and every batch commit is reverted in place instead.
        surgical = self._route_is_surgical(target, blamed, batch, head_before)

        # #5421: read the blamed commit(s)' paths BEFORE the tree moves. After
        # a reset route the blamed commit is gone from HEAD, and after a revert
        # the paths are still readable from the object store — but reading now,
        # while every commit is still an ancestor, is the only point where both
        # routes agree. `touched_guardian` on current.json is the promoter's
        # own claim about the same question; we re-derive it from the commits
        # themselves so the rollback record does not trust a write-only field.
        reverted_paths: list[str] = list(changed)
        for sha in (batch or [blamed] if blamed else []):
            if sha:
                reverted_paths.extend(rb.changed_paths_of(self.repo, sha))
        touched_supervisor = any(
            p.startswith("agent-services/supervisor/") for p in reverted_paths)
        touched_guardian = any(
            p.startswith("agent-services/guardian/") for p in reverted_paths)
        # The record's own claim, read and honoured: clause 4 of #5421 — the
        # field stops being write-only when the re-stage logic reads it. A
        # record that says `touched_guardian: true` but whose commits name no
        # guardian path still gets the flag, because the promoter knew something
        # the git history might not (e.g. a conf.d edit staged separately).
        touched_guardian = touched_guardian or bool(current.get("touched_guardian"))

        # 3. Stop the writers first — see the module docstring.
        for program in reversed(policy.RESTART_ORDER):
            ok, msg = self.sup.stop(program, wait=True)
            log(f"stop {program}: {msg}")
            self._beat()
        holders = rb._drain_writers(self.repo, policy.WRITER_DRAIN_SECONDS,
                                    watch_paths=policy.CLEAN_PATHS + (".git",),
                                    heartbeat=self._beat)
        if holders:
            log(f"warning: pids still holding write fds on the code tree: {holders}")

        # 4-5. Quiesce, then preserve the evidence before destroying it.
        rb._wait_for_index_lock(self.repo, policy.INDEX_LOCK_STALE_SECONDS,
                                heartbeat=self._beat)
        tag = f"guardian-broken-{stamp}"
        evidence = rb.preserve_evidence(self.repo, self.state.broken_dir / stamp, tag)
        log(f"preserved: tag={evidence['tag']} stash={evidence['stash']}")
        self._beat()

        # 6-8. Move the tree, verify it, undo any venv swap.
        if surgical and batch:
            kept = rb.commits_between(self.repo, batch[0], head_before) - len(batch) + 1
            expected = rb.revert_commits(self.repo, batch, reason=reason)
            log(f"reverted {len(batch)} batch commits in place → {expected[:8]}, "
                f"keeping {max(0, kept)} commit(s) the loop did not promote")
        elif surgical:
            kept = rb.commits_between(self.repo, blamed, head_before)
            expected = rb.revert_commit(self.repo, blamed, reason=reason)
            log(f"reverted {blamed[:8]} in place → {expected[:8]}, "
                f"keeping {kept} later commit(s)")
        else:
            rb.restore_tree(self.repo, target, policy.CLEAN_PATHS, policy.PYCACHE_PATHS)
            rb.verify_tree(self.repo, target)
            expected = target
        self._beat()
        # The venv swap belongs to the landing that recorded it. Reverting an
        # older, already-settled commit must not undo a NEWER promotion's venv:
        # that swap is not what this rollback was asked about.
        if current.get("venv_swapped") and observed == blamed:
            failed = rb.swap_venv_back(self.repo)
            log(f"venv reverted, failed clone kept at {failed}")

        # #5421: rollback symmetry with the promoter's inline rollback. The
        # promoter runs `supervisorctl reread`/`update` after a landing that
        # touched supervisor confs, and restarts the guardian unit after one
        # that touched guardian code. The guardian's own rollback route did
        # neither, so a reverted conf stayed live in supervisord's memory and
        # a reverted guardian change kept running from the pinned snapshot.
        # Both fixes live here, after the tree has moved:
        #
        #   * supervisor confs: reread + update through our OWN XML-RPC
        #     transport (supervisor.py), never a shell-out — the guardian must
        #     not share a failure domain with the code it guards.
        #   * guardian code: write a `restage_requested` flag. The guardian
        #     cannot restart itself mid-rollback (it is the process doing the
        #     reverting), so the flag is the handoff to the unit's next
        #     ExecStartPre, which guardian-stage.sh honours.
        rollback_notes: list[str] = []
        if touched_supervisor:
            for verb, fn in (("reread", self.sup.reread), ("update", self.sup.update)):
                ok, msg = fn()
                rollback_notes.append(f"supervisorctl {verb}: "
                                      f"{'ok' if ok else msg}")
                log(f"rollback: supervisor {verb} -> {msg}")
        if touched_guardian:
            try:
                self.state.restage_requested.write_text(
                    f"{gstate.now_iso()} trigger={trigger} blamed={blamed or ''}\n",
                    encoding="utf-8")
                rollback_notes.append("restage_requested flag written")
                log(f"rollback: restage_requested flag written for {blamed or '?'}")
            except OSError as exc:
                rollback_notes.append(f"restage_requested flag FAILED: {exc}")
                log(f"rollback: could not write restage_requested: {exc}")

        # 9-10. Restart and confirm the RUNNING code actually changed.
        for program in policy.RESTART_ORDER:
            ok, msg = self.sup.start(program, wait=False)
            log(f"start {program}: {msg}")
            url = self._url_for(program)
            budget = (policy.HEALTH_WAIT_MCP if program.endswith("lloyd-mcp")
                      else policy.HEALTH_WAIT_BACKEND)
            if url:
                healthy, last = probes.wait_healthy(url, budget, policy.PROBE_TIMEOUT_SECONDS,
                                                    on_tick=self._beat)
                if not healthy:
                    raise rb.RollbackError(
                        f"{program} unhealthy after restart: "
                        f"status={last.get('status')} err={last.get('error')}")

        final = probes.probe(self.backend_url, policy.PROBE_TIMEOUT_SECONDS)
        body = final.get("body") or {}
        if body.get("commit") and body["commit"] != expected:
            raise rb.RollbackError(
                f"backend reports commit {body['commit'][:8]}, expected {expected[:8]} "
                "— the restart did not pick up the reverted code")
        if boot_before and body.get("boot_id") == boot_before:
            raise rb.RollbackError("backend boot_id unchanged — process was never replaced")

        # 11-12. Record, denylist, re-arm quiet.
        # Deny the BLAMED commit, not whatever HEAD happened to be and not the
        # promotion that merely happened to be under observation: on the
        # surgical route HEAD was a later human commit, and denying the
        # observed promotion instead of the blamed one left the change that
        # actually regressed free to be re-derived and re-landed while a change
        # nobody blamed was blocklisted by SHA *and* by content hash. Content
        # hash alongside the SHA, so the same change re-derived under a new SHA
        # is caught too.
        bad = blamed or head_before

        # A promotion that was under observation but NOT blamed now has no
        # window and no verdict. Alan's decision on #1358 (2026-09-23) is to
        # close it unjudged rather than reopen it on the new HEAD: a window
        # re-opened across this rollback's own restart would convict it of the
        # rollback, and every rollback this loop has performed so far has been a
        # false positive. It is not unguarded — the detached regression check
        # still measures it — it is simply not judged by this process, and the
        # row below says so beside the commit that was reverted.
        left_unjudged = observed if (observed and observed != bad) else None

        # LKG must not outlive the change it certifies. `maybe_settle` is the
        # only other writer of this pointer, so without a repoint the rollback
        # that undid or removed the commit LKG names would leave
        # `rollback_target(None)` handing that same dead commit to the NEXT
        # rollback — and on 2026-09-21 dbec85aa settled at 21:37:32Z and was
        # reverted at 21:45:05Z, so the following rollback would have reset
        # `main` back onto it and discarded every commit since. Point it at what
        # this rollback actually restored. The denylist write is the same helper.
        repoint = self._record_reverted(bad, batch, changed, current, expected)

        self.state.clear_current()
        gstate.append_event(self.state.ledger, {
            "event": "rollback_succeeded", "trigger": trigger, "commit": bad,
            "restored": expected, "target": target,
            "route": "revert" if surgical else "reset",
            "left_unjudged": left_unjudged,
            **repoint,
            "head_before": head_before, "tag": tag, "stash": evidence.get("stash"),
            # Only on a batch, so a single-commit row is the row it always was.
            # `state.reverted_commits` counts every sha named here.
            **({"commits": batch, "batch": len(batch)} if batch else {}),
            # #5421: the symmetry actions taken, so a reader of the ledger can
            # tell a rollback that re-applied reverted definitions from one
            # that left them stale. `touched_guardian` is recorded here too —
            # it was write-only on current.json until this round read it.
            "touched_guardian": touched_guardian,
            "touched_supervisor": touched_supervisor,
            **({"rollback_notes": rollback_notes} if rollback_notes else {}),
        })
        self.quiet_until = time.time() + policy.POST_ROLLBACK_QUIET_SECONDS
        for program in self.programs:
            self.probe_fail[program] = 0
            self.probe_timeout[program] = 0
            self.start_history[program] = []
        self.probe_timeout_since = {}

        recent = self.state.recent_rollbacks(policy.FLAP_WINDOW_SECONDS)
        extra = ""
        if recent >= policy.FLAP_STOP_AFTER:
            self.state.set_halted(f"{recent} rollbacks in 6h")
            self.sup.stop("lloyd-mc:lloyd-backend", wait=False)
            extra = (f"\n\nQUARANTINE: {recent} rollbacks in 6h. Promotions halted AND the "
                     "backend stopped — something is systematically wrong.")
        elif recent >= policy.FLAP_HALT_AFTER:
            self.state.set_halted(f"{recent} rollbacks in 6h")
            extra = (f"\n\nQUARANTINE: {recent} rollbacks in 6h. Promotions halted; Lloyd keeps "
                     "running on known-good code but cannot land more changes until you clear "
                     f"{self.state.halted}.")

        route = ("Reverted in place, keeping later commits."
                 if surgical else "Reset to the pre-promotion tree.")
        if batch:
            route += (f" A batch of {len(batch)} landings: "
                      + ", ".join(c[:8] for c in batch) + ".")
        # The item name on `current.json` is the OBSERVED promotion's, and a
        # request carries no title, so when this rollback blamed someone else
        # the headline has no right to that name — it falls back to the hashes
        # rather than reading out the title of a change still standing in the
        # tree. (`rollback_title` prefers `title` whenever the record has one.)
        self.alert(
            "critical" if extra else "warn",
            rollback_title(current if observed == blamed else None, bad, expected),
            f"Trigger: {trigger}\n{reason}\n{route}\n"
            f"Reverted {(bad or '?')[:8]} → {expected[:8]}{extra}",
            evidence=json.dumps(evidence, indent=2),
            commit=bad or "", trigger=trigger, tag=tag,
        )

    def _route_is_surgical(self, target: str, blamed: str | None, batch: list,
                           head: str | None) -> bool:
        """Revert in place (True) or reset to `target` (False); see `_rollback_once`."""
        if batch:
            return not (head == blamed and rb.range_is_exactly(
                self.repo, target, head, batch))
        return bool(blamed and head and head != blamed)

    def _start_stack(self) -> None:
        for program in policy.RESTART_ORDER:
            ok, msg = self.sup.start(program, wait=False)
            log(f"start {program}: {msg}")

    def _record_reverted(self, bad: str | None, batch: list, changed: list,
                         current: dict, restored: str | None) -> dict:
        """Denylist what left `main` and repoint LKG off it; the row fields."""
        observed = (current or {}).get("commit")
        if batch:
            # Every commit the batch took off `main`, each by its own content.
            entries = {str(e.get("commit")): e for e in (current.get("entries") or [])
                       if isinstance(e, dict)} if observed == bad else {}
            for c in batch:
                paths = (list((entries.get(c) or {}).get("changed_paths") or [])
                         or rb.changed_paths_of(self.repo, c))
                self.state.deny(c, tree_hash=rb.changed_tree_hash(self.repo, c, paths))
        elif bad:
            self.state.deny(bad, tree_hash=rb.changed_tree_hash(self.repo, bad, changed))
        lkg_from = (self.state.lkg() or {}).get("commit")
        repointed = bool(restored and lkg_from) and (
            lkg_from == bad or lkg_from in batch
            or not rb.is_ancestor(self.repo, lkg_from, restored))
        if repointed:
            self.state.set_lkg(restored)
        return {"lkg_repointed_from": lkg_from if repointed else None}

    def _resume_found_reverted(self, trigger: str, reason: str, why: str, *,
                               blamed: str, target: str, batch: list, changed: list,
                               current: dict, head: str | None) -> bool:
        """A resumed surgical revert whose change is already off HEAD: the
        interrupted run committed it. Finish it as done, not as a refusal."""
        repoint = self._record_reverted(blamed, batch, changed, current, head)
        observed = (current or {}).get("commit")
        if observed and (observed == blamed or observed in batch):
            self.state.clear_current()
        gstate.append_event(self.state.ledger, {
            "event": "rollback_succeeded", "trigger": trigger, "commit": blamed,
            "restored": head, "target": target, "route": "revert",
            "resumed": True, "already_reverted": why[:300], **repoint,
            **({"commits": batch, "batch": len(batch)} if batch else {}),
        })
        self._start_stack()
        self.alert("warn", "Interrupted rollback finished",
                   f"{reason}\n\n{(blamed or '?')[:8]} was already reverted on HEAD "
                   f"{(head or '?')[:8]} by the interrupted run; recorded it and "
                   "started the services.", commit=blamed or "", trigger=trigger)
        return True

    def _close_resumed_rollback(self, code: str, detail: str, *, blamed: str | None,
                                target: str | None, restart: bool, **fields) -> None:
        """Terminal row for a resumed rollback that will not run, and the stack
        brought back unless an escalation means to leave it stopped."""
        gstate.append_event(self.state.ledger, {
            "event": "rollback_failed", "trigger": "resume", "to": target,
            "commit": blamed, "reason": code, "detail": detail[:500],
            "services": "started" if restart else "left stopped", **fields,
        })
        if restart:
            self._start_stack()

    def _revert_refused(self, trigger: str, reason: str, why: str, *,
                        blamed: str | None, target: str, batch: list,
                        head: str | None, resumed: bool,
                        current: dict | None = None) -> bool:
        """The surgical revert would not apply: services untouched, not BROKEN,
        one terminal row and one alert per (commits, HEAD)."""
        shas = list(batch or [blamed])
        key = (tuple(shas), head)
        if key == self._revert_refused_key and not resumed:
            log(f"revert still would not apply, already reported: {why}")
            return False
        self._revert_refused_key = key
        # A promotion under observation that was judged bad must never settle
        # as last-known-good just because it could not be reverted.
        current = current or {}
        observed = current.get("commit")
        marked = bool(observed) and (observed == blamed
                                     or observed in gstate.batch_commits(current))
        if marked:
            gstate.write_json_atomic(self.state.current_path, {
                **current, "verdict": BAD_UNREVERTED,
                "verdict_reason": f"{trigger}: {why}"[:500]})
        gstate.append_event(self.state.ledger, {
            "event": "rollback_failed", "trigger": trigger, "to": target,
            "commit": blamed, "reason": "revert_conflict", "detail": why[:500],
            "head": head, "services": "started" if resumed else "untouched",
            **({"commits": batch, "batch": len(batch)} if batch else {}),
        })
        if resumed:
            self._start_stack()
        self.alert("error", "Rollback skipped: the revert would not apply",
                   f"Trigger: {trigger}\n{reason}\n\nReverting "
                   + ", ".join(c[:8] for c in shas if c)
                   + f" onto HEAD {(head or '?')[:8]} would not apply ({why}). "
                   "Nothing was stopped and nothing was changed. The code judged bad "
                   "is STILL LIVE and running; it stays in the tree until a human "
                   "reverts it by hand."
                   + (" It will not be settled as last-known-good." if marked else ""),
                   commit=blamed or "", trigger=trigger)
        return False

    def resume_rollback(self, pending: dict) -> bool:
        """Finish a rollback the previous guardian died in, from its own row."""
        reason = f"resumed after guardian restart: {pending.get('reason', '')}"
        blamed, target = pending.get("blamed"), pending.get("to")
        if not (gstate._is_sha(blamed) and gstate._is_sha(target)):
            # No recorded blame (a row written before it was recorded, or a
            # rollback that named none): re-deriving it from today's
            # `current.json` is how a resume reset `main` to the LKG.
            log("interrupted rollback has no recorded blame; not resuming")
            self._close_resumed_rollback(
                "resume_unrecorded", "the rollback_started row names no blamed commit",
                blamed=blamed if gstate._is_sha(blamed) else None,
                target=target if gstate._is_sha(target) else None, restart=True)
            self.alert("error", "Interrupted rollback not resumed",
                       f"{reason}\n\nThe intent row does not record which commit was "
                       "blamed, so it cannot be resumed safely. Services were started; "
                       "the tree is as the interrupted rollback left it.")
            return False
        return self.do_rollback(
            "resume", reason, explicit_target=target, explicit_commit=blamed,
            explicit_changed=pending.get("changed_paths"),
            explicit_commits=pending.get("commits"), resumed=True)

    def escalate(self, title: str, body: str) -> None:
        """Terminal state. Leave the stack stopped rather than half-reverted.

        With no human in the loop, an honestly-dead system is safer than an
        autonomous agent running half-reverted code with a live scheduler.
        """
        self.state.set_broken(f"{title}: {body[:400]}")
        gstate.append_event(self.state.ledger, {"event": "escalated", "title": title,
                                                "body": body[:2000]})
        self.alert("critical", title,
                   body + "\n\nServices left stopped. Once resolved, clear "
                          f"{self.state.broken} with `python -m "
                          "scripts.automod.round recover` — it records who "
                          "cleared it; deleting the file by hand leaves no "
                          "ledger row.")

    def alert(self, level: str, title: str, body: str, **kw) -> None:
        # Repeat-suppression. A persistent condition ticks every 5s, and an
        # un-deduped alert buries the one that matters: on 2026-09-06 five
        # identical "Service down, but no promotion to revert" notices landed
        # in 30 seconds. Same title within the window is logged, not fanned out.
        now = time.time()
        last = self._alert_seen.get(title, 0.0)
        self._alert_seen[title] = now
        if now - last < policy.ALERT_REPEAT_SECONDS:
            log(f"(suppressed repeat) [{level}] {title}")
            self.last_alert = f"{gstate.now_iso()} {level}: {title} (repeat)"
            return
        self.last_alert = f"{gstate.now_iso()} {level}: {title}"
        log(f"ALERT [{level}] {title} :: {body[:200]}")
        try:
            self.notifier.alert(level, title, body, **kw)
        except Exception as exc:
            log(f"notifier failed (continuing): {exc}")

    # Consecutive raising ticks, and whether that streak has alerted. Class
    # defaults, so a Guardian built with `__new__` in a test reads "none".
    _tick_errors = 0
    _tick_error_alerted = False

    def _notify(self, method: str, *args, _default=False, **kw):
        """Every notifier call the tick makes. One that raises (a daily note the
        notifier cannot read) loses that one write, never the rest of the tick."""
        try:
            return getattr(self.notifier, method)(*args, **kw)
        except Exception as exc:  # noqa: BLE001
            log(f"notifier.{method} failed (continuing): {type(exc).__name__}: {exc}")
            return _default

    def _tick_outcome(self, exc: BaseException | None) -> None:
        """Count consecutive tick errors; alert once when a streak reaches
        `policy.TICK_ERROR_ALERT_AFTER`, and retract it when a tick completes.
        The heartbeat's `error` state alone is read by nothing."""
        if exc is None:
            if self._tick_error_alerted:
                self._notify("resolve", TICK_ERROR_ALERT_TITLE,
                             f"a tick completed after {self._tick_errors} failing ticks")
            self._tick_errors, self._tick_error_alerted = 0, False
            return
        self._tick_errors += 1
        if self._tick_errors >= policy.TICK_ERROR_ALERT_AFTER and not self._tick_error_alerted:
            self._tick_error_alerted = True
            self.alert("critical", TICK_ERROR_ALERT_TITLE,
                       f"{self._tick_errors} consecutive guardian ticks raised; the last: "
                       f"{type(exc).__name__}: {exc}\n\nEvery check after the raising "
                       "line, rollback and settle included, is skipped while this lasts. "
                       "`journalctl --user -u lloyd-guardian` has each traceback line.")

    # ── tailnet TLS leaf expiry ────────────────────────────────────────
    #: The verdict this process is currently paging for, or None. Class default like
    #: `_tick_errors` above, so a Guardian built with `__new__` reads "nothing
    #: standing". The bound on repeats is deliberately tighter than
    #: `policy.ALERT_REPEAT_SECONDS`: a leaf at 10 days left is a condition designed
    #: to last ten days, and a 900-second window pages 96 times a day for it — which
    #: is not just noise but #3551's exact failure mode, because the backlog duplicate
    #: guard that would suppress those filings fails OPEN when the board's cold parse
    #: cache blows its timeout. Same shape as `_tick_error_alerted`: one alarm per
    #: distinct verdict, retracted when the reading goes healthy.
    _cert_leaf_alarm: str | None = None

    def _tailnet_leaf_pair(self, leaf_crt: str | None = None) -> tuple[str, str]:
        """The `.crt`/`.key` paths, the argument overriding the repo-relative pair.

        Injectable because the production pair is gitignored (`.gitignore:99`) and so
        exists only in the live checkout — no fixture can be committed beside it, and
        a check that could only read `/home/alansrobotlab/lloyd/agent-services/cert`
        could not be tested against a leaf of a known age at all.
        """
        crt = str(leaf_crt or os.path.join(
            self.repo, policy.TAILNET_CERT_DIR, f"{policy.TAILNET_CERT_HOST}.crt"))
        return crt, os.path.splitext(crt)[0] + ".key"

    def _leaf_reading(self, crt: str, key: str) -> tuple[str, float, str, str]:
        """Read the pair once: `(verdict, days_left, raw_stamp, iso_date)`.

        `verdict` is `ok`, `low`, `absent` or `unparseable`. The date comes out of
        `openssl x509 -enddate -noout` — the exact command
        `scripts/renew-tailnet-cert.sh:87` parses, so the guardian and the renewer
        cannot hold two readings of one leaf — and never from a Python PEM parse.

        Everything from the spawn outwards is inside one `try`, and every way out of
        it answers `unparseable`. That is deliberate: a failure to read is itself the
        fault this watch reports, so an unexpected shape from openssl costs a page,
        never silence — and silence is the failure mode this whole item exists to
        close.
        """
        if not (os.path.isfile(crt) and os.path.isfile(key)):
            # Vite needs BOTH names: `haveTs` is `fs.existsSync(crt) &&
            # fs.existsSync(key)` (web/vite.config.ts:20), so half a pair is the
            # same fact to the thing being served as no pair at all.
            return "absent", 0.0, "", ""
        try:
            proc = subprocess.run(["openssl", "x509", "-enddate", "-noout", "-in", crt],
                                  capture_output=True, timeout=10.0, check=False)
            raw = (proc.stdout or b"").decode("utf-8", "replace").strip()
            if proc.returncode != 0 or not raw.startswith("notAfter="):
                return "unparseable", 0.0, (
                    raw or f"openssl printed no notAfter= (exit {proc.returncode})"), ""
            stamp = raw[len("notAfter="):]
            try:
                # openssl prints GMT, and `%Z` on a box whose own `time.tzname` is PST
                # leaves the result naive — so the zone is asserted, not looked up.
                # `tests/test_renew_tailnet_cert.py:163` parses this same string the
                # same way, which is what keeps the two readers honest with each other.
                end = datetime.strptime(stamp, "%b %d %H:%M:%S %Y %Z").replace(
                    tzinfo=timezone.utc)
            except ValueError:
                return "unparseable", 0.0, stamp, ""
            days = (end - datetime.now(timezone.utc)).total_seconds() / 86400.0
            iso = end.date().isoformat()
            if days > policy.TAILNET_LEAF_MIN_DAYS_LEFT:
                return "ok", days, stamp, iso
            return "low", days, stamp, iso
        except Exception as exc:  # noqa: BLE001 — an unreadable leaf IS the fault, so say it
            log(f"tailnet leaf: notAfter could not be read: {type(exc).__name__}: {exc}")
            return "unparseable", 0.0, f"{type(exc).__name__}: {exc}", ""

    def check_cert_expiry(self, leaf_crt: str | None = None) -> None:
        """Alarm when the tailnet TLS leaf Vite prefers is close to expiry, gone, or
        unreadable — the alarm #1727's own design left with no owner.

        That item ruled that a refused mint's non-zero exit is the only signal, on the
        reasoning that `systemctl --user --failed` and the journal are readable. They
        are; by nobody. So the sequence that was designed to be safe is silent: from
        the day the 14-day window opens, every daily run of
        `scripts/renew-tailnet-cert.sh` may exit 1 for a month, and the first evidence
        is a tailnet-wide TLS failure — with `web/vite.config.ts` selecting the leaf by
        `fs.existsSync` rather than by validity, so the dead pair is served right up
        until then. #1416 fixed the same class of hole (a periodic job that fails
        quietly) with a guardian poller and a named threshold rather than a new timer,
        and this is that shape applied here.

        Placed with `check_vault`/`check_data`, above the `infra_down`, `broken` and
        `paused` early returns in `tick()`, for the reason their comment already
        gives: a check seated below those returns does not run in the states where
        things are going wrong — and a certificate's clock runs during a pause, which
        no other watch here has to say about itself.

        Never raises into the tick: an unreadable cert directory, a missing openssl,
        or a leaf that will not parse all cost an alarm, never the tick after it.
        """
        try:
            crt, key = self._tailnet_leaf_pair(leaf_crt)
            verdict, days, stamp, iso = self._leaf_reading(crt, key)
        except Exception as exc:  # noqa: BLE001 — same rule as the watches around it
            log(f"tailnet leaf check failed (continuing): {type(exc).__name__}: {exc}")
            return

        if verdict == "ok":
            if self._cert_leaf_alarm is not None:
                self._cert_leaf_alarm = None
                self._notify("resolve", CERT_LEAF_ALERT_TITLE,
                             f"the tailnet leaf reads notAfter={stamp} ({iso}) again, "
                             f"{days:.1f} days out — past the "
                             f"{policy.TAILNET_LEAF_MIN_DAYS_LEFT}-day floor")
            return

        if self._cert_leaf_alarm == verdict:
            # Same reading as the one already paging. A change of verdict is new
            # information and speaks again; a repeat of it is not.
            return
        self._cert_leaf_alarm = verdict

        if verdict == "low":
            body = (
                f"The tailnet leaf `{crt}` reads\n"
                f"  notAfter={stamp}  ({iso}, {days:.1f} days left)\n"
                f"which is at or inside the {policy.TAILNET_LEAF_MIN_DAYS_LEFT}-day "
                "floor, `TAILNET_LEAF_MIN_DAYS_LEFT` in "
                "`agent-services/guardian/policy.py`.\n\n"
                "The renewer should have replaced it before now: its window opens at "
                "14 days (`CERT_RENEW_WINDOW_DAYS` in "
                "`scripts/renew-tailnet-cert.sh`), so at least one daily run has had "
                "its chance and this leaf is still standing — which means that run "
                "did not succeed. " + CERT_LEAF_RENEW_READOUT
            )
        else:
            which = (f"Neither `{crt}` nor `{key}` is there to read" if verdict == "absent"
                     else f"`openssl x509` cannot read a leaf from `{crt}` — it said: {stamp}")
            body = (
                f"The tailnet leaf that `web/vite.config.ts` prefers cannot be read: "
                f"{which}.\n\n" + CERT_LEAF_ABSENT_CAUSES + "\n\n" + CERT_LEAF_RENEW_READOUT
            )
            if verdict == "unparseable":
                # Say so rather than let the two causes above read as a guess: a file
                # is present, so the pair was neither never-minted nor quarantined.
                body += ("\n\nA file IS present at that path, so neither cause fits it "
                         "exactly and the likeliest is a mint that wrote the pair "
                         "partially. The script publishes a pair only by renaming a "
                         "staged one that parses and has a later notAfter, so a "
                         "half-written name here means that publish was interrupted.")
        self.alert("error", CERT_LEAF_ALERT_TITLE, body)

    # ── worker-pool silence ────────────────────────────────────────────
    def check_pool(self, snap: dict) -> None:
        """Alarm when the worker pool is not running while the backend answers
        ok (`poolwatch.py`). This is the alarm the pool cannot host: since #1682
        the dispatch and fleet watches live inside `WorkerPool._scheduler_loop`,
        so the routes that stop that loop — `workers.enabled: false` at boot,
        `POST /api/workers/enable {"enabled": false}` — stop the reporting of the
        problem along with the work.

        Placed with `check_vault`/`check_data`, above the `infra_down`, `broken`
        and `paused` early returns in `tick()`, for the reason their comment
        already gives: a check seated below those returns is a check that does not
        run in the states where things are going wrong.

        Fan-out is the existing one — `self.alert` → notifier → `ALERT.md`, the
        ledger and the daily note. The watermark that bounds the repeat is on disk
        in `gdir`, not in `_alert_seen`, because the silence outlives a guardian
        restart and that dict does not.
        """
        try:
            report = self.pool.tick(snap.get("backend_health"))
        except Exception as exc:  # noqa: BLE001 — same rule as the watches above
            log(f"poolwatch failed (continuing): {exc}")
            return
        alert = report.get("alert")
        if alert:
            self.alert(alert["level"], alert["title"], alert["body"],
                       evidence=alert["evidence"])
        elif report.get("reason") == "running":
            # The condition cleared, so the retraction goes on the surface the
            # alarm used (#1536). `resolve` is idempotent and writes nothing when
            # no section of ours is open, so the healthy tick after the first is
            # silent — and a pool that was never reported cannot be un-reported.
            self._notify("resolve",
                poolwatch.ALERT_TITLE,
                "the worker pool reports running on the latest check — the "
                "instructions above are stale, nothing further to enable")

    def check_voice_loss(self) -> None:
        """Escalate `voice-loss.md` into one coalesced backlog item (`voiceloss.py`).

        Placed with `check_pool`/`check_tmp`, above the `infra_down`, `broken` and
        `paused` early returns, for the reason their comment already gives and the
        one this item names: the record most often exists because the speaker died
        during an outage, so a check seated below those returns would escalate it
        only when the stack looked healthy — which for this incident is never.

        Fan-out is the board, not `self.alert`: the alert already went out on five
        reliable channels and the sixth is the thing that failed. The watermark is
        the cursor on disk in `gdir`, not an attribute, so a guardian restart does
        not re-file an incident the board already carries. The log line names only
        the outcomes a human would want to see: `no-record` and `unchanged` are
        every healthy tick, and a tick is 5 seconds.
        """
        try:
            report = self.voiceloss.tick()
        except Exception as exc:  # noqa: BLE001 — same rule as the watches above
            log(f"voiceloss failed (continuing): {exc}")
            return
        reason = report.get("reason")
        if reason in ("created", "refreshed", "closed-suppressed"):
            after = (f", follows closed #{report['follows_closed']}"
                     if report.get("follows_closed") is not None else "")
            log(f"voice-loss escalation {reason}: backlog #{report.get('item_id')} "
                f"(occurrences {report.get('occurrences')}{after})")

    def check_window_staleness(self) -> None:
        """Page when the weekly measurement windows stop committing a day (#4695).

        `windowwatch.py` reads the injection-canary corpus as HEAD sees it. Both weekly
        fires since 2026-11-09 failed and nothing on this box noticed: 2026-11-16 ran its
        full 59 minutes and then had its commit refused, leaving the rows in the checkout's
        INDEX where `git show HEAD:` cannot see them, and 2026-11-23 exited 2 one second in
        on a held dispatch pool — and `check-unit-enabledness.sh`, the only unit-facing check
        that exists, asks only whether the timer is enabled, which both timers were.

        Placed with `check_tmp`/`check_voice_loss`, above the `infra_down`, `broken` and
        `paused` early returns, for the reason their comments give: a window that stops
        landing is most likely a window that collided with a hold or a degraded stack, which
        is precisely the state those returns skip.

        Fan-out is the existing one — `self.alert` → notifier → `ALERT.md`, the ledger and
        the daily note — because the finding is that nobody read the journal, and the daily
        note is the surface a human reads. The retraction goes on that SAME surface
        (#1536), so the Monday that finally lands un-states the alarm the missed Mondays
        raised.

        No new constant or config key lives here for the staleness verdict: the bound is
        `windowwatch.WINDOW_STALE_MAX_AGE_DAYS`, one measurement with one threshold
        (#4413's shape), and the read is hourly rather than every 5-second tick because the
        thing it ages moves weekly and the read is a `git show`. A read that raises costs
        this check, never the tick.

        The same hourly gate also carries the pre-fire hold notice (#4857), on its OWN title
        and its OWN latch, appended below rather than folded into the verdict above: a stale
        corpus and a hold that is about to eat next Monday's slot are two incidents that
        clear at different times, and `_notify("resolve", …)` closes an incident by its exact
        title — sharing one would let a lifted hold close an open staleness incident.
        """
        now = time.time()
        if now - getattr(self, "_window_stale_checked_at", 0.0) < windowwatch.CHECK_INTERVAL_S:
            return
        self._window_stale_checked_at = now
        try:
            # The guardian's OWN `--repo`, never a re-derived path: the corpus and the timer
            # globs are read from the tree this process was told to watch, which in
            # production is `/home/alansrobotlab/lloyd` (`agent-services/systemd/
            # lloyd-guardian.service`) and in a test home is that test's `tmp_path`. A check
            # that read a hard-coded root instead alarmed from a fixture's tick about a
            # checkout the fixture never built — its first run took `alerts[0]` and a
            # coalesced daily-note section from five nodes in two files that are about
            # something else entirely, which is the same class of damage #4569's
            # `check_cert_expiry` note in `tests/test_guardian_predicates.py` records.
            st = windowwatch.state(tree=self.repo, now=now)
        except Exception as exc:  # noqa: BLE001 — same rule as the watches above
            log(f"windowwatch failed (continuing): {exc}")
            return
        self._window_stale_read = st["over"]
        if st["alert"]:
            was_open = getattr(self, "_window_stale_open", False)
            self._window_stale_open = True
            # `coalesce=True` is not decoration. This check re-reads hourly and stays
            # stale for as long as the corpus is stale — 20 days on the state #4695 was
            # filed on — so an uncoalesced alert would append a fresh daily-note section
            # every hour for the same incident, and `_daily_open_at` would never answer
            # None for it, which is the condition `resolve` needs to seal one. One
            # incident, one section, one `cleared:` line (`tests/test_guardian_alert_retraction.py`).
            self.alert("warn", windowwatch.ALERT_TITLE, st["alert"],
                       evidence=st["evidence"], coalesce=True)
            if not was_open:
                log(f"window corpus stale: {st['evidence']}")
        elif getattr(self, "_window_stale_open", False):
            # The condition cleared. Same measured value as the alarm, because the guard
            # that pages must be the guard that retracts (#1536).
            self._window_stale_open = False
            self._notify("resolve", windowwatch.ALERT_TITLE, windowwatch.clear_body(st))
            log(f"window corpus cleared: newest committed day {st['day']} "
                f"(age {st['age_days']}d)")

        # ── the pre-fire hold notice (#4857) ─────────────────────────────────
        # A separate reading on the same hourly gate, on its own title and its own latch.
        # Warn-only by the item's bounds: it releases nothing, extends nothing, defers
        # nothing, and adds no make-up fire. `st["units"]` is passed in rather than
        # re-globbed — same tree, same tick, and the two readings must never disagree about
        # who owes a window. It spawns `systemctl` only when a hold is live, so an ordinary
        # week adds zero subprocesses to this tick.
        try:
            pf = windowwatch.prefire_state(tree=self.repo, now=now, units=st["units"])
        except Exception as exc:  # noqa: BLE001 — a read costs the notice, never the tick
            log(f"window pre-fire read failed (continuing): {exc}")
            return
        if pf["notice"]:
            was_open = getattr(self, "_window_prefire_open", False)
            self._window_prefire_open = True
            # `coalesce=True` for the same reason the staleness alert takes it: this re-reads
            # hourly and the condition persists until either the hold lifts or the fire is
            # consumed, so one incident must stay one daily-note section.
            self.alert("warn", windowwatch.PREFIRE_ALERT_TITLE, pf["notice"],
                       evidence=pf["evidence"], coalesce=True)
            if not was_open:
                log(f"window slot about to be consumed by a hold: {pf['evidence']}")
        elif getattr(self, "_window_prefire_open", False):
            # Cleared — the hold lifted, or its declared release lands before the slot. Which
            # of those the body may claim is `pf["fires"]`'s business, not this branch's:
            # `prefire_clear_body` prints the two-read verification (#1536) only where
            # `next_fires()` actually ran and says so plainly where it did not (#5353). The
            # OTHER latch is left exactly as it was.
            self._window_prefire_open = False
            self._notify("resolve", windowwatch.PREFIRE_ALERT_TITLE,
                         windowwatch.prefire_clear_body(pf))
            log("window pre-fire hold notice cleared")

    # ── memory-pressure evidence ───────────────────────────────────────
    def check_memory(self) -> None:
        """Record who holds the memory while pressure builds toward an oomd
        kill of the stack (`memwatch.py`). Evidence only: it acts on nothing
        and never raises into the tick."""
        try:
            path = self.mem.tick()
        except Exception as exc:  # noqa: BLE001
            log(f"memwatch failed (continuing): {exc}")
            return
        if path:
            log(f"memory pressure snapshot: {path}")

    # ── /tmp headroom ──────────────────────────────────────────────────
    def check_tmp(self) -> None:
        """Alert before /tmp's fixed inode budget runs out (`tmpwatch.py`).

        Both tree deletions happened with /tmp at 100% of its inodes, where
        every mkdir fails while `df -h` reads healthy. Latched in memory: one
        alert per crossing, one on escalation to critical, one clear below 70%.
        Deletes nothing and never raises into the tick."""
        try:
            action, level, body = self.tmp.tick()
        except Exception as exc:  # noqa: BLE001
            log(f"tmpwatch failed (continuing): {exc}")
            return
        if action == "alert":
            log(f"TMP HEADROOM ({level}): {body.splitlines()[0]}")
            self._notify("alert", level, tmpwatch.ALERT_TITLE, body, coalesce=True)
        elif action == "resolve":
            log(f"tmp headroom recovered: {body}")
            self._notify("resolve", tmpwatch.ALERT_TITLE, body)

    # ── vault tripwire ─────────────────────────────────────────────────
    def check_vault(self) -> None:
        """Trip on a mass deletion of the vault: stop sync, pause workers,
        halt promotions, keep evidence, alert. Also ask the vault's own backup
        repository how old its newest commit is, the layer the tripwire cannot
        watch (#3132). Never raises into the tick."""
        self._vault_snapshot_stream(time.time())
        try:
            why, snap = self.vault.tick()
        except Exception as exc:  # noqa: BLE001
            log(f"vaultwatch failed (continuing): {exc}")
            return
        if not why:
            # Nothing tripped on THIS measurement, which is also the only tick that
            # can close an alarm an earlier one raised (#3106). The snapshot `tick()`
            # just took is handed over, so the clear condition is judged on a real
            # reading of this root rather than on a second walk of it.
            self._retract_tripwire_alert(self.vault, VAULT_TRIP_ALERT_TITLE, snap)
            return
        log(f"VAULT TRIPWIRE: {why}")
        stamp = time.strftime("%Y%m%d_%H%M%S")
        # The marker goes down FIRST: supervisord autorestarts a program that
        # dies, and `start-obsidian-sync.sh` refuses while the marker exists —
        # so even a sync that comes back before the stop below is gated.
        actions: dict = {"evidence": None}
        try:
            self.vault.trip(why, snap, actions)
        except vaultwatch.TripSupersededByClear as exc:
            # A `vaultwatch.py clear` replaced the baseline this judgement was made
            # against, between the walk and this write (#4368). The tick ENDS here:
            # no sync stop, no pool pause, no halt, no ledger row, no alert — every
            # one of those is an effect on the live fleet for a loss a human has just
            # certified away, and none of them can be un-taken afterwards. The
            # `OSError` below is NOT this: an unwritable marker never once meant the
            # loss was unreal, so that branch logs and carries on halting.
            log(f"VAULT TRIPWIRE abandoned: {exc}")
            # #4454: the line above goes to stdout, which systemd hands to journald, and the
            # journal's retention is size-driven — measured 2026-11-20, nothing older than
            # 2026-10-16 survived, with every retention key in journald.conf commented out.
            # So "did the guard fire?" was answerable only inside that window, which is how
            # #4368's owed entry is still un-settled months on. One row on the automod ledger
            # — the file `scripts/automod/state.py:ledger_rows_merged` reads with its monthly
            # rotations — and the effect taken stays exactly nothing. It is named
            # `vault_trip_abandoned`, not `vault_tripwire`, so the trip-row readers keep their
            # meaning: a row of THIS name is the guard declining to act, and always will be.
            gstate.append_event(self.state.ledger, {
                "event": "vault_trip_abandoned", "reason": str(exc),
                "state_file": getattr(exc, "state_file", None),
                "watch": self.vault.what})
            return
        except OSError as exc:
            log(f"could not write vault marker: {exc}")
        actions["sync"] = self._stop_sync()
        actions["workers"] = self._pause_workers(VAULT_TRIP_ACTOR)
        try:
            self.state.set_halted(f"vault tripwire: {why}")
            actions["promotions"] = "halted"
        except Exception as exc:  # noqa: BLE001
            actions["promotions"] = f"halt failed: {exc}"
        actions["evidence"] = self._vault_evidence(stamp)
        try:
            marker = self.vault.trip(why, snap, actions)
        except (OSError, vaultwatch.TripSupersededByClear):
            # Past this point the effects are FACTS, not intentions: sync is stopped,
            # the pool is paused, promotions are halted. A marker that cannot be
            # written, or that a `clear` unlinked in the millisecond after the first
            # one went down, does not undo a single one of them — so the alert still
            # goes out, and `marker` is only where it would have been. Silence here is
            # the failure #4368 clause 3 is about: a halted fleet with no record.
            marker = self.vault.marker
        before = self.vault.history[-1].total if self.vault.history else "?"
        after = snap.total if snap else "missing"
        gstate.append_event(self.state.ledger, {"event": "vault_tripwire", "reason": why,
                                                "files_before": before, "files_after": after,
                                                "actions": actions})
        # `coalesce=True` is what makes this alert retractable at all, not a tidier
        # note: `_vault_note` writes a non-coalesced section WITHOUT
        # `notify.DAILY_STILL_OPEN`, `_daily_open_at` calls a section open only while
        # its body ends with that marker, and `resolve` seals only what it finds open —
        # so an uncoalesced section is a block of imperative restore instructions that
        # no retraction can ever reach, and `resolve` returns True over it (#1590).
        # #2221 clause 3 made the same argument for the supervisord alert.
        self.alert(
            "critical", VAULT_TRIP_ALERT_TITLE,
            f"{why}\n\nFiles: {before} → {after}.\n"
            f"Obsidian Sync: {actions['sync']}\nWorker pool: {actions['workers']}\n"
            f"Promotions: {actions['promotions']}\nEvidence (process list at the "
            f"moment it tripped): {actions['evidence']}\n\n"
            "Restore from a snapshot into a side directory with "
            "`~/lloyd/scripts/backup/restore-vault.sh` (never in place), check it, "
            "swap it in, then clear the tripwire with\n"
            # `policy.published_watchdog_script`, not `vaultwatch.__file__`: an alert body
            # is a directive, and the tree this process loaded its module from is a round's
            # worktree exactly when the alarm is a fixture's — which is the tree that gets
            # deleted, taking the command with it (#3795).
            f"  /usr/bin/python3 {policy.published_watchdog_script(vaultwatch.__file__)} clear\n"
            f"Sync will not start until then. Marker: {marker}",
            coalesce=True)

    def _vault_snapshot_stream(self, now: float) -> None:
        """Is the vault's git snapshot still arriving? #3078 priced the bound
        (`vaultwatch.SNAPSHOT_MAX_AGE_SECONDS`, 3 h = twelve missed 15-minute
        cycles) and wrote the reading (`snapshot_age_state`), and #3132 seats that
        reading on the tick that can act on it — the way #1416 seats
        `datawatch.snapshot_report` inside `check_data`.

        The reading needed a caller because every way this layer stops is silent.
        `backup-vault.sh` refuses with `exit 0`, `lloyd-vault-backup.timer` is a
        `Type=oneshot` that reports success over a refusal, and the tripwire is
        watching the wrong thing: it guards the vault, and a vault nobody is
        copying away looks untouched. That is exactly 2026-10-16→10-20 — unit
        enabled, firing on schedule, 370 runs each exiting 128, and no reader of
        the result.

        Three properties, all inherited from the data twin rather than invented
        here: throttled to `policy.SNAPSHOT_CHECK_SECONDS`, so a standing condition
        is a 15-minute alarm and not a 5-second one; muted while the vault tripwire
        is set, because `backup-vault.sh` refuses to snapshot while that marker
        exists and exits 0, making a frozen HEAD mid-incident the intended
        behaviour and the trip's critical page the one already raised; and read as
        a function rather than by shelling out to the CLI, because the verdict has
        to land in `self.alert`'s fan-out — a printed-only verdict is one nobody
        reads after the window closes, and the CLI's exit code has no caller in this
        tree either.

        There is deliberately no third guard for "this box has no vault", the way
        the data twin checks its root marker: `evaluate` answers `the vault root is
        missing` for a root that is not there whatever the history says, that trip
        writes the marker, and the mute above is what keeps such a box from a second
        page for the same absence.

        A fresh reading also RETRACTS this title — see the `resolve` below, which is
        what turns the section this method appends from a standing instruction to
        restore a healthy tree into a record of an outage that ended (#3882).

        Never raises. The vault half of the tick exists to stop sync within one
        tick of a wipe, and a backup reading may not cost that.
        """
        if (now - self._vault_snapshots_checked_at < policy.SNAPSHOT_CHECK_SECONDS
                or self.vault.tripped()):
            return
        self._vault_snapshots_checked_at = now
        repo = vaultwatch.snapshot_repo()
        try:
            state = vaultwatch.snapshot_age_state(repo,
                                                  vaultwatch.SNAPSHOT_MAX_AGE_SECONDS)
        except Exception as exc:  # noqa: BLE001
            log(f"vaultwatch snapshot check failed (continuing): {exc}")
            return
        if not state.get("owned", True):
            # A repository outside `vaultwatch.snapshot_owner_dir()` is not the vault's
            # off-vault copy, so its age is not a fact about this vault and this title
            # is not a sentence about it. `memory/2026-10-21.md` carries three sections
            # that said otherwise — three hours of a stale HEAD in
            # `~/lloyd-work/.t/nonexistent-vault.git`, ordered at a reader to run
            # `restore-vault.sh`, because one caller could set `LLOYD_VAULT_BACKUP_REPO`
            # while the alert sink it wrote to was a fixed literal. The literal has
            # since followed the environment (#3149 clause 1); this is the half that
            # bounds the subject as well as the destination (#3149 clause 3).
            #
            # Journalled, not silent: an override pointing somewhere else is a
            # misconfiguration worth one line, and muting the page is not the same as
            # muting the record. A stale HEAD in the repo the backup stream DOES own
            # still alerts below, with its sha, its age and the bound it crossed.
            log(f"vault snapshot check: {repo} is not under "
                f"{vaultwatch.snapshot_owner_dir()}, so it is not the vault's backup; "
                "no alert raised")
            return
        if state["fresh"]:
            # The now-healthy branch this leg never had (#3882 clause 2). #3132
            # deliberately omitted one — "a snapshot alarm crossing back to fresh
            # closes nothing, the next fresh reading is simply quiet" — reading
            # #3106's rule as an exclusion. Quiet is not closed: at filing, three
            # sections of this title still stood uncleared in
            # `~/obsidian/memory/2026-11-04.md`, each one still ordering a reader to
            # run `restore-vault.sh`, over a stream that delivered 276 commits in the
            # three days they had been standing.
            #
            # Two stacked causes, and clause 1 is the deeper one. An uncoalesced
            # section is written WITHOUT `notify.DAILY_STILL_OPEN`, `_daily_open_at`
            # calls a section open only while that marker stands, and `resolve` seals
            # only what it finds open — so a `resolve` call alone would have answered
            # True over those three blocks and changed nothing (#2221 clause 3's
            # finding, arriving in a different family). Both halves are pinned by
            # `tests/test_guardian_alert_retraction.py`.
            #
            # The reading is the alert's own — same repo, same bound, same process —
            # which is what makes this #3106's rule satisfied rather than evaded: a
            # measured clear condition, measured by the guard that owns the title. It
            # is reachable only from a reading that is BOTH fresh and owned, because
            # the two returns above refuse a repository outside
            # `snapshot_owner_dir()` and one that would not answer before this line is
            # ever reached, so no seal here can speak for a tree this check did not
            # measure (#3149's rule, applied now to the retracting side as well as the
            # raising one). The title is NOT added to `reconcile_stranded_alert`'s
            # map: that map is for a cause a restarted process cannot otherwise
            # recover, and this leg measures its subject every
            # `policy.SNAPSHOT_CHECK_SECONDS` whether or not it raised the page.
            self._notify("resolve",
                VAULT_SNAPSHOT_ALERT_TITLE,
                f"{state['text']}, inside the "
                f"{state['max_age'] / 3600.0:g} h limit — the same reading this alarm "
                "is raised from, so the restore instructions above are stale. This "
                "check restores nothing and rewrites no backup; it only retires the "
                "page the reading that follows an outage always produces.")
            return
        self.alert(
            "error", VAULT_SNAPSHOT_ALERT_TITLE,
            f"{state['text']}.\n\n"
            f"{repo} is the vault's only copy outside the vault: "
            "`~/lloyd/scripts/backup/backup-vault.sh` commits the whole vault to it "
            "every 15 minutes from `lloyd-vault-backup.timer`. Every way that stream "
            "can stop is silent — a refusal exits 0 so the timer never flaps, "
            "`Type=oneshot` reports success over it, and pruning never deletes the "
            "newest commit, so the ages of that commit and of the script's per-run "
            "beat file (`lloyd-last-count`, re-written on every delivery, changed "
            "vault or not) are the only evidence left that the timer is delivering "
            "at all — and this page fires only when every age either artifact holds "
            "is past the bound, so an unchanged vault over a live producer stays "
            "quiet (#3184). Disabled, masked, never armed, a box "
            "asleep through the cycle, a full disk or a vault that shrank below its "
            "last healthy measurement all read the same from here. What the runs "
            "said is in the journal:\n"
            "  journalctl --user -u lloyd-vault-backup.service -n 40 --no-pager\n"
            "The same reading, and the same bound, from a shell:\n"
            # The 2026-11-04 line: three copies of this one, each naming
            # `~/lloyd-work/SM_20261104_123801/…/vaultwatch.py`, written by a process whose
            # `vaultwatch` resolved into that round and unrecoverable now it is cleaned.
            # Same rule as the tripwire body above (#3795).
            f"  /usr/bin/python3 {policy.published_watchdog_script(vaultwatch.__file__)} status\n"
            "Restore into a side directory with "
            "`~/lloyd/scripts/backup/restore-vault.sh <rev> <dest>` — never over the "
            "live vault — and check the tripwire marker before believing a stall: "
            "this alarm is muted while it is set, because the script refuses to "
            "snapshot during an incident.",
            # Not decoration, and not the fold's reason (though #3793's one-body-a-day
            # property comes with it): the marker `notify.DAILY_STILL_OPEN` is what
            # `_daily_open_at` calls an open section, so without this keyword the
            # `resolve` above has nothing to seal and answers True over the block —
            # the exact state `memory/2026-11-04.md` was found in, three sections of
            # a restore directive no retraction could reach (#3882 clause 1).
            coalesce=True)

    # ── data-root tripwire ─────────────────────────────────────────────
    def _runtime_data_incident(self, now: float) -> None:
        """One stray check: raise the alert, or retract it, for this tick.

        Split out of `check_data` so the incident's two edges are testable without
        booting a supervisor, a probe set and a rollback history — `check_data`
        calls this unmodified on the same tick it always did (#1536).

        The body is built here, from an `lstat` taken on this same call, and the
        window it may cite runs from the previous call of *this* method — recorded
        on the way in, so an alert can never print an interval it did not observe
        (#2057 clauses 1 and 4). Read with `getattr` because the tests build a
        `Guardian` with `__new__`; a first check has no previous one and says so
        rather than inventing a bound.

        Three outcomes, not two (#2056). A check either measures the tree or it does
        not, and the failure case used to be folded into the empty-set case: the
        `except` substituted `strays = []`, `elif not strays:` accepted that
        substitution as a measurement, and `resolve` sealed an incident the alert
        branch was re-raising an hour later. `memory/2026-10-02.md` is the record —
        three sections under this one title, two of them ending `cleared:`, against
        `journalctl --user -u lloyd-guardian` ALERT lines for the same title at
        01:48:27, 02:48:29 and 03:48:32 naming `workers.db`, whose inode has birth =
        ctime = mtime 2026-10-02 01:01:36.605 and never moved. The spurious seal is
        also why `coalesce` left three sections for one incident: `_daily_open_at`
        returns an open section only while it still ends in the still-open marker, and
        a clear had already replaced it.

        #2110 is the other half of the same sentence. A clear has always been allowed to
        say only one thing — "nothing further to move" — which is what a tree the
        guardian itself emptied would also say, and what the tree's `workers.db` was told
        when it was found gone with nothing in any journal having moved it. The retraction
        now carries the one fact this method actually holds: did THIS process move
        anything, or not. `moved` is therefore bound above the branch that fills it — the
        retraction is reachable on the SAME tick as a move that emptied the tree (the
        `strays = [...]` filter below and the `elif not strays and not shadows:` after it
        are one tick), and a local read only in the retraction would be an unbound name on
        that path.

        #3109 adds a second root to the same check, and it is a second root rather than a
        second name in the same scan because nothing above can see it: `stray_in_tree`
        enumerates git's untracked entries and the data root is not a repository, so a
        0-byte `kg.sqlite` sitting in `~/lloyd-data` beside the populated
        `_pipeline/vault-derived/kg.sqlite` the code actually opens is invisible to a
        check that only walks the code tree — and an empty SQLite file answers a count
        with 0 instead of failing, which is the 2026-08-23/24 "the KG is empty" class. The
        two halves share this one title and one coalesced section because
        `Guardian.alert` suppresses a same-title repeat within 900 s and the check runs
        hourly: two calls would deliver one body and log the other away. What they do NOT
        share is the response — the tree's residue gets moved, the data root's is named
        for a person, `needs_human=True`, and neither file is touched here.
        """
        # `measured` is a flag rather than a sentinel value in `strays` because the
        # absence of a measurement must not be expressible as either a finding or an
        # all-clear. Set after the call, so an exception anywhere inside the detector
        # leaves it False.
        # Bound here, not inside the branch that fills it, for the reason in the
        # docstring: the retraction at the bottom has to say which of the two states it
        # is in, and a move that empties the tree reaches that retraction on THIS tick.
        moved: list[tuple[str, str]] = []
        measured = False
        try:
            strays = datawatch.stray_in_tree(policy.REPO)
            measured = True
        except Exception as exc:  # noqa: BLE001
            log(f"stray check failed (continuing): {exc}")
        prev_check = getattr(self, "_strays_prev_check_at", None)
        # Recorded on a failed check too: the window is "since the last time this
        # check ran", and the next check may only claim what has happened since then.
        self._strays_prev_check_at = now
        if not measured:
            # Neither edge speaks. Not an alarm, because an alarm asserts "these paths
            # exist" about a tree this check did not read, and not a clearance, which
            # asserts the same thing negatively — #1541 closed the name-list leg of
            # that reasoning on 2026-09-29 and this is the other leg. The section keeps
            # its `_(still open on the next check)_` marker, which is the true state of
            # the record: an open incident whose last measurement failed. The reason is
            # in the log line above.
            return
        # The data root's half of the same hazard (#3109): a 0-byte database inside
        # `datawatch.DATA_ROOT` whose name is populated elsewhere under that root. The
        # code-tree scan above cannot see it — `stray_in_tree`'s candidates are git's
        # untracked entries and the data root is not a repo — and neither can the move
        # below, which is scoped to the tree. Measured separately and never moved: the
        # tree's residue gets relocated because an in-tree stray is git-ignored cruft,
        # while a file under the data root is a person's call.
        #
        # A raise here claims nothing in either direction, which is #2056's rule read
        # from the other side: `data_root_shadows` refuses to answer `[]` for a root it
        # could not walk, precisely so this leg cannot mistake "unreadable" for "clean"
        # and retract a section that is still true.
        shadows: list[dict] = []
        shadow_measured = False
        shadow_root = datawatch.DATA_ROOT
        try:
            shadows = datawatch.data_root_shadows(shadow_root, policy.REPO, now)
            shadow_measured = True
        except Exception as exc:  # noqa: BLE001
            log(f"data-root shadow check failed (continuing): {exc}")
        # ── new names at the data root's top level (#3210) ──────────────────────────
        # Measured BEFORE the quarantine below, and clause 2 of the item pins that order as
        # an index inside this method: a scan that is report-only has to be provably
        # ordered ahead of the tree's one move rather than merely written earlier in the
        # file, because the file's order is exactly what a later refactor rearranges.
        #
        # It is a separate condition with a separate heading, not a fourth arm of the
        # shadow check: `data_root_shadows` is a same-basename pairing over a bounded
        # depth walk, and an unpaired new-name rule bolted onto it would fight its whole
        # structure. `false` and `sqlite3` are invisible to that leg one step before its
        # pairing test — the walk drops every name without a database suffix — so this
        # scan starts from the top level's name set with no suffix filter at all.
        arrivals: list[dict] = []
        arrivals_measured = False
        arrivals_baselined = False
        arrivals_error = ""
        arrivals_files: dict[str, float] = {}
        # Names the arrivals journal holds and this scan does not, taken from the
        # baseline write below (#3584). Empty until a persist has actually run, which is
        # also what keeps a disarmed pass from reporting a departure it never recorded.
        departed: list[dict] = []
        # `policy.GUARDIAN_STATE` is read HERE and not at import because it is the seam the
        # incident harnesses patch: an hourly leg that persists has to be pointable at the
        # test's own directory, or a unit test writes its baseline into the live guardian's
        # state and the next real tick arms against a name set some test invented.
        arrivals_state = Path(policy.GUARDIAN_STATE)
        try:
            _seen = datawatch.read_arrivals_baseline(arrivals_state, datawatch.DATA_ROOT)
            arrivals_files = datawatch.top_level_regular_files(datawatch.DATA_ROOT)
            arrivals = datawatch.new_top_level_names(arrivals_files, _seen, now=now)
            arrivals_measured = True
            # No baseline under THIS root: this pass records a name set and compares nothing.
            arrivals_baselined = _seen is None
        except OSError as exc:
            # The #2056 rule read from the caller's side, which is where it has teeth: the
            # scan refuses to answer "no names" for a root it could not read precisely so
            # this branch cannot mistake unreadable for clean. `arrivals_measured` stays
            # False, and the block below neither alerts nor resolves — a failure claims
            # nothing in either direction.
            arrivals_error = str(exc)[:200]
            log(f"data-root arrivals scan could not run: {arrivals_error[:120]}")
        if arrivals_measured and self.data.armed:
            # Persisted only from a pass that measured, and from the SAME snapshot the diff
            # was computed over — #2056's "one measurement, consumed by whichever edge
            # fires". Re-scanning here would advance the baseline with a name that arrived
            # between the two scans: it was absent from the set the alert was built from, so
            # it was never reported, and marking it seen loses it for good rather than for an
            # hour. A failed pass that wrote anything at all has the same defect one level
            # up: it would mark unseen names as seen and lose the arrival for the whole hour.
            #
            # And only while ARMED, which is #2056 clause 2's partition read on the persist
            # side rather than the alert side. The alert is gated on `armed`, so a pass that
            # is disarmed and advanced the baseline anyway would mark the pause's new names
            # as seen without ever reporting them: the arrival is swallowed by the pause
            # instead of closed by a person, and the tick that re-arms says nothing. A paused
            # guardian makes no statement in either direction, so it records nothing either.
            try:
                departed = datawatch.write_arrivals_baseline(arrivals_state, arrivals_files,
                                                             now, datawatch.DATA_ROOT)
            except OSError as exc:
                # The alert still goes out; a baseline that will not write means the next
                # hour re-alerts, which is the loud direction and the one to prefer.
                log(f"data-root arrivals baseline not written (continuing): {exc}")
        arrivals_report = datawatch.arrivals_alert(arrivals) if arrivals else None
        if arrivals_report and self.data.armed:
            # The scan's own flag is load-bearing, so it is checked rather than trusted:
            # a report that arrived without it must not be alerted as an action the
            # guardian could take. Then the raise itself carries the literal
            # `needs_human=True` the way #3109's shadow findings do, so the routing is
            # readable at the call and not only through a value. Its OWN title, and no
            # `resolve` from this block's alert path, so it cannot seal a shadow
            # section (#3124).
            if not arrivals_report.get("needs_human"):
                log("data-root arrivals report arrived without needs_human; alerting "
                    "as a human decision anyway")
            # ONE `self.alert` per pass, carrying the names (#3424). The repeat guard at
            # `alert()` is keyed on the title and `ALERT_REPEAT_SECONDS` is 900 s against
            # this leg's hourly cadence, so it never fires here in the ordinary case;
            # where it does, the heading about to be remembered is the heading the
            # earlier pass already remembered, and `write_arrivals_titles` keeps one copy.
            arrivals_title = arrivals_alert_title(a["name"] for a in arrivals)
            self.alert("error", arrivals_title,
                       arrivals_report["reason"] + "\n\n" + arrivals_report["evidence"],
                       evidence=arrivals_report["evidence"],
                       coalesce=True,
                       needs_human=True)
            # Remembered whether or not this pass's toast survived the repeat guard: the
            # surfaces that have to be retracted are the daily-note section and ALERT.md,
            # and the only record that a name-carrying heading is standing there is this
            # list. A write that fails costs a retried no-op next hour, not a lost
            # arrival, so it is logged and not raised.
            try:
                datawatch.write_arrivals_titles(
                    arrivals_state,
                    [*datawatch.read_arrivals_titles(arrivals_state), arrivals_title])
            except OSError as exc:
                log(f"data-root arrivals heading list not written (continuing): {exc}")
        elif (arrivals_measured and not arrivals_baselined and not arrivals
                and self.data.armed):
            # Only a pass that COMPARED two name sets retracts, and only this leg's own
            # heading. The pass that armed has read the root but compared it to nothing, so
            # "no new name at the data root's top level" would be a verdict about a
            # comparison it did not perform — the shape of instrument that reads its own
            # missing input and reports anyway. It stays silent in both directions, and the
            # hour that follows is when it first earns a statement; `resolve` writes nothing
            # unless one of our sections is actually open, so a section left by a previous
            # process waits an hour, not longer.
            #
            # The all-clear walks every heading this incident can be standing under, not
            # one constant (#3424, on #3124's rule that resolving one heading and leaving
            # another standing is the bug). The heading carries names now, so a pass that
            # alerted on `false` and a pass that alerted on `workers.db` opened two
            # sections, and retracting only the second leaves the first ordering a person
            # about a file they have already dealt with. The remembered list is the only
            # record of the name-carrying ones — ALERT.md answers "which incident is held"
            # for one slot and the daily note is not asked by anything here — and the bare
            # constant is walked too, because every arrivals heading this leg opened
            # BEFORE the title carried names is still standing under exactly that string,
            # including the one ALERT.md holds right now. Both surfaces are title-exact
            # (`_alert_file_retract` compares `# {title}`, `_daily_open_at` compares the
            # section heading), so the walk is what makes a name-carrying heading
            # retractable without giving `notify.py` a prefix mode that could seal a
            # different incident's section — the hazard #3124 found, which is why this
            # list can never contain the shadow headings: only this leg writes it.
            note = ("No new name at the data root's top level as of "
                    f"{time.strftime('%Y-%m-%d %H:%M')}. "
                    "_resolved by the next measured pass; a name this leg reported is "
                    "still yours to delete or explain — it is not moved._")
            still_open: list[str] = []
            for heading in dict.fromkeys(
                    [*datawatch.read_arrivals_titles(arrivals_state),
                     RUNTIME_DATA_ARRIVALS_ALERT_TITLE]):
                if not self._notify("resolve", heading, note):
                    still_open.append(heading)
            try:
                datawatch.write_arrivals_titles(arrivals_state, still_open)
            except OSError as exc:
                log(f"data-root arrivals heading list not written (continuing): {exc}")

        # ── names that LEFT the data root's top level (#3584) ────────────────────────
        # The same two name sets the leg above diffs for arrivals, read for the direction
        # that had no report: `departed` is what the baseline write found standing in the
        # journal and missing from this scan. Until now a disappearance was overwritten
        # out of that file on the next pass, so nothing said which tick last saw a store
        # here — the same event the quarantine reconciliation below sees from the other
        # side, a payload that moved with nobody's record of it.
        departed_report = datawatch.departures_alert(departed) if departed else None
        if departed_report and self.data.armed:
            # Its own title because it is its own condition (#3124), and the two headings
            # are each other's opposite: "a new name appeared" is false of a name that
            # left, and one section carrying both would retract whichever the next hour
            # disagreed about. The alert is the whole action — nothing here deletes, and
            # the name stays in the arrival journal as well, so the departure is a note
            # and not an instruction.
            self.alert("error", RUNTIME_DATA_DEPARTURES_ALERT_TITLE,
                       departed_report["reason"] + "\n\n" + departed_report["evidence"],
                       evidence=departed_report["evidence"],
                       coalesce=True,
                       needs_human=True)
        elif (arrivals_measured and not arrivals_baselined and not departed
                and self.data.armed):
            # The same arming rule the arrivals retraction obeys: the pass that recorded a
            # baseline compared it against nothing, so it earns no statement that nothing
            # left. `resolve` writes nothing unless this section is actually open.
            self._notify("resolve",
                RUNTIME_DATA_DEPARTURES_ALERT_TITLE,
                "No name left the data root's top level as of "
                f"{time.strftime('%Y-%m-%d %H:%M')}. "
                "_a name this leg reported as departed stays in its arrival journal; "
                "nothing was deleted, and the decision about it is still yours._")

        # ── is everything standing in the stray quarantine accounted for? (#3584) ─────
        # The stray leg's ledger row beside the payload is the only thing in this
        # repository that says where a quarantined file came from, and it is written only
        # inside a move. A payload that got there any other way — a session's `mv`, a
        # person clearing a root by hand — leaves the directory holding bytes no ledger
        # describes. That is the state ALERT.md had to describe on 2026-10-29T18:54:09-07:00
        # as a move with no record, and it is the live state of this box: the stray
        # quarantine holds a stamped payload dated that day and no ledger beside it. (The
        # directory is named by `app.data_root.QUARANTINE_DIR_RELATIVE` and reached only
        # through `policy.quarantine_dir()` — `tests/test_guardian_inert_stray.py` bans a
        # spelled-out quarantine leaf inside this directory's files, prose included, so
        # nothing here can write the route by hand.)
        #
        # Measured BEFORE the stray leg below moves anything, for the reason #3210 pinned
        # as an index inside this method: a report-only scan has to be provably ordered
        # ahead of the tree's one mover, because a destination that mover has created and
        # not yet journalled would otherwise be this check's own false alarm. Report-only
        # is load-bearing, and inherited: #3109 rules for the data root, #2110 for the
        # checkout half, and the guardian cannot know whether a payload someone set aside
        # by hand is theirs. (This span is fenced by `tests/test_guardian_datawatch.py`'s
        # arrivals-leg node, which forbids that mover's NAME between here and its own
        # `if strays:` block — so the prose above says "the stray leg", and an editor who
        # spells the function out fails a test about a different leg.)
        gaps: list[dict] = []
        gaps_measured = False
        qdir = policy.quarantine_dir(repo=policy.REPO, data_root=datawatch.DATA_ROOT)
        if qdir is None:
            # No address is not an empty quarantine. The layout could not be read, so this
            # pass measures nothing and claims nothing in either direction — the log line
            # is the whole record, and the retraction below is unreachable from here.
            log("stray quarantine ledger check skipped: the data layout gave no address")
        else:
            try:
                gaps = datawatch.quarantine_ledger_gaps(qdir)
                gaps_measured = True
            except (OSError, ValueError) as exc:
                # #2056 from the caller's side: a directory that will not be read, a
                # ledger that will not parse. `gaps_measured` stays False, so this neither
                # alerts nor retracts.
                log(f"stray quarantine ledger check could not run: {str(exc)[:120]}")
        gap_report = datawatch.quarantine_gap_alert(gaps) if gaps else None
        if gap_report and self.data.armed:
            self.alert("error", RUNTIME_DATA_QUARANTINE_LEDGER_ALERT_TITLE,
                       gap_report["reason"] + "\n\n" + gap_report["evidence"],
                       evidence=gap_report["evidence"],
                       coalesce=True,
                       needs_human=True)
        elif gaps_measured and not gaps and self.data.armed:
            # Only a pass that RECONCILED a directory retracts, and only this heading
            # (#3124: `resolve` matches headings literally). `gaps_measured` is the load
            # bearing half and it is deliberately narrower than "no findings": a directory
            # that does not exist, an address the layout would not give, and a directory
            # that would not be read all leave it False, because the sentence below is a
            # claim about a ledger and the payloads it must account for, and none of those
            # states is a reconciliation. #2056's rule from the other side: a leg that
            # could not measure has no statement to make in EITHER direction, and a check
            # that printed a clearance every hour whether or not there was anything to
            # check is a check whose clearance line means nothing. The cost is honest and
            # stated: delete the whole quarantine directory while this section is open and
            # the section stays open until a person closes it, because nothing has
            # established that its condition went away.
            #
            # `tests/test_guardian_inert_stray.py` counts the resolve calls one clean tick
            # makes and asserts they are exactly the headings of the incident that tick is
            # clearing, which is the same rule as a test: this leg may add a statement to a
            # tick only when it has something to state.
            self._notify("resolve",
                RUNTIME_DATA_QUARANTINE_LEDGER_ALERT_TITLE,
                "Every payload in the stray quarantine has a row in its ledger as of "
                f"{time.strftime('%Y-%m-%d %H:%M')}. "
                "_nothing was moved or deleted by this check._")

        if strays and self.data.armed:
            # Residue first: an empty, idle second copy of a store that lives in the
            # data root is moved there and reported as news, not as an incident — on
            # 2026-10-02 one such 0-byte `workers.db` alerted hourly for seven hours
            # and was parked on a human because a file git ignores gives a round no
            # diff to land. Whatever is left alerts exactly as before, and a tree the
            # move emptied falls through to the retraction below.
            # The destination is the data root OF THE TREE JUST SCANNED, resolved through
            # that tree's `app/data_root.py` by `resolve_move_root` — not `policy.DATA_ROOT`.
            # The constant is this process's READ-ONLY root and it always answers, falling
            # back to a literal when the resolver refuses; for a move, which creates a file
            # under the root and unlinks one from the tree, that answer is a guess (#3208).
            # A refusal is logged and the stray goes on alerting: no move, no data loss.
            move_root, _move_source, move_why = datawatch.resolve_move_root(policy.REPO)
            if move_root is None:
                log(f"stray quarantine refused (continuing): {move_why}")
            else:
                try:
                    moved.extend(datawatch.quarantine_inert(policy.REPO, strays,
                                                            move_root, now))
                except Exception as exc:  # noqa: BLE001
                    log(f"stray quarantine failed (continuing): {exc}")
            if moved:
                gone = {name for name, _ in moved}
                strays = [s for s in strays if s not in gone]
                self._notify("announce",
                    "Moved an empty stray out of the code tree",
                    "\n".join(f"{os.path.join(policy.REPO, name)} → {dest}"
                              for name, dest in moved)
                    + "\n\n0 bytes, idle, and the real store is in "
                    f"{move_root}; nothing was deleted.")
        if (strays or shadows) and self.data.armed:
            # One `alert` call per check, whatever the number of conditions reporting,
            # because `Guardian.alert` suppresses a same-title repeat inside
            # ALERT_REPEAT_SECONDS (900 s) and this check runs hourly: raising the tree
            # body and then the data-root body would deliver one of them and log the
            # other as "(suppressed repeat)" — the finding would vanish without a trace
            # every hour both are true (#1536's mechanism, aimed at a new pair of
            # conditions). So the two bodies are concatenated into the one coalesced
            # section instead, each naming the root it measured.
            #
            # `needs_human` is now `retained or shadows`, and the shadow half is
            # unconditional because that finding has no automated answer at all: the
            # file is in the data root, where moving it is the item's own definition of a
            # person's call. The tree half keeps its existing test — a set of names that
            # are not on the watch list comes with a response the reader can carry out, so
            # filing those would hand the board a decision the alert already answers
            # (#2308, and the 46 ledger rows with no board item behind them).
            body = ""
            if strays:
                body = _stray_alert_body(policy.REPO, strays, now, prev_check)
            if shadows:
                shadow_body = _shadow_alert_body(shadow_root, shadows, now)
                body = f"{body}\n\n{shadow_body}" if body else shadow_body
            retained = [n for n in strays if n in datawatch.RUNTIME_NAMES]
            # The heading is the CONDITION, and it is chosen here and nowhere else
            # (#3124): a check that found a file inside `policy.REPO` says so in today's
            # words, and one that found only a 0-byte stand-in under the data root says
            # that instead — the shared wording told the operator to go find a writer in
            # the code tree on a morning when every named file was under `~/lloyd-data`.
            # `strays` is tested first, so a check carrying BOTH keeps the code-tree
            # heading its body's first paragraph is written against, and this stays ONE
            # call whatever the number of conditions reporting: the repeat guard is keyed
            # on the title, so splitting the two conditions into two calls would deliver
            # one body and log the other away (#1536, unchanged above).
            # `measured_root` is the same `shadow_root` string this body prints and the
            # clearance below prints, handed over so the daily-note writer can notice
            # when the clearance that sealed this incident's previous section came from a
            # process on a DIFFERENT root (#3628). Nothing is newly measured and nothing
            # is newly stored: both roots were already in the note, in two sentences
            # nobody read against each other. Both conditions ride this one call, so both
            # carry it — and the value is this process's read-only `datawatch.DATA_ROOT`,
            # which is exactly the field an automod round's or a test run's process fills
            # in with its own, and so exactly the one that can disagree with the live
            # guardian's without either side being wrong.
            self.alert("error",
                       RUNTIME_DATA_ALERT_TITLE if strays
                       else RUNTIME_DATA_SHADOW_ALERT_TITLE,
                       body,
                       coalesce=True,
                       needs_human=bool(retained) or bool(shadows),
                       measured_root=shadow_root)
        elif not strays and not shadows and shadow_measured:
            # `and shadow_measured`, and it is the reason the scan above records whether
            # it ran at all: the two conditions share one coalesced section, so a shadow
            # scan that raised cannot be allowed to seal that section on the strength of a
            # tree that IS clean — the section may be holding a data-root file this check
            # failed to look at, and #2056 is exactly the story of a section closed by a
            # check that did not measure it. A stale alarm that keeps its
            # `_(still open on the next check)_` marker beats a retraction nobody can
            # justify; the tree half's stale instructions are the cheaper of the two
            # errors, and the failure is in the log line above.
            #
            # The condition cleared, so the retraction goes on the SAME surface
            # the alarm used — the acceptance half of #1536. Not gated on
            # `data.armed` the way the alert is: a guardian that paused mid-incident
            # should still close the section it opened, and `resolve` writes
            # nothing unless one of our sections is actually open. It is
            # idempotent, so the hourly all-clear after the first stays silent.
            #
            # `elif not strays and not shadows` and not a bare `else`, which is what
            # #2056 clause 2 is about: the alert fires on `(strays or shadows) and
            # self.data.armed`, and a finding held by a disarmed guardian takes neither
            # branch — a paused loop has not closed the incident, it has stopped checking
            # it, so it has earned no statement in either direction. The failed-measurement
            # case above is the third outcome and it returned before reaching here.
            #
            # `and not shadows` is the half #3109 adds, and it is the retract side of the
            # rule that made `data_root_shadows` raise instead of answering `[]`: a
            # section naming a data-root file is still true when the CODE tree is clean,
            # and retracting it on a tree-only measurement is the #2056 seal again — an
            # open incident closed by a check that never looked at it.
            #
            # The line names the root it measured because "on the latest check" is not
            # auditable by the reader who finds it a day later: the two retractions in
            # `memory/2026-10-02.md` each asserted an empty tree and neither said which
            # one, while the path the alert branch was naming an hour later was in the
            # tree both of them claimed to have walked.
            #
            # And it now says which of the two kinds of empty this is (#2110). The
            # sentence used to be a flat all-clear — "nothing further to move" — and that
            # is exactly what a tree the guardian had just emptied also looks like, so the
            # retraction could not distinguish "this loop moved it" from "it is not here
            # and this loop did not do anything". The tree's `workers.db` was found gone with
            # the shipped move path never having run, which is the case the old line
            # described as a clean bill of health.
            # Said only when the shadow scan actually measured, because the sentence
            # asserts an absence: a shadow check that raised must not buy the clearance a
            # root it never walked (#3109, and #2056's unreadable-is-not-empty again).
            #
            # And it claims ROWS, not a byte size (#3603). #3481 renamed the heading and
            # the alert body once `data_root_shadows` began answering "no row for any data
            # table, at ANY byte size", and never visited this branch — so on 2026-10-29 the
            # finding read "81,920 bytes, 0 rows in 4 tables" (`memory/2026-10-29.md:31`)
            # while the sentence sealing it, `:41`, asserted a 0-byte database: false as
            # printed, in the one line a person acts on after an incident. #3124's rule is
            # that a condition-dependent sentence may depend only on what the check
            # measured. The retired heading constant above keeps the old words because a
            # pre-#3481 section may still carry them as a TITLE, which is not a claim about
            # any file's size.
            shadow_note = (
                f", and no database with zero data rows shadowing a populated store "
                f"under {shadow_root}" if shadow_measured else "")
            if moved:
                cleared = (
                    f"no runtime stores inside the code tree of {policy.REPO}"
                    f"{shadow_note} — the "
                    f"guardian moved {len(moved)} inert file"
                    f"{'s' if len(moved) != 1 else ''} on this check "
                    f"({', '.join(name for name, _ in moved)}); the instructions above "
                    "are stale, nothing further to move")
            else:
                cleared = (
                    f"no runtime stores inside the code tree of {policy.REPO}"
                    f"{shadow_note} — absent "
                    "with no move recorded by the guardian, so the instructions above "
                    "are stale and nothing here accounts for a path that was named and "
                    "is now gone")
            # One `resolve` per heading this incident could have been opened under, not
            # one per condition the current check measured (#3124). `resolve` matches the
            # daily-note heading literally, so an all-clear that carries only today's
            # title seals today's sections and leaves a shadows-only section opened
            # before the rename standing with its `_(still open on the next check)_`
            # marker for ever — a retired heading is only retractable while some clear
            # still says its words. The line above names both roots, so it is true
            # beside either heading, and a title with no open section writes nothing: the
            # hourly all-clear after the first stays as silent as it was on one title.
            #
            # `measured_root` is this branch's own `shadow_root`, and the branch cannot be
            # reached without it having been measured (`and shadow_measured` above), so the
            # clearance is never handed a root it did not walk (#2056's rule, and #3109's
            # reason for raising instead of answering `[]`). It is the same string this
            # sentence already prints; all it adds is that the daily-note writer no longer
            # has to guess which of the paths in this line was measured (#3792). The
            # process that reaches this line from an automod round's checkout fills it in
            # with the round's `home/lloyd-data`, and that is exactly the sentence the
            # marker now says out loud instead of publishing bare.
            for _title in RUNTIME_DATA_ALERT_TITLES:
                self._notify("resolve", _title, cleared, measured_root=shadow_root)

    def check_data(self) -> None:
        """Trip on a wipe of `~/lloyd-data`: pause workers, halt promotions,
        keep evidence, alert. Hourly, also name any runtime path that came
        back into the code tree, and ask the snapshot directory how old its
        newest snapshot is — the layer the tripwire cannot watch, and the one
        that refuses without leaving a trace anywhere else. Never raises into
        the tick. One tick takes nothing at all: a `datawatch.py clear` that
        re-baselined the watch while this tick was walking it abandons the trip
        rather than re-latching over the folder the clear just blessed (#4368)."""
        now = time.time()
        if now - self._strays_checked_at >= policy.STRAY_CHECK_SECONDS:
            self._strays_checked_at = now
            self._runtime_data_incident(now)
        # Is the hourly snapshot still arriving? That layer catches what the
        # tripwire cannot — a root eaten slowly enough never to trip it — and it
        # fails silently: both refusals in `scripts/backup/snapshot-data.sh`
        # `exit 0` by design, the unit is `Type=oneshot` and reports
        # `Result=success` after refusing, and pruning never deletes the newest
        # snapshot, so the entry count keeps looking alive (#1416). Not while the
        # data tripwire is set: refusing then is the intended behaviour and the
        # critical alert for it has already been paged. That rail stays exactly as
        # #1416 left it — what it also did was mute the FACT of the outage with no
        # replacement, on the assumption that a page already raised is a bounded
        # outage. On 2026-11-19 a trip paged at 01:01Z and still stood twelve hours
        # later, so the reading is now taken on every poll whether or not the marker
        # stands and merely ROUTED: no marker → #1416's page; marker set → #4360's
        # duration readout, which names how long the second layer has been down
        # instead of saying nothing. One poll, one reading of the directory, two
        # possible sentences about it — no second age measurement anywhere.
        if (now - self._snapshots_checked_at >= policy.SNAPSHOT_CHECK_SECONDS
                and os.path.isfile(os.path.join(policy.DATA_ROOT, datawatch.ROOT_MARKER))):
            self._snapshots_checked_at = now
            # Read once and hand the same dict to both branches: `tripped()` re-reads the
            # file rather than caching, so two calls could straddle a `clear` running in
            # another process and raise a readout for a trip a human has just closed.
            trip = self.data.tripped()
            try:
                snap_fresh, snap_why = datawatch.snapshot_report(
                    policy.DATA_SNAPSHOTS, policy.SNAPSHOT_MAX_AGE_SECONDS)
            except Exception as exc:  # noqa: BLE001
                log(f"snapshot freshness check failed (continuing): {exc}")
                snap_fresh, snap_why = True, ""
            if self._snapshot_age_trip is not None and trip is None:
                self._retract_snapshot_age_readout(snap_fresh, snap_why)
            if not snap_fresh and trip is None:
                self.alert("error", "Data snapshots are not arriving",
                           f"{snap_why}.\n\nThe hourly read-only snapshot of {policy.DATA_ROOT} is "
                           "layer 2 under the data tripwire, and a stream that stopped is "
                           "invisible from the outside: a refusal exits 0 so the timer never "
                           "flaps, and `Type=oneshot` reports success either way. So the newest "
                           "stamp is the only evidence left that the timer is delivering at all — "
                           "refusing, disabled, masked or a machine that slept through the hour "
                           "all look the same from here. What it said is in the journal:\n"
                           "  journalctl --user -u lloyd-data-snapshot.service -n 40 --no-pager\n"
                           "The script refuses while the data tripwire is set, or when the root "
                           "shrank below its last healthy measurement. `~/lloyd/scripts/backup/"
                           "restore-data.sh` lists the store and prints the newest stamp's age.")
            elif not snap_fresh:
                # Stale store AND a standing marker: the page above is the one the rail
                # keeps silent, so what the tick owns is the duration of that silence (#4360).
                self._snapshot_age_readout(trip, snap_why, now)
        try:
            why, snap = self.data.tick()
        except Exception as exc:  # noqa: BLE001
            log(f"datawatch failed (continuing): {exc}")
            return
        if not why:
            # The data root's half of #3106: the tick that measures the root whole is
            # the tick that can close the alarm an earlier one raised. `tick()` answers
            # (None, None) for a root it refuses to watch at all, and the predicate
            # treats an unmeasured root as NOT clear rather than as a clean one.
            self._retract_tripwire_alert(self.data, DATA_TRIP_ALERT_TITLE, snap)
            return
        log(f"DATA TRIPWIRE: {why}")
        stamp = time.strftime("%Y%m%d_%H%M%S")
        actions: dict = {"evidence": None}
        try:
            self.data.trip(why, snap, actions)
        except vaultwatch.TripSupersededByClear as exc:
            # The 2026-11-19 07:43:08 shape: the operator's `datawatch.py clear`
            # unlinked the marker and re-baselined at 07:43:08, and in that same
            # second this tick — which had already walked 724,539 files against the
            # pre-clear baseline — wrote a NEW marker, re-paused the pool and
            # re-halted promotions (#4255's ledger row is `already_halted: true`). It
            # reloaded the baseline it had been cleared into seven seconds later, at
            # 07:43:15. The tick ENDS here instead: no marker, no pause, no halt, no
            # `data_tripwire` ledger row, no critical alert. An `OSError` below is a
            # different condition and still halts — see `vaultwatch.trip`.
            log(f"DATA TRIPWIRE abandoned: {exc}")
            # #4454, the data twin of the vault arm above: same one row, same nothing-else.
            # The reason carries the folder the watch stopped latching on and the baseline
            # file the clear replaced, so the row reads on its own — `what` is the watch's own
            # name rather than a string typed twice, which is why it cannot drift from the
            # `data_tripwire` rows the same watch books a tick later.
            gstate.append_event(self.state.ledger, {
                "event": "data_trip_abandoned", "reason": str(exc),
                "state_file": getattr(exc, "state_file", None),
                "watch": self.data.what})
            return
        except OSError as exc:
            log(f"could not write data marker: {exc}")
        actions["workers"] = self._pause_workers(DATA_TRIP_ACTOR)
        try:
            self.state.set_halted(f"data tripwire: {why}")
            actions["promotions"] = "halted"
        except Exception as exc:  # noqa: BLE001
            actions["promotions"] = f"halt failed: {exc}"
        actions["evidence"] = self._vault_evidence(stamp)
        try:
            marker = self.data.trip(why, snap, actions)
        except (OSError, vaultwatch.TripSupersededByClear):
            # The rule stated at the vault site above, and the reason it is the same
            # rule here: the pool is paused and promotions are halted by this point,
            # so a marker that will not be written changes what the human can READ,
            # not what has been DONE. The alert still goes out.
            marker = self.data.marker
        before = self.data.history[-1].total if self.data.history else "?"
        after = snap.total if snap else "missing"
        gstate.append_event(self.state.ledger, {"event": "data_tripwire", "reason": why,
                                                "files_before": before, "files_after": after,
                                                "actions": actions})
        # `coalesce=True` for the reason given at the vault tripwire above: without the
        # still-open marker no retraction can reach this section, and this is the body
        # that orders "swap it in with the stack stopped".
        self.alert(
            "critical", DATA_TRIP_ALERT_TITLE,
            f"{why}\n\nFiles: {before} → {after}.\nWorker pool: {actions['workers']}\n"
            f"Promotions: {actions['promotions']}\nEvidence: {actions['evidence']}\n\n"
            f"Hourly read-only snapshots are in {policy.DATA_SNAPSHOTS}. Restore into "
            "a side directory with `~/lloyd/scripts/backup/restore-data.sh` (never in "
            "place), check it, swap it in with the stack stopped, then clear with\n"
            # The same property the marker's `clear_with` was built from (#4255),
            # so the alert and the marker cannot name different commands for one
            # trip. It resolves through `published_watchdog_script`, which is also
            # why it is not `datawatch.__file__` written out here: that is wherever
            # this import landed, which for a round-rooted or pytest-rooted process
            # is a tree that gets removed while the alarm it published is still
            # open (#3795). The old spelling named `<repo>/agent-services/guardian/
            # datawatch.py` here while the marker said `vaultwatch.py clear` — two
            # different commands, and the wrong one on the paper a human follows.
            f"  {self.data.clear_command}\n"
            f"Snapshots are refused until then. Marker: {marker}",
            coalesce=True)

    #: Which trip this process has already reported an exposure for, by the marker's
    #: own `tripped_at`. A class default for the same reason `_tick_errors` has one —
    #: several test homes build a Guardian with `__new__` and set only the fields they
    #: use — and keyed on the stamp rather than a boolean so a NEW trip is a new
    #: exposure and gets its own readout. Not durable: a restarted guardian re-states
    #: an open exposure once, which is the point of the alarm, and the 15-minute
    #: throttle plus `Guardian.alert`'s own same-title suppression is what keeps that
    #: re-statement to one line rather than a stream.
    _snapshot_age_trip: str | None = None

    def _snapshot_age_readout(self, trip: dict, snap_why: str, now: float) -> None:
        """How long has the second layer been down, and say it once (#4360).

        The rail in `check_data` is deliberate: `snapshot-data.sh` refuses to take a
        snapshot while the data tripwire stands, so a stale stamp mid-incident is the
        intended behaviour and the trip's critical page is the alert for it. What the
        rail never replaced is the measurement. It rests on one assumption — that a
        paged page starts a repair inside the
        `policy.SNAPSHOT_MAX_AGE_SECONDS` the store may go without a copy — and on
        2026-11-19 that assumption ran out quietly: the trip paged at 01:01:22Z and the
        newest snapshot directory still stood at `20261119T010120Z` twelve hours later,
        so for roughly nine of those hours the layer was down past its own bound with
        nothing saying so. The one alert that covered it had aged at the first minute,
        and `tripped_at` — written into the marker since `vaultwatch.trip` was born —
        had no reader anywhere in tracked code: `datawatch.py status` dumped the raw
        JSON, so a human at a terminal saw a start stamp and never a duration, and no
        unattended surface saw even the stamp.

        So this is a readout over a measurement that already exists, not a new probe:
        `vaultwatch.tripped_ago` answers the trip's age from the marker's offset-bearing
        stamp (`-0800` on this box, where reading that string as naive local time or as
        naive UTC is wrong by eight hours in opposite directions — the #3932 family), and
        `snap_why` is the same string #1416's page would have carried, because it IS the
        same `snapshot_report` call on the same poll. An unreadable stamp is age UNKNOWN
        and raises nothing: `0 m` is the most reassuring thing this sentence could say,
        and it is what a marker written before the field existed, or hand-edited, would
        produce if an absent stamp were allowed to mean "just now".

        `error`, not `critical`: the trip's page is the thing that pages, and a second
        critical for the same incident is how an alert gets ignored (#1416's own reason
        for the rail). Whether this should escalate once the bound is passed twice over
        is a standing question for Alan, recorded as owed on the item.
        """
        stamp = trip.get("tripped_at")
        if stamp is not None and self._snapshot_age_trip == stamp:
            return                        # this trip has already been read out loud
        stood = vaultwatch.tripped_ago(trip, now)
        if stood is None:
            # Journalled and silent: the marker exists, its start stamp does not
            #, and an elapsed age built on that gap would be a fabricated number.
            log(f"data trip marker holds no readable `tripped_at` ({stamp!r}); the "
                "snapshot layer is railed with no duration to report")
            return
        self._snapshot_age_trip = stamp
        self.alert(
            "error", DATA_TRIP_SNAPSHOT_AGE_TITLE,
            f"The data tripwire has stood {datawatch.age_text(stood)} — tripped at {stamp} "
            f"— and {snap_why}.\n\n"
            "That is the second protection layer under the tripwire down for the whole of "
            f"that window, past the {policy.SNAPSHOT_MAX_AGE_SECONDS / 3600.0:g} h a stale "
            "stamp is allowed to run. Its own alarm is muted while the marker stands on "
            "purpose (`check_data`: the snapshot script refuses during an incident, so a "
            "stale stamp is intended, and the trip's critical page was the alert for it) — "
            "and what that design assumed is a repair inside the bound. Nothing else "
            "counted the window: the trip's page said its piece once at the moment it "
            "fired, and this number has never been computed anywhere. It is one alert per "
            "trip, not one per check.\n\n"
            "Check the trip against the newest snapshot above, restore into a side "
            "directory with `~/lloyd/scripts/backup/restore-data.sh` (never in place) if "
            "the root is wrong, then clear the tripwire with\n"
            # `policy.published_watchdog_script`, not this process's `__file__`: an alert
            # body is a directive, and the tree a round-rooted watchdog loaded its module
            # from is the round's own copy, which gets deleted while this section is still
            # open on the daily note (#3795).
            f"  /usr/bin/python3 {policy.published_watchdog_script(datawatch.__file__)} clear\n"
            "Snapshots resume only after that. This alarm reports the exposure; it "
            "restores nothing and refuses nothing.",
            # Retractable on the tick the marker is cleared — see
            # `_retract_snapshot_age_readout`. Not decoration: without the marker
            # `notify.DAILY_STILL_OPEN` writes, `Notifier.resolve` has no open section to
            # seal and answers True over the block, which is #3882's finding.
            coalesce=True)

    def _retract_snapshot_age_readout(self, snap_fresh: bool, snap_why: str) -> None:
        """Close the exposure readout on the tick this same poll measures the marker gone.

        The daily note is where the alarm lives, and an unretracted section there is a
        standing order to restore a tree that is fine — the #3882 finding, which this
        title is coalesced specifically so a `resolve` can reach it. The clear condition is
        the marker, not the store: while the marker stands, snapshots cannot arrive
        whatever the directory says, so a fresh-looking stamp under a standing marker is
        not an ending. Once the marker is gone the rail lifts with it, and if the store is
        still stale the #1416 page takes over in the same poll — which is why the body
        below quotes this poll's reading rather than claiming the stream recovered.
        """
        self._notify("resolve", DATA_TRIP_SNAPSHOT_AGE_TITLE,
                     f"The data tripwire marker is gone, so the snapshot rail lifted and "
                     f"this exposure ended as of this reading: {snap_why or 'no store to read'}"
                     + (" — and the stream is delivering again." if snap_fresh else
                        ", but the store is STILL stale: `Data snapshots are not arriving` "
                        "is the live alarm from this tick onward, not this one")
                     + ". This retires a readout; it restores nothing.")
        self._snapshot_age_trip = None

    def _stop_sync(self) -> str:
        try:
            ok, detail = self.sup.stop(policy.OBSIDIAN_SYNC_PROGRAM, wait=False)
            if ok:
                return "stopped via supervisord"
            outcome = f"supervisord stop failed ({detail})"
        except Exception as exc:  # noqa: BLE001 — supervisord may be the thing that is down
            outcome = f"supervisord unreachable ({exc})"
        proc = subprocess.run(["pkill", "-f", f"sync --path {policy.VAULT_ROOT}"],
                              capture_output=True, timeout=10, check=False)
        return f"{outcome}; pkill rc={proc.returncode}"

    def _pause_workers(self, actor: str) -> str:
        """Halt dispatch and leave `pause_journal` able to say WHO did it (#2846).

        `actor` is required and comes from the trip, not from here: this helper
        serves both tripwires, and a name hardcoded in the shared code would
        journal a data-root halt under the vault's name.

        The body carries NO `holder_kind`, and that omission is load-bearing. The
        route defaults an unnamed kind to `person` (`workers/pool.py`'s
        `HOLDER_DEFAULT`), which is the only kind nothing ever auto-releases; a
        `machine` hold's take write IS
        its lease, and a pool that starts over a hold whose lease passed
        `MACHINE_LEASE_STALE_SECONDS` (300 s) releases it as a dead setter's
        (`_release_dead_machine_pause`). Nothing beats a trip's lease once the take
        is written: `vaultwatch.py` prints the resume curl for a human to run, and
        `datawatch.py clear` prints the same curl among the effects its trip left
        standing (#4368) — each trip ends with a person restoring the root and
        clearing the watch. Naming a kind here would therefore have the
        next boot resume dispatch in the middle of the incident it is halted for.

        Two more things happen before the socket is opened (#3154). This module must BE
        the promoted watchdog: a copy of this file under a round worktree, a gate review
        prefetch tree or a repo checkout measures its tripwire against a sandbox and used
        to halt the live pool with whatever body it posted, which is how dispatch stood
        still for 7 h 01 m on 2026-10-21 under an actor the deployed unit's journal has
        never seen and with no `vault-incidents/` directory to explain it. The refusal
        string is what the trip's marker records under `actions["workers"]`, so the
        incident says for itself that no halt took place — and a refusal does not take
        the promotion halt or the evidence with it. And the URL comes from
        `self.backend_url`, which `__init__` has held since before this existed and which
        `:404`, `:437` and `:446` already derive other backend URLs from, instead of from
        a module literal no caller could move. With nothing overridden the result is the
        same loopback URL that literal held; the body, this method's `holder_kind`
        omission, and everything the trip does afterwards are unchanged.
        """
        import urllib.request
        refusal = policy.deployed_watchdog_refusal(__file__)
        if refusal:
            log(f"worker pause refused (actor={actor}): {refusal}")
            return refusal
        body = json.dumps({"paused": True, "actor": actor}, separators=(",", ":"))
        req = urllib.request.Request(policy.workers_pause_url(self.backend_url),
                                     method="POST",
                                     data=body.encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return f"paused (HTTP {resp.status})"
        except Exception as exc:  # noqa: BLE001
            return f"pause failed ({exc})"

    def _vault_evidence(self, stamp: str) -> str | None:
        """The process table at the moment of the trip. On 2026-09-10 the
        culprit had exited and left nothing; a listing taken within one tick
        names what was running."""
        out = self.gdir / "vault-incidents" / stamp
        try:
            out.mkdir(parents=True, exist_ok=True)
            ps = subprocess.run(["ps", "-eo", "pid,ppid,etimes,args", "--sort=-etimes"],
                                capture_output=True, text=True, timeout=10, check=False)
            (out / "ps.txt").write_text(ps.stdout, encoding="utf-8")
            cwds = []
            for pid in os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                try:
                    cwd = os.readlink(f"/proc/{pid}/cwd")
                except OSError:
                    continue
                if cwd.startswith(policy.VAULT_ROOT):
                    try:
                        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ")
                    except OSError:
                        cmd = b""
                    cwds.append(f"{pid}\t{cwd}\t{cmd.decode(errors='replace')[:300]}")
            (out / "cwd-in-vault.txt").write_text("\n".join(cwds) + "\n", encoding="utf-8")
            return str(out)
        except Exception as exc:  # noqa: BLE001
            log(f"vault evidence capture failed: {exc}")
            return None

    # ── settle ─────────────────────────────────────────────────────────
    def _settle_deferral_watch(self, commit: str, streaks: list[str]) -> None:
        """Alternating failure kinds reset each other's streak, so a flapping box
        neither trips nor settles. Say so once; never roll back on it."""
        now = time.monotonic()
        if self._settle_deferred != commit:
            self._settle_deferred, self._settle_deferred_since = commit, now
            self._settle_defer_alerted = False
            return
        waited = now - self._settle_deferred_since
        if waited > policy.SETTLE_DEFER_ALERT_SECONDS and not self._settle_defer_alerted:
            self._settle_defer_alerted = True
            self.alert("warn", "Promotion settle held by flapping probes",
                       f"{commit[:12]} finished its observation window {waited:.0f}s ago "
                       f"but has not settled: a probe failure streak has been open on "
                       f"every check since ({', '.join(streaks)}). It is not being "
                       "rolled back for this; it settles on the first check with no "
                       "streak open.", commit=commit)

    def maybe_settle(self, current: dict, *, during_pause: bool = False) -> None:
        """Advance LKG once a promotion survives its full observation window.

        `during_pause` marks a settle that happened while a maintenance lease
        was held (#5421): the window had already run unpaused up to the lease,
        and settling is not an action on the services, so the lease does not
        block it past `policy.SETTLE_DEFER_MAX_S`. The marker lands on the
        `last_settled.json` record and the ledger `settled` row so a reader
        can tell a lease-deferred settle from an ordinary one.
        """
        errors_until = float(current.get("errors_until_ts") or 0)
        if not errors_until or time.time() < errors_until:
            return
        if current.get("state") == "landing":
            return
        commit = current.get("commit")
        if not commit:
            return
        if current.get("verdict") == BAD_UNREVERTED:
            # Judged bad, revert refused: stop observing, never certify it.
            self.state.clear_current()
            gstate.append_event(self.state.ledger, {
                "event": "settle_refused", "commit": commit,
                "verdict": BAD_UNREVERTED, "reason": current.get("verdict_reason"),
                **({"commits": gstate.batch_commits(current)}
                   if gstate.batch_commits(current) else {}),
            })
            log(f"settle of {commit[:12]} refused: {BAD_UNREVERTED}")
            return
        # A streak still running is a verdict not yet reached; settling now
        # would make a hung promotion last-known-good. Wait for a tick.
        streaks = self.probe_streaks_open()
        if streaks:
            log(f"settle of {commit[:12]} deferred: probe streaks open {streaks}")
            self._settle_deferral_watch(commit, streaks)
            return
        self._settle_deferred = None
        mcp = probes.probe(self.mcp_url, policy.PROBE_TIMEOUT_SECONDS)
        degraded = ((mcp.get("body") or {}).get("degraded_modules") or [])

        # Fold in the last quality measurement, if one was taken for exactly
        # this commit. The LKG record has carried an empty `eval` slot since it
        # was designed; the guardian cannot run the eval itself (it is stdlib
        # only, on the system python) so the worker measures and leaves the
        # result here. Reading rather than letting the worker write LKG keeps
        # "the guardian is the only writer of last_known_good.json" true, which
        # is what makes LKG mean *observed healthy in production*.
        eval_baseline = None
        measured = self.state.read_eval_last()
        if measured and measured.get("commit") == commit:
            eval_baseline = measured

        self.state.set_lkg(commit, health={"mcp_degraded_modules": degraded},
                           eval_baseline=eval_baseline)
        # Record what settled BEFORE dropping current.json — a post-landing
        # check running hours later needs the promotion's own parent, and by
        # now the LKG pointer has advanced to the promoted commit itself.
        self.state.write_last_settled({
            "schema": 1,
            "commit": commit,
            "parent": current.get("parent") or current.get("rollback_target"),
            "round_id": current.get("round_id"),
            "changed_paths": current.get("changed_paths") or [],
            **({"commits": gstate.batch_commits(current)}
               if gstate.batch_commits(current) else {}),
            "landed_ts": current.get("landed_ts"),
            "settled_ts": time.time(),
            "settled_at": gstate.now_iso(),
            **({"settled_during_pause": True} if during_pause else {}),
        })
        self.state.clear_current()
        prev = Path(self.repo) / ".venvs" / "lloyd.prev"
        if current.get("venv_swapped") and prev.exists():
            import shutil
            shutil.rmtree(prev, ignore_errors=True)
        batch = gstate.batch_commits(current)
        if batch and batch[-1] == commit:
            # One row per commit, oldest first: everything that joins a
            # landing to its settle (`backlog.close_settled_items`, the
            # promoter's `_settled`) reads one commit per row.
            for c in batch:
                gstate.append_event(self.state.ledger, {
                    "event": "settled", "commit": c, "batch": len(batch),
                    "batch_head": commit,
                    **({"settled_during_pause": True} if during_pause else {})})
        else:
            gstate.append_event(self.state.ledger, {
                "event": "settled", "commit": commit,
                **({"settled_during_pause": True} if during_pause else {})})
        log(f"settled: last known good is now {commit[:8]}"
            + (f" ({len(batch)} landings)" if batch else ""))

    # ── selftest ───────────────────────────────────────────────────────
    def maybe_selftest(self) -> None:
        # A failing selftest is re-asked on the short clock: the heartbeat
        # publishes `selftest_ok`, and a verdict from a boot race must not stand
        # for a day (see policy.SELFTEST_RETRY_SECONDS).
        now = time.time()
        interval = (policy.SELFTEST_RETRY_SECONDS if self.selftest_ok is False
                    else policy.SELFTEST_INTERVAL_SECONDS)
        if now - self.last_selftest < interval:
            return
        self.last_selftest = now
        was = self.selftest_ok
        failures: list = []
        try:
            import selftest
            self.selftest_ok = selftest.run(self, verbose=False, failures=failures)
        except Exception as exc:
            self.selftest_ok = False
            failures.append(("selftest raised", f"{type(exc).__name__}: {exc}"))
            log(f"selftest raised: {exc}")
        # Named here, not only at the page: the detail is what says whether a
        # failure is a boot race or a guardian fault (#1178).
        cause = "\n".join(f"- {n}: {d}" for n, d in failures) or "- (no check reported a detail)"
        if self.selftest_ok:
            if was is False:
                log("selftest: passing again")
            self._selftest_alerted = 0.0
            return
        if now - self.started_ts < policy.SELFTEST_BOOT_GRACE_SECONDS:
            log(f"selftest failed {now - self.started_ts:.0f}s after start "
                f"(boot grace {policy.SELFTEST_BOOT_GRACE_SECONDS:.0f}s); "
                f"retrying in {policy.SELFTEST_RETRY_SECONDS:.0f}s: "
                + "; ".join(f"{n}: {d}" for n, d in failures))
            return
        # One page per failure episode, repeated daily while it lasts — the
        # cadence the old 24 h check gave, now that the check runs every retry.
        if now - self._selftest_alerted < policy.SELFTEST_INTERVAL_SECONDS:
            return
        self._selftest_alerted = now
        self.alert("error", "Guardian self-test failed",
                   "The watchdog can no longer perform one of its own preconditions. "
                   "It is still running but may not be able to act.\n\n"
                   f"Failing check(s):\n{cause}",
                   needs_human=True, evidence=cause)

    # ── main loop ──────────────────────────────────────────────────────
    def tick(self) -> str:
        self.tick_n += 1
        snap = self.collect()
        # Before any early return below. Every `return` in this method that
        # skips this would re-create the staleness bug it exists to prevent.
        self.drain_logs()
        # Same placement rule, for a stronger reason: a vault wipe must be
        # caught while paused, while BROKEN, with supervisord unreachable and
        # with nothing under observation — every state the returns below mean.
        self.check_vault()
        self.check_data()
        # Same rule again, and this one has a deadline the others do not: a leaf's
        # notAfter advances against the wall clock whether or not this process is
        # listening, and the state in which it is most likely to go unread — a paused
        # guardian, because a vault tripwire pauses the world and a paused guardian
        # skips the checks below — is exactly a state in which the calendar keeps
        # moving. A check seated under the returns would be a check that stops
        # counting down during the outage that outlasts the cert.
        self.check_cert_expiry()
        # Also above the returns, and for the item's own reason: the state this
        # watch exists for is a supported configuration that reports nothing, and
        # `paused` in particular is a state the pool-silence reading must survive —
        # the vault tripwire pauses workers, and a pool stopped by `workers.enabled`
        # while the guardian is paused would otherwise never be noticed by anyone.
        self.check_pool(snap)
        # And again: pressure building while supervisord is unreachable or the
        # stack is BROKEN is the moment the evidence is for.
        self.check_memory()
        # And /tmp, for the same reason: a full /tmp is a state the stack
        # cannot report from, because nothing in it can create a file.
        self.check_tmp()
        # And the dead speaker's record, for the item's own reason: the burst this
        # escalates is most likely to have happened while the stack was
        # unreachable, so a check below the returns above would file it exactly
        # when it had nothing to file.
        self.check_voice_loss()
        # And the weekly measurement windows, for the same reason and the one #4695 adds:
        # the failure it watches for is a fire that exited 2 one second in, which is a
        # stack under pressure, not a healthy one — and the check that exists today
        # (`check-unit-enabledness.sh`) asks only whether the timer is ENABLED, so it read
        # green across twenty days of a corpus that had stopped moving.
        self.check_window_staleness()

        if snap["supervisord"] == "unreachable":
            self.sup_down_streak += 1
            if self.sup_down_streak >= policy.SUPERVISORD_DOWN_STREAK:
                # Invariant 2: never a code trigger.
                log("supervisord unreachable — restarting the unit, NOT rolling back code")
                res = subprocess.run(
                    ["systemctl", "--user", "restart", policy.SUPERVISORD_UNIT],
                    capture_output=True, timeout=60, check=False,
                )
                # The body says what was done; the evidence says what was seen.
                # Until #1178 every row for this title carried `evidence: ""`,
                # so the 2026-09-15 oomd kill of the whole unit read the same
                # as a slow socket. The probe error is the socket's own words
                # and the restart rc says whether the remedy took.
                # getattr, not attribute access: evidence is a nicety, and an
                # alert that raised here would cost the restart's own report.
                stderr = (getattr(res, "stderr", None) or b"")
                if isinstance(stderr, bytes):
                    stderr = stderr.decode("utf-8", "replace")
                stderr = str(stderr).strip()
                evidence = (
                    f"- unreachable for {self.sup_down_streak} consecutive ticks "
                    f"(threshold {policy.SUPERVISORD_DOWN_STREAK}, tick {self.interval:g}s)\n"
                    f"- last probe error: {snap.get('supervisord_error') or '(none recorded)'}\n"
                    f"- systemctl --user restart {policy.SUPERVISORD_UNIT}: rc={getattr(res, 'returncode', '?')}"
                    + (f" stderr={stderr[:300]}" if stderr else "")
                )
                # coalesce=True, and that option IS #2221 clause 3: a section written
                # without it carries no open marker, and `resolve` seals only a body that
                # ends with one, so the 7 `supervisord was unreachable` blocks in the dated
                # notes were un-retractable by construction, not by a forgotten call.
                self.alert("error", SUPERVISOR_ALERT_TITLE,
                           "Restarted agent-supervisord.service. No code was reverted — "
                           "an unreachable supervisor is infrastructure, not a bad promotion.",
                           evidence=evidence, coalesce=True)
                self._sup_unreachable_open = True
                self.sup_down_streak = 0
            return "infra_down"
        elif self._sup_unreachable_open:
            # The tick the supervisor ANSWERED. Retracted here rather than with the
            # liveness retraction below because this alert's subject is the supervisor
            # socket and nothing else: a retraction written after a service check would
            # leave a reader unable to tell which recovery it named.
            self._sup_unreachable_open = False
            self._notify("resolve",
                SUPERVISOR_ALERT_TITLE,
                "agent-supervisord answered again on the next tick.")
        self.sup_down_streak = 0

        if self.state.is_broken():
            return "broken"

        paused = self.state.pause_remaining(policy.PAUSE_MAX_SECONDS)
        live_down, live_reason = self.evaluate_liveness(snap)

        # #2221 clause 4's age. One increment per liveness read, which is the only clock
        # this loop may quote in a note: a wall-clock timestamp in an alert body reads as
        # "the process is down now", while `FATAL` is a state supervisord keeps after its
        # own restart, so the number of consecutive failing reads is what tells a reader
        # whether the state in the body is current or inherited.
        if live_down:
            self.liveness_fail_streak += 1
        else:
            self.liveness_fail_streak = 0

        if self._down_programs and not live_down:
            # The first tick whose liveness read came back not-down, put here at the read
            # itself so nothing between the observation and the retraction can reorder
            # them. Every branch of the `live_down` block below returns, so arriving at this
            # line with the set non-empty is what "the incident that alert was written for
            # has ended" means, and the loop has no other witness of it; without it the seal
            # waits for a LATER incident's recovery, which for `memory/2026-09-29.md`'s
            # FATAL block has meant a standing "this needs a human" instruction ever since.
            # It runs while PAUSED as well, deliberately: a pause suppresses actions on a
            # recovery, not the fact of one, and a note that keeps asserting a down service
            # through a pause is the artefact this clause is about.
            recovered = ", ".join(sorted(self._down_programs))
            self._down_programs = set()
            self._notify("resolve",
                SERVICE_DOWN_ALERT_TITLE,
                f"liveness read came back healthy: {recovered}.")

        if paused > 0:
            if live_down:
                log(f"[paused {paused:.0f}s] would have fired: {live_reason}")
            # Discard, do not merely skip. The promoter holds this pause across
            # its own supervisord restart, so what is in the buffer right now
            # is the deploy's own connection failures — and the observation
            # window for that very deploy opens seconds later. Leaving them
            # buffered would hand the new commit the noise its own landing
            # made. The cursor has already advanced past them.
            self._tick_events = []
            self._tick_overflow = False
            # #5421: a held lease must not park a promotion forever. When the
            # observation window ended more than SETTLE_DEFER_MAX_S ago, the
            # lease has outlived its purpose — settle anyway, with the marker
            # that says so. The window ran unpaused up to the lease, and
            # settling is not an action on the services (it moves LKG and
            # clears current.json), so the pause does not block it past this
            # bound. Without this, current.json stays at `observing` and
            # `flush_due` plus every landing wait behind it.
            current = self.state.current()
            if current and current.get("state") == "observing":
                errors_until = float(current.get("errors_until_ts") or 0)
                if errors_until and time.time() > errors_until + policy.SETTLE_DEFER_MAX_S:
                    log(f"[paused {paused:.0f}s] window ended >"
                        f"{policy.SETTLE_DEFER_MAX_S:.0f}s ago; settling during pause")
                    self.maybe_settle(current, during_pause=True)
            return "paused"

        # A rollback somebody else needs performed. The backend and the
        # aggregator are both inside the blast radius of a rollback — it stops
        # them — so neither can carry one out inline without dying partway
        # through. They write a request; this is the one process that survives
        # the operation, and it already owns evidence preservation, retries,
        # the denylist and flap protection.
        request = self.state.read_rollback_request()
        if request:
            self.state.clear_rollback_request()
            age = time.time() - float(request.get("ts") or 0)
            if age > policy.ROLLBACK_REQUEST_MAX_AGE_SECONDS:
                # Obeying a stale request means acting on state that has moved
                # on since it was written. Say so rather than silently dropping.
                log(f"discarding rollback request {age:.0f}s old")
                self.alert("warn", "Stale rollback request discarded",
                           f"A rollback request written {age:.0f}s ago was not acted on "
                           f"(limit {policy.ROLLBACK_REQUEST_MAX_AGE_SECONDS:.0f}s).\n"
                           f"Trigger: {request.get('trigger')}\n{request.get('reason')}")
            else:
                log(f"rollback requested by pid {request.get('pid')}: "
                    f"{request.get('trigger')}")
                self.do_rollback(request.get("trigger") or "requested",
                                 request.get("reason") or "(no reason given)",
                                 explicit_target=request.get("target"),
                                 explicit_commit=request.get("commit"),
                                 explicit_changed=request.get("changed_paths"),
                                 explicit_commits=request.get("commits"))
                return "rolling_back"

        current = self.state.current()
        # A record still in `landing` means the promoter is mid-flight (it may
        # be waiting on the idle gate). Nothing has been deployed yet, so there
        # is nothing to observe and nothing to revert.
        if current and current.get("state") == "landing":
            current = None

        unrestarted = bool(current) and current.get("restart") is False
        if live_down:
            # #2256: a program a landing cannot have broken gets restarted, not
            # blamed. Ordered ahead of the rollback route below because that route is
            # the WRONG tool for it: `do_rollback("crash", ...)` stops and starts
            # `RESTART_ORDER`, in which `agent-tts` deliberately is not, and it rewrites
            # main to fix a room that went quiet. On 2026-10-05 the synthesiser sat
            # STOPPED with nobody owning it for 45 minutes while three alerts went
            # unspoken, and if a promotion had been under observation the guardian would
            # have reverted it for a TTS stop it did not cause.
            if self._recoverable_down(live_reason):
                return self._recover_infra(live_reason)

            # Rollback is only ever appropriate for a commit the LOOP promoted
            # and is still observing. With no `current.json` the tree moved for
            # some other reason — a human commit, a nightly job — and reverting
            # that would destroy work nobody asked us to judge. Same reasoning
            # as invariant 1 (HEAD == LKG never rolls back), and it is the case
            # that actually bites: HEAD legitimately differs from LKG most of
            # the time.
            # ...and one that replaced a running process. A landing whose
            # files neither service had loaded restarts nothing
            # (`promote.restart_needed`, `restart: false` on the record): the
            # code that just went down is the code that was running before it
            # landed, so reverting the commit cannot be what brings it back.
            if not current or unrestarted:
                log(f"liveness failure with nothing under observation: {live_reason}")
                self.alert("error", SERVICE_DOWN_ALERT_TITLE,
                           f"{self._describe_down(live_reason)}\n\nHEAD is "
                           f"{(rb.head_commit(self.repo) or '?')[:8]} and "
                           + ("the promotion under observation restarted no service — "
                              "the running code predates it — "
                              if unrestarted else "no self-modification is being observed, ")
                           + "so this is infrastructure rather than a bad "
                           "change. Not rewriting history — this needs a human.",
                           needs_human=True, coalesce=True)
                # Recorded after the alert call, not before: `Notifier.alert` swallows its
                # own write failures, so an incident whose note was never written must not
                # gain a retraction on a later tick — that would report the recovery of
                # something the note never carried.
                self._down_programs = set(self._down_programs) | \
                    self._down_program_names(live_reason)
                return "down_unobserved"
            log(f"liveness failure: {live_reason}")
            self.do_rollback("crash", live_reason)
            return "rolling_back"

        if not current:
            return "armed"

        if time.time() < self.quiet_until:
            return "quiet"

        errors_until = float(current.get("errors_until_ts") or 0)
        if errors_until and time.time() < errors_until:
            # The error log is the running services' log, and an unrestarted
            # landing changed nothing they run. Data damage is still judged: a
            # script the landing changed can be run by a job inside the window.
            spiked, why = (False, "") if unrestarted else self.evaluate_errors(current)
            if spiked:
                log(f"error-rate failure: {why}")
                self.do_rollback("error_rate", why)
                return "rolling_back"
            damaged, why = self.evaluate_data_damage(current)
            if damaged:
                log(f"data damage: {why}")
                self.do_rollback("data_damage", why)
                return "rolling_back"
            # The unreadable verdict is not damage and must not roll anything
            # back, but it is also not a healthy store, and until here it was
            # silent either way: the reason came back in `why` and this call site
            # read it only under `if damaged:`, which is the shape of the original
            # #1525 complaint — a store the watchdog could not open presented
            # itself as an intact one. `count_kg_rows`'s docstring promises the
            # path reaches the log; this is the line that keeps that promise.
            if why.startswith(KG_UNREADABLE_MARK):
                log(f"data check inconclusive: {why}")
            return "observing"

        self.maybe_settle(current)
        return "armed"

    # ── restart reconciliation (#3019) ─────────────────────────────────────
    def _tmp_is_clear(self) -> tuple[bool, str]:
        """`/tmp` under `tmpwatch.CLEAR_FRACTION`, measured now rather than latched.

        Read from `self.tmp`'s own injected `statvfs` so the watch stays the single
        source of that reading — the same object the tick measures through, which is
        how a test (or a future probe) redirects the /tmp both paths see."""
        r = tmpwatch.measure(self.tmp.path, self.tmp.statvfs)
        return r.fraction < tmpwatch.CLEAR_FRACTION, tmpwatch.clear_body(r)

    def _supervisor_answered(self) -> tuple[bool, str]:
        """The one fact that family's recovery is, without the latch it cannot read.

        `tick` retracts `SUPERVISOR_ALERT_TITLE` on `snap["supervisord"] !=
        "unreachable"` gated on `_sup_unreachable_open`; the gate is what dies on a
        restart, and the reading is not, so this is the same predicate minus the
        boolean — the shape `check_data`'s stray retraction at the `elif not strays`
        branch already uses deliberately."""
        snap = self.collect()
        return (snap.get("supervisord") != "unreachable",
                "agent-supervisord answered on the restarted guardian's first read.")

    def _liveness_is_healthy(self) -> tuple[bool, str]:
        """The liveness read came back not-down, which is where that retraction sits.

        The in-process seal names the recovered programs out of `_down_programs`;
        this process has no such set, so the note says what it actually measured
        instead of inventing a name — the honest failure #2221's own comment on that
        field accepts for a restart."""
        snap = self.collect()
        return (not self.evaluate_liveness(snap)[0],
                "liveness read came back healthy on the restarted guardian's first "
                "read; which program the alert named is not recoverable from this "
                "process, so the note names none")

    # The condition itself is the module-level `tripwire_is_clear` above (#3106): it
    # left the class under #3502 so `guardian_note_sweep.py` can answer the same
    # question this one does rather than re-deriving a weaker one.
    def _vault_tripwire_is_clear(self) -> tuple[bool, str]:
        """The vault tripwire's clear condition, with no snapshot to reuse (#3106)."""
        return tripwire_is_clear(self.vault)

    def _data_tripwire_is_clear(self) -> tuple[bool, str]:
        """The data root's, same reads, its own root and baseline (#3106)."""
        return tripwire_is_clear(self.data)

    def _retract_tripwire_alert(self, watch, title: str, snap=None) -> None:
        """Close a tripwire alarm on the tick its own watch measures the tree whole.

        The startup reconciliation (#3019) settles an inherited ALERT.md once, before
        the loop; it cannot settle one whose incident ends *while this process is
        running* and whose recovery is a file operation in another process — a human
        running `datawatch.py clear` at 21:28 is not a guardian restart, and the
        stranded alarm on this box at filing had already outlived three restarts that
        each logged nothing. So the same question is asked on the tripwire's own check
        tick, and `check_vault` / `check_data` hand over the snapshot they just took.

        The gate is the file, not a latch: `alert_file_incident()` (#3019's read side)
        answers which incident ALERT.md asserts and whether it is sealed. That is both
        the cheap test — one small file read per tick, where `resolve` would scan every
        dated note — and the honest one: the seal this reaches is the live directive in
        the slot every reader opens first, plus the daily-note section for the same
        title that `resolve` reaches inside `notify.DAILY_SCAN_DAYS`. Once another
        incident has taken the single slot, this process has no index to the stale
        section, which is the sweep's subject, not this one's.

        `Guardian.alert` is deliberately not consulted: its repeat suppression is about
        fan-out volume, and a retraction is not an alert. The one thing suppressed here
        is the log line — an incident a human has not cleared yet stays open for hours
        while the tick runs every 5 s, so the "does not hold" verdict is journalled on
        the transition into it and not again until it changes.

        Returns `reconcile_stranded_alert`'s verdict token (`still-open`, `sealed`,
        `not-sealed`, `sealed-note-out-of-reach`), or None when ALERT.md was never
        asserting this incident — the callers in `check_vault`/`check_data` discard it;
        it exists so a test can pin the verdict without scraping the log.
        """
        incident = self._notify("alert_file_incident", _default=None)
        if incident is None or incident[0] != title or incident[1]:
            return                      # ALERT.md is not asserting this incident at all
        # The one shared condition, module level since #3502 so the note sweep answers the
        # same question this line does.
        clear, note = tripwire_is_clear(watch, snap)
        if not clear:
            if self._tripwire_still_open.get(title):
                return                  # same verdict as the last tick: stay quiet
            self._tripwire_still_open[title] = True
        else:
            self._tripwire_still_open[title] = False
        return self._seal_measured_incident(title, clear, note)

    def _seal_measured_incident(self, title: str, clear: bool, note: str, *,
                                via: str = "a measured clear condition") -> str:
        """Retract an incident whose clear condition this process just measured.

        The tail `reconcile_stranded_alert` has always had, split out so the startup
        path and the tripwire's own tick (#3106) report one vocabulary —
        `still-open`, `not-sealed`, `sealed`, `sealed-note-out-of-reach` — and cannot
        drift apart in the wording a human reads at 3am. `via` is the only thing that
        differs: which process measured it. The out-of-window case stays recorded
        rather than swallowed for #2221's reason — `resolve` seals ALERT.md and still
        answers False when a dated note is beyond `notify.DAILY_SCAN_DAYS`, so its bool
        cannot be the verdict on the seal.
        """
        if not clear:
            log(f"ALERT.md still asserts {title!r} — its clear condition does not "
                f"hold, so the incident stays open: {note}")
            return "still-open"
        complete = self._notify("resolve", title, note)
        after = self._notify("alert_file_incident", _default=None)
        if after is None or not after[1]:
            log(f"ALERT.md still asserts {title!r} after reconciliation: resolve "
                "could not seal the file — the incident stays as a live directive")
            return "not-sealed"
        if complete:
            log(f"ALERT.md incident sealed by {via}: {title} — {note}")
            return "sealed"
        log(f"ALERT.md incident sealed: {title}, but a daily-note section for it is "
            f"older than notify.DAILY_SCAN_DAYS="
            f"{notify_mod.DAILY_SCAN_DAYS} and stays open for a human to seal — "
            "this run does NOT report the incident as fully cleared")
        return "sealed-note-out-of-reach"

    def reconcile_stranded_alert(self) -> str:
        """Seal an ALERT.md incident this process did not raise but has outlived.

        ALERT.md outlives its writer — `_alert_file` writes it on every run mode and
        nothing in the tree read it back — while every guard's recovery is a latch in
        the process that raised the alarm: `tmpwatch.TmpWatch.open_level`,
        `_sup_unreachable_open`, `_down_programs`. A restart zeroes all three, so the
        first tick after one finds the cause gone and reports `none`, and the alarm's
        instructions stand forever as a live directive. Witnessed at filing: `/tmp is
        running out of inodes` written 2026-10-15 while `df -i /tmp` read 4.3%
        against `tmpwatch.CLEAR_FRACTION = 0.70`, in a guardian started 2026-10-17
        that could not have raised it and so could never close it.

        So the question the latch would have answered is asked again, from the file
        instead of from memory: ALERT.md's H1 names a guard's title, that guard's OWN
        clear condition holds on this process's first reading, therefore the incident
        it asserts is over. `notifier.resolve` then performs the seal — title-scoped,
        the original header keys copied byte-for-byte, the alarm's text surviving
        quoted under `notify.ALERT_CLEARED_BANNER` — and nothing else's bytes.

        Reconciling against the measured condition rather than persisting the latch
        is the choice, not the variant: the stranded file was written by a process
        that persisted nothing, so a latch written to disk from now on could never
        seal the incident this item was filed from, nor any incident older than the
        change, which is the same mechanism still holding it.

        Only the five titles this map names are candidates. Two of the seven
        `notifier.resolve` sites already recompute from the measured condition
        instead of a latch (poolwatch's `reason == "running"`, the stray check's
        `not strays`) and need nothing. Three of the five here are latch-backed; the
        other two are the tripwires, and they belong in this map for the reason their
        exclusion never was (#3106): their cause is not something this process cannot
        measure but something it measures every tick — the trip marker's absence and
        the tree evaluating clean against the watch's own baseline, the same pair
        `vaultwatch.sync_gate` and `datawatch.snapshot_gate` already read to let sync
        or a snapshot run. They were absent because nothing in the tree had ever handed
        their title to `resolve`, which is the drifted-string failure the constants
        above were added to prevent: a title no call site names is indistinguishable
        from a title no guard owns, and this method logs nothing about either. A title
        outside the map is still left exactly as found, because sealing an incident
        whose cause this process cannot measure would be the worse failure — an
        all-clear nobody observed.

        Returns a token, for the log and for the tests that pin it:
        `nothing-to-reconcile` (no file, an unreadable one, one already sealed, or a
        title no guard here owns), `still-open`, `sealed`, `sealed-note-out-of-reach`,
        `not-sealed`. The out-of-window case is recorded, never swallowed: `resolve`
        seals ALERT.md and still returns False when an open daily-note section sits
        outside `notify.DAILY_SCAN_DAYS`, so its bool cannot be the verdict on the
        seal and the note left open is a human's call, not this process's (#2221's
        sweep declines tmpwatch's blocks by design).

        Never raises by contract: `run` calls this before the first tick, where an
        exception would look like a guardian that will not boot."""
        incident = self._notify("alert_file_incident", _default=None)
        if incident is None:
            return "nothing-to-reconcile"
        title, sealed = incident
        if sealed:
            return "nothing-to-reconcile"
        conditions = {
            tmpwatch.ALERT_TITLE: self._tmp_is_clear,
            SUPERVISOR_ALERT_TITLE: self._supervisor_answered,
            SERVICE_DOWN_ALERT_TITLE: self._liveness_is_healthy,
            VAULT_TRIP_ALERT_TITLE: self._vault_tripwire_is_clear,
            DATA_TRIP_ALERT_TITLE: self._data_tripwire_is_clear,
        }
        condition = conditions.get(title)
        if condition is None:
            return "nothing-to-reconcile"
        clear, note = condition()
        return self._seal_measured_incident(
            title, clear, note,
            via="a measured clear condition on a process that never raised it")

    def run(self) -> int:
        log(f"guardian starting: repo={self.repo} programs={self.programs}")
        sd_notify("READY=1")

        pending = self.state.unfinished_rollback()
        if pending:
            log(f"resuming interrupted rollback to {str(pending.get('to'))[:8]}")
            self.resume_rollback(pending)

        # The other thing a restart inherits: an ALERT.md whose incident ended while
        # the previous process was alive, or while it was dead, and whose recovery
        # latch died with that process. No tick below can seal it — every one of them
        # retracts on a latch this process never set — so it is settled here, once,
        # before the loop. Guarded because a stranded alarm is not worth a guardian
        # that will not start: the tick path catches its own check failures the same
        # way for the same reason.
        try:
            self.reconcile_stranded_alert()
        except Exception as exc:  # noqa: BLE001 — a stranded alarm never outranks booting
            log(f"ALERT.md reconciliation failed (continuing): "
                f"{type(exc).__name__}: {exc}")

        state = "armed"
        while True:
            try:
                state = self.tick()
                error = None
            except Exception as exc:
                log(f"tick error (continuing): {type(exc).__name__}: {exc}")
                state, error = "error", exc
            try:
                self._tick_outcome(error)
            except Exception as exc:  # noqa: BLE001
                log(f"tick error accounting failed: {exc}")
            self.heartbeat(state)
            sd_notify("WATCHDOG=1")
            self.maybe_selftest()
            time.sleep(self.interval)


#: Two more report-only headings for the same hourly data-root check (#3584). They are
#: here, at module level but BELOW `Guardian.evaluate_liveness`, rather than beside their
#: siblings at `RUNTIME_DATA_ALERT_TITLE`/:170 and `RUNTIME_DATA_ARRIVALS_ALERT_TITLE`/:234,
#: for one reason that is not taste: `tests/test_architecture_coverage_doc_claims.py`
#: pins `evaluate_liveness`'s head at :923 because `architecture/threat-model.md`'s T-26
#: cell cites that line number, so any net line added above it moves a citation a human
#: reads (#3577's whole point, and the re-point chain that test's comment block lists).
#: Below the head, the only anchor that moves is `main`, whose literal the same commit
#: re-points. Two headings, not one, because the two conditions are each other's opposite
#: and #3124 rules that a heading states the condition that fired: a section that could
#: read both "a name left the data root" and "a payload appeared in the quarantine" would
#: be retracted by the hour that contradicted half of it.
RUNTIME_DATA_DEPARTURES_ALERT_TITLE = "A name left the data root's top level"
TICK_ERROR_ALERT_TITLE = "Guardian ticks are failing"
#: `current.json` verdict for a promotion judged bad whose revert would not apply.
BAD_UNREVERTED = "bad_unreverted"
RUNTIME_DATA_QUARANTINE_LEDGER_ALERT_TITLE = "A quarantined stray has no ledger row"

#: The one title this watch raises, for all three of its readings (a leaf inside the
#: floor, a pair that is not there, a file that will not parse). One title, because
#: `Guardian.alert`'s same-title suppression and the daily note's fold both key on it,
#: and three titles for one fault is how an alarm gets skimmed.
CERT_LEAF_ALERT_TITLE = "The tailnet TLS leaf is expired, missing or unreadable"

#: Why the pair may be gone, in the words the alert publishes. Both causes have to be
#: named together or the alert misreads #2209's own fallback as a fresh fault:
#: `scripts/renew-tailnet-cert.sh` step 5 MOVES a pair it failed to renew into
#: `.expired-$HOST/` INSIDE the cert dir within 24 h of its notAfter and restarts
#: the frontend, precisely so Vite's `fs.existsSync` selection falls back to the
#: still-valid `lloyd.crt`. That is a designed degraded state, and an absent pair is
#: now as often that as a box the leaf was never minted on.
CERT_LEAF_ABSENT_CAUSES = (
    "Two causes produce a missing pair, and they need different fixes: the leaf was "
    "NEVER MINTED on this box (`tailscale cert <host>` has not been run here), or "
    "`scripts/renew-tailnet-cert.sh` QUARANTINED it (#2209) — a run that could not "
    "mint a replacement moved the pair into `.expired-<host>/` INSIDE the cert dir, "
    "off the two names Vite reads, so Vite would stop serving a dead leaf "
    "tailnet-wide and fall back to the private `lloyd.crt`. The second means a mint "
    "was REFUSED, and only the unit's own journal says why."
)

#: Where to go read, in every body this watch publishes. #1727's ruling made the
#: unit's non-zero exit the ONLY signal of a refused mint, and `git grep -E
#: 'is-failed|--failed|OnFailure'` across scripts/, workers/, app/ and
#: agent-services/ answers with two prose comments and no code path — no
#: `ConditionPathExists`, no `OnFailure=`, no reader of `systemctl --user --failed`.
#: The one check that does look at units cannot see it either:
#: `scripts/service_health_check.py:875` `_UNITS_FAIL_RE` matches `.timer` names, and
#: `scripts/maintenance/check-unit-enabledness.sh` asserts enabledness and arming, so
#: a `lloyd-cert-renew.service` that exits 1 daily keeps every row green.
CERT_LEAF_RENEW_READOUT = (
    "What the run said is in its journal — a refused mint writes no byte and leaves "
    "the pair exactly as it was, which is why the non-zero exit is the only signal, "
    "and nothing in the stack reads it:\n"
    "  journalctl --user -u lloyd-cert-renew.service -n 40 --no-pager\n"
    "`scripts/maintenance/check-unit-enabledness.sh` asserts only that the TIMER is "
    "enabled and armed, and `scripts/service_health_check.py`'s `_UNITS_FAIL_RE` "
    "matches `.timer` names, so a service that exits 1 every day keeps every "
    "published row green while Vite serves whatever pair the cert directory holds. "
    "The owner is safe to run by hand: "
    f"{policy.REPO}/scripts/renew-tailnet-cert.sh"
)


# ── tripwire clear conditions (#3106; module level and shared under #3502) ────────
def tripwire_is_clear(watch, snap=None) -> tuple[bool, str]:
    """Whether one tripwire's incident is over, from the two reads that watch owns.

    The tripwires were the only alarms in the file with no resolver because they
    were the only ones whose recovery is not a latch this process holds: a vault or
    data-root wipe is undone by a human restoring the tree and running
    `vaultwatch.py clear` / `datawatch.py clear`, and `clear()` unlinks the marker,
    re-baselines and persists — it never names the notifier, so the ALERT.md that
    orders the restore outlives the incident it was written for. The condition that
    IS measurable in-process is the same pair `vaultwatch.sync_gate` and
    `datawatch.snapshot_gate` already read to decide whether to let sync or a
    snapshot run: the marker is absent, and the tree evaluates clean against the
    watch's own baseline.

    Four answers come back False, and each is a case where a seal would be an
    all-clear nobody observed (#2056's rule, read from the retract side):

    * the marker is present — including one that exists but does not parse, which
      `tripped()` reports as `{"reason": "unreadable marker"}` rather than as
      absent, so an incident this process cannot read is never a closed one;
    * the root cannot be measured (`measure` answers None for a root it cannot
      `stat`) — an unreadable tree is not an intact one, and this is the same
      mistake the KG-unreadable path (#1525) and the shadow scan (#3109) refuse to
      make by answering `[]`;
    * the watch holds no baseline at all, which is a missing comparison rather than
      a favourable one;
    * the watch's own `judge` still finds the wipe (root missing, root replaced,
      the drop across the peak, or a top-level folder emptied), so the alarm is
      live and the file stays exactly as found.

    `snap` is the snapshot the caller's `tick()` already measured, passed so the
    clear condition is judged on a real reading of this root without walking it a
    second time every 5 s; a caller with no tick behind it — the startup
    reconciliation, or the hand-run note sweep — leaves it None and this reads the
    tree once.

    The True sentence is the text `resolve` writes into ALERT.md and the daily
    note, so it claims the measurement and nothing beyond it: it names the root,
    the count, and the absent marker, and it says explicitly that lifting the pause
    or the promotion hold is still someone's act — the guardian never lifted either.

    Why this sits at module level and not only on `Guardian` (#3502): the daily-note
    sweep has to answer the same question about a stranded tripwire block, and a
    second definition of "clear" is how a sweep clearance starts disagreeing with the
    wire that raised the alarm. `Guardian` is unreachable from that process without a
    notifier, a backend URL and a supervisor socket, and the two gates a reader might
    substitute — `vaultwatch.sync_gate` and `datawatch.snapshot_gate` — both answer
    True when the watch holds no baseline at all, which the third bullet above
    refuses. One body, three callers: `_vault_tripwire_is_clear`,
    `_data_tripwire_is_clear` and `scripts/maintenance/guardian_note_sweep.py`.
    """
    marker = watch.tripped()
    if marker:
        return False, (f"the {watch.what} tripwire marker is still set at "
                       f"{watch.marker} ({marker.get('reason')})")
    if snap is None:
        snap = vaultwatch.measure(watch.root, skip_top=watch.skip_top)
    if snap is None:
        return False, f"{watch.root} could not be measured at all this tick"
    if not watch.history:
        return False, f"{watch.root} has no baseline measurement on record"
    why = watch.judge(snap)
    if why:
        return False, f"the watch still reads the {watch.what} as damaged: {why}"
    return True, (f"{watch.root} measures {snap.total} files against this watch's "
                  "baseline and its "
                  f"{watch.what} tripwire marker is absent, so the restore-and-swap "
                  "instructions above are stale — this says the tree measures whole, "
                  "not that the worker pause or the promotion halt was lifted: that "
                  "is still whoever holds it")


def count_kg_rows(db_path: str) -> tuple[int | None, str]:
    """Total rows across the knowledge-graph store, read-only, and what was read.

    The second element is the store that was opened, or `""` when there was no
    path to open at all. It exists because a bare `None` could not tell an empty
    graph from no graph, and the caller reported either as "data intact" (#1525):
    the path is now in the log line, so a moved root cannot present itself as a
    healthy store.

    Still the guardian's own read-only handle, not `app.kg_store` — the watchdog
    runs system python on a staged snapshot and cannot import it. Unifying this
    counter with the promoter's (`scripts/automod/promote.py::count_kg_rows`),
    which resolve the same file by two different rules, is the follow-up #1525
    records rather than does.
    """
    import sqlite3
    if not db_path:
        return None, ""
    if not Path(db_path).exists():
        return None, str(db_path)
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            names = [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")]
            return sum(con.execute(f"SELECT count(*) FROM '{n}'").fetchone()[0]
                       for n in names), str(db_path)
        finally:
            con.close()
    except Exception:
        return None, str(db_path)


def count_vault_files(root: str) -> int | None:
    """Note files under the vault, counted the way the vault tripwire counts.

    `.git/**` is excluded (`vaultwatch.SKIP_DIRS`): git packs loose objects by
    the hundred, and a plain `rglob` read two such repacks as data loss —
    2026-09-09 22:01 (#537) and 2026-09-17 08:59 (#1206, 6075 → 5667 with the
    note count unchanged at 5622). `scripts/automod/promote.py` loads this
    same module for the pre-promotion count, so the two sides of the
    comparison share one definition.
    """
    snap = vaultwatch.measure(root)
    return None if snap is None else snap.total


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Lloyd self-modification guardian")
    p.add_argument("--repo", default=policy.REPO)
    p.add_argument("--state", default=str(policy.AUTOMOD_STATE))
    p.add_argument("--guardian-state", default=str(policy.GUARDIAN_STATE))
    p.add_argument("--supervisor-sock", default=policy.SUPERVISOR_SOCK)
    p.add_argument("--backend-url", default=policy.BACKEND_HEALTH_URL)
    p.add_argument("--mcp-url", default=policy.MCP_HEALTH_URL)
    p.add_argument("--programs", default=",".join(policy.WATCHED))
    p.add_argument("--interval", type=float, default=policy.TICK_SECONDS)
    p.add_argument("--once", action="store_true", help="single tick, then exit")
    p.add_argument("--no-external-alerts", action="store_true",
                   help="ledger and ALERT.md only — no vault note, desktop "
                        "notification or backlog task. Used by the drill so a "
                        "rehearsal cannot look like a production incident.")
    p.add_argument("--selftest", action="store_true", help="run the self-check and exit")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    g = Guardian(args)
    if args.selftest:
        import selftest
        ok = selftest.run(g, verbose=True)
        return 0 if ok else 1
    if args.once:
        state = g.tick()
        g.heartbeat(state)
        log(f"single tick → {state}")
        return 0
    return g.run()


if __name__ == "__main__":
    sys.exit(main())
