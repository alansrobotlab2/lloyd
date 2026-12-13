#!/usr/bin/env python3
"""
qmd index maintenance — nightly orphan prune + embedding backfill.

WHY THIS EXISTS (2026-08-06, backlog #380):
qmd never prunes its own index. Orphaned embedding chunks — rows in
`content_vectors` whose `hash` no longer exists in `content` — accumulate on
every re-index. Left alone for months they reached **2,948,805 of 2,962,138
rows (99.5%)**, a 24 GB index, and 700 ms of single-core CPU per vector query
(the vec search brute-force scans every vector and applies the collection
filter afterwards, so cost is O(total vectors) regardless of query scope).

It is not only a speed problem: orphans displace real results. A vec-only query
returned 4 hits before the first cleanup and 20 after, and eval multi-hop MRR
went 0.022 → 0.220.

Separately, `qmd status` can report documents that are indexed but never
embedded. 406 such documents had accumulated because embedding silently stalled
while the vec leg was crash-looping.

SAFETY CONTRACT — this runs unattended:
  * The daemon is NOT stopped. It was, until 2026-09-19: published 2.8.3's
    cleanup wanted the index to itself, and the stop stayed after the daemon
    moved to the fork, whose `cleanup` and `embed` are safe beside a running
    daemon (the watcher embeds under it all day, and
    `lloyd-qmd-cleanup.timer` cleans under it every night). Pending embeddings
    are never zero while the automod loop is writing, so "only when there is
    real work" meant every run: eight of the last eight took retrieval down
    and brought it back cold -- models reloaded, vector index rebuilt -- to
    embed one to four documents the watcher would have reached anyway.
  * A daemon found unhealthy after the mutating branch is still restarted, and
    being left unhealthy is still the one thing that makes the exit code non-zero.
    A daemon found unhealthy on a run that did nothing is NOT restarted: this run
    did not break it, and a quiet night is not the job's moment to restart a
    service it never touched. It reports and exits 1.
  * Every subprocess has a timeout.
  * The embedding backfill refuses a corpus-wide re-embed (#1367). Pending is
    counted per *configured model*, so editing one line — `models: embed` in
    ~/.config/qmd/index.yml — makes every hash in the index read as unembedded,
    and `pending_embeddings() > 0` used to turn that into an hour of
    `qmd embed` against the live index beside the serving daemon, unattended,
    nightly. Past EMBED_PENDING_MAX_RATIO of the index the run now records
    `model_change_suspected` and declines to embed; verify the switch was
    deliberate and run `qmd embed` by hand. A refused guard exits 0 — it is the
    check working, not a failed job — and is a report entry like drift.
  * A run whose embed did not embed says so (#1545). `qmd embed` exits 0 having
    written nothing whenever another live process holds
    ~/.cache/qmd/.qmd-embed.lock — the watcher holds it most of the day — and
    again when it finds nothing pending, so `rc == 0` never answered "did the
    vectors arrive". The embed's own last output line now rides in `actions`,
    `embed_ok` requires that it said it worked, the `after` block re-reads pending
    after the actions (AFTER_PENDING_RETRIES tries), and an `after` that is the
    same measurement as `before` on a run that asked for an embed is recorded as
    `embed_did_not_land` instead of reading as "nothing changed" — which is how
    the 2026-09-26 05:00Z run came to print `embed_ok: true` and a byte-identical
    before/after pair for a subprocess that embedded nothing in 0.3 s.
  * Exit code is non-zero only when the daemon is left unhealthy — a failed
    prune with a healthy daemon is a warning, not a page. Every run probes for it,
    including one that decided there was nothing to do (#958): before that, the
    no-op path returned 0 having never measured, which was the case that quietly
    passed. "Unhealthy" means the daemon answered no HTTP request on
    DAEMON_PROBE_URL within NOOP_HEALTH_RETRIES tries -- a listening-but-wedged
    daemon still reads healthy, and this job's probe does not claim otherwise.
  * Every run measures vec0 capacity (#844) -- allocated slots against live
    vector rows, read from the sqlite-vec shadow tables -- and reports a
    `need_capacity` verdict that fires independently of both orphan triggers.
    The orphan ratio cannot see this axis: sqlite-vec allocates fixed chunks and
    neither `qmd cleanup` nor VACUUM reclaims or reuses a dead slot, so on
    2026-09-18 an index at 7.2% orphans was 12.8% occupied (293 chunks, 766 MiB
    dead, 78% of the file). The verdict is a report entry, never an action and
    never an exit code.
  * The vec0 REBUILD IS RULED OUT as an action of this job. Measured by the one
    rebuild that has happened: the 2026-09-21 embedding-model switch rebuilt a
    side copy of the index and swapped it in, which re-embedded the corpus
    (tens of thousands of vectors, far past this job's EMBED_PENDING_MAX_RATIO
    guard) and left 56 chunks at 56% occupancy, 481 MB against 1.25 GB before.
    Dropping `vectors_vec` in place would leave retrieval with no vector leg for
    that whole re-embed, beside a daemon that no longer stops. So a fired
    capacity verdict means "do a side-copy rebuild by hand"; the reason rides in
    every report as `vec0_rebuild`.
  * The reported footprint is main + -wal + -shm. On 2026-09-20 and 09-21 the
    WAL stood at 100% of the main file, uncheckpointed, and a main-only size
    under-reported the index by half.
  * Every run also compares the tracked qmd collection template with the config
    the daemon actually reads, and records it as `config_drift` in the dated
    report (#1298). Since #3158 the same run compares a THIRD file, the eval
    pin's `<name>.yml`, against the live one it is generated from — those rows
    carry `pair: pin/live` and recommend `retake_pin`, because the template
    re-sync cannot reconcile that pair — and a run whose pin agrees names the
    pin's path, so a clean report shows what it called clean. Drift is a report
    entry and never an exit code: the job that fixes embeddings must not start
    failing over a stale tracked copy.
  * Every run also measures whether one configured collection's root contains
    another's, as `collection_overlap` (#2180). Two files agreeing is not the same
    property as one collection swallowing the others' directories: `subliminal` is
    rooted at the vault itself while all eleven other vault collections are
    subdirectories of it, so every one of those files is indexed a second time, and
    the run printed "template and live collections agree" over 6,423 redundant
    `documents` rows (13,328 active rows over 6,905 distinct hashes, measured
    read-only 2026-10-04). Report-only like drift, and for the same reason: the fix
    is a scope decision plus a config edit plus a re-index of what the serving
    daemon retrieves, which is a person's call (#844:141-142). It never changes the
    exit code and this job never narrows a collection.
  * Every run measures the files beside the live index and reports them as `stray`
    plus `stray_bytes` (#1598), and an acting run keeps exactly the newest
    `index.sqlite.bak*` copy — never one it cannot fall back on, and never one a
    re-run code-reference grep over Lloyd's own tree still matches, or whose
    `-wal`/`-shm` is newer than its own main file. Everything outside that series
    (`perfbench.sqlite`, `index.backup-*.sqlite`, the eval side-indexes this
    directory shares with `eval/contextual_titles.py`) is measured and left alone
    unless a release ruling names its side-copy stem (the next bullet), but not all
    in one bucket (#2481): one with an open handle held by a live
    process of this user — read off `/proc`, not inferred from its name — goes under
    `live_side_indexes` with its `-wal`/`-shm`, because calling running
    infrastructure somebody's abandoned backup is what made the queue's byte total
    track eval traffic instead of neglect; the rest go under `held_for_person`.
    Neither is deletable *by the series rule*: #844:141-142 ruled that deleting someone's
    backup database is not a code round's call, and `/home` is mounted `noatime`, so atime
    is not evidence of "unread" here and is not used as such — which is exactly why the
    only non-series file this job ever unlinks is one an explicit ruling named, with a
    reason and an item behind it. `--dry-run`
    deletes nothing; the plan is reported with `dry_run: true` instead.
  * A ruled *delete* runs in the acting sweep, through the mirror of the keep-list
    (#2723). #2481's owed entry was ruled "Delete it" at 2026-10-14T05:15:40 (owed-check
    `20261013_221241_owedcheck_4fc7`, routed to #2680), and 506,781,794 B of the 2026-10-04
    rehearsal side copy has sat in `held_for_person` quoting a superseded #844 reason ever
    since, because the executor that ruling named — an interactive session — executed
    nothing across three items, while the only thing that ever deletes in this directory
    is this nightly run. `KEEP_LIST_NAME` is the channel for *keeping*; `RELEASE_LIST_NAME`
    beside it, plus `RELEASED_STRAYS` in this file, is the channel for releasing: an entry
    names a side-copy STEM (`_check_side_name`'s rule, so never a path and never the live
    index) with a `reason` and a `source`, and `plan_stray_retention` moves that stem's
    `side_index_path` with its `-wal`/`-shm` and its `side_marker_path` out of
    `held_for_person` and into `planned`, reporting each in `release.released` carrying the
    entry's own reason and source; `apply_stray_retention` unlinks them, and
    `side_config_path` only once its database is gone. Three rails hold. #2481 outranks
    the list: a measured descriptor on the database, or a sidecar still reading as a
    current open (#2119), leaves every path of that stem held and unplanned
    (`release.blocked`). A release is deliberately NOT gated on `code_reference_hits`:
    that scan matches this file's own prose, which has to keep naming the file it is
    deciding (#2481's witness is a sentence at `main_database_of`), so the gate could
    never pass. And it fails closed — an entry with no `reason` or no `source`, or a list
    that will not parse, releases NOTHING and reports the error. That is `read_keep_list`'s
    rule pointed the other way: a keep-list that failed open deleted a copy somebody was
    reaching for, and a release-list that failed open would unlink a database somebody is
    reading.
  * A person's "keep this copy" ruling lives in a data file, not in a sentence
    (#2420). #2323 banned naming a candidate in any `*.py`/`*.ts`/`*.sh`/`*.yml`,
    and prose was always outside the code-reference scan, so after that ban nothing
    machine-readable could say *do not delete this one* — and the 2026-10-07 acting
    run unlinked a 1,327,300,608 B pre-wipe corpus copy and a 1,250,205,696 B one
    beside it while prose in two files said to keep them. So the run now consults an
    optional keep-list (`KEEP_LIST_NAME`, beside its own dated reports) before it
    classifies any `index.sqlite.bak*` candidate: an entry naming one — exactly, or
    by glob — with a `reason` and a `source` keeps that main file and its
    `-wal`/`-shm` out of `planned` and `apply_stray_retention` never unlinks them,
    and each held file is reported in the `held_for_person` shape carrying that
    reason and source. An absent or blank keep-list changes nothing at all; a
    keep-list the run cannot parse is a broken instruction rather than an absent
    one, so it reports the error and holds every candidate instead of deleting on
    the strength of a ruling it could not read. `code_reference_hits` and
    `CODE_REF_SUFFIXES` are untouched: the scan still holds what a live reader
    names, and this is the channel for what a *person* names.

Usage:
  python scripts/maintenance/qmd_index_maintenance.py            # act if needed
  python scripts/maintenance/qmd_index_maintenance.py --dry-run  # report only
  python scripts/maintenance/qmd_index_maintenance.py --force    # prune anyway

By hand only, never scheduled from a command line (#1992, see "the side-copy rebuild"
below). #3978 (Alan's ruling on #3119) added exactly one unattended swap, and it is a
Python call inside the nightly run, never one of these flags:
  ... --rebuild-side-copy NAME --dry-run   # print the commands, run none
  ... --rebuild-side-copy NAME             # BUILD: re-embed a side index and verify it
  ... --rebuild-side-copy NAME --swap      # SWAP: verify NAME and move it in

The two lines are two jobs, and #3314 split what they cost. The BUILD re-embeds the
corpus into `~/.cache/qmd/NAME.sqlite` — about 36 minutes, no service stopped, no effect
on this script's exit code — and it rebuilds a copy that already exists, which is what
makes it something a schedule could run to have one ready. The SWAP is the hand step:
with `NAME.sqlite` already on disk it only re-verifies that copy (its recorded row floor,
pending 0, a real vsearch, and that the live index has not outgrown it) and moves it in,
in seconds; with no copy on disk it builds first, because there is nothing to swap. The
old form — `--swap` on a line that also builds — still works, it just pays the 36 minutes
again for a copy that is already there. Since #3978 the nightly maintenance run may take
that step without a person — below `SWAP_OCCUPANCY_CEILING` occupancy, for the copy that
same run built or topped up, with the backup restored automatically if the check after the
swap fails (`scheduled_side_copy_swap`) — which is a relaxation of the ruling for that one
caller, granted on #3119, and for nothing else.

That rule is enforced for the third line, not just printed: `--swap` is the one flag
here that stops the serving path, so it is refused unless stdin is an interactive
terminal — exit 2, with the reason on stderr, before the route names a service, opens a
database or writes a report. `--rebuild-side-copy` on its own, with or without
`--dry-run`, is untouched by that rail: it is the rail's own reason for sitting behind
the dry-run early return, so the printed plan a person reads stays available to any
caller. A command line that asks for a swap gets a refusal, not a daemon restart, and no
flag, environment variable or marker file lifts it — the scheduled swap #3978 allows is
reached only in-process, from the `main()` that measured the occupancy and built the copy.

The THIRD way this file's BUILD line gets run is the nightly itself, detached, since #4654:
on a capacity night whose fresh projection is over `SCHEDULED_BUILD_BUDGET_S` — every such
night, now, since the budget admits a fresh build only below 44,371 live vectors and the
corpus passed that in 2026-11 — `scheduled_side_copy_build` re-execs exactly the
`--rebuild-side-copy rebuild-YYYYMMDD` line above through `spawn_detached_side_copy_build`,
with `start_new_session=True` so the build is in its own session and survives the pool timer
that would otherwise abandon it, its own log under the reflection reports, and the sentinel
at `~/.cache/qmd/.rebuild-inflight.json` fencing the next night out of minting a second copy
beside it. Not a fourth way: the child runs the same in-process route with `--swap` absent,
so nothing here reaches the swap rail, and it is given `QMD_ENV` explicitly rather than the
parent's environment, which is what keeps it embedding on the card qmd actually lives on.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.paths import PIPELINE_DIR  # noqa: E402

# The fork in ~/lloyd/qmd -- the build the daemon serves this index with, and
# since 2026-09-19 the only qmd on the machine. Until then this was the
# published @tobilu/qmd under ~/.bun: same version string (2.8.3), different
# commit, so the index had two writers that were not the reader.
# tests/test_qmd_single_build.py pins every caller to this one path.
QMD_CLI = Path.home() / "lloyd/qmd/dist/cli/qmd.js"
INDEX = Path.home() / ".cache/qmd/index.sqlite"
SUPERVISORCTL = Path.home() / ".local/share/uv/tools/supervisor/bin/supervisorctl"
SUPERVISOR_CONF = Path.home() / "lloyd/agent-services/supervisor/supervisord.conf"
SERVICE = "agent-qmd-daemon"
REPORT_DIR = PIPELINE_DIR / "reflection"

# The two qmd collection definitions. `LIVE_CONFIG` is the one the daemon reads
# and serves; `TEMPLATE_CONFIG` is the tracked copy an operator, a restore or a
# new host reads (SETUP.md "Collections"). They are separate files with no
# installer between them — nothing at runtime opens the template — so the only
# thing keeping them agreeing is the manual re-sync SETUP.md:631-635 prescribes,
# and between 2026-09-07 and 2026-09-19 nobody ran it: the template kept a
# `facts` collection the live file dropped and pointed `sessions` at
# ~/obsidian/sessions while the daemon had been indexing
# ~/lloyd/_pipeline/vault-derived/sessions the whole time (#1298).
REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_CONFIG = REPO_ROOT / "agent-services/conf/qmd-index.yml"
LIVE_CONFIG = Path.home() / ".config/qmd/index.yml"
# The documented re-sync, in the direction that reconciles a diverged template:
# the daemon's file is what is true, so it is copied *onto* the template
# (SETUP.md:631-635). Run from the repo root.
RESYNC_COMMAND = "cp ~/.config/qmd/index.yml agent-services/conf/qmd-index.yml"
RESYNC_DIRECTION = "live -> template (the file the daemon reads is the truth)"
# #2750: the same live file, for the remedy that edits one field of it by hand
# rather than overwriting the template with it. Spelled with a tilde because that
# is how RESYNC_COMMAND spells it, and a path that resolves in the report but not
# in the operator's shell is a lead they cannot follow.
NARROW_REMEDY_TARGET = "~/.config/qmd/index.yml"
#: The two remedies a drift row can recommend, in its `recommend` field.
#: `live_to_template` is the documented re-sync above; `template_to_live` is for
#: a difference the template itself records as a ruling (#2750), where the
#: re-sync would be the revert.
RECOMMEND_RESYNC = "live_to_template"
RECOMMEND_NARROW = "template_to_live"
#: The eval pin's qmd config — the THIRD file declaring these collections
#: (#3158), and the one this check did not read: the pin's copy sat at the
#: pre-#2180 vault-wide `subliminal` pattern from 2026-09-25 to 2026-10-22 while
#: this job published `in_sync: true`, because only the template and the live
#: file were in its compared set. Named by the convention that WRITES it
#: (`scripts/automod/evalpin.py`: `PIN_INDEX_NAME` + ".yml" under the qmd config
#: dir), and `test_the_pin_config_name_matches_the_pin_that_writes_it` pins the
#: two spellings together — a pin renamed on this side alone would silently put
#: the check back to comparing nothing.
PIN_CONFIG_NAME = os.environ.get("LLOYD_EVALPIN_INDEX", "evalpin") + ".yml"
#: A drifted pin copy is not reconciled by the template re-sync above: the pin's
#: file is generated from the LIVE file by `evalpin.sync_pin_config` every time a
#: pin is taken, so the remedy is to run that generator — never to copy the
#: template anywhere, and since #3158, never to hand-copy the live file onto it
#: either. The trailing annotation names both ends of what the generator does,
#: because the file it writes begins "GENERATED by scripts/automod/evalpin.py::
#: sync_pin_config each time a pin is taken — do not hand-edit and do not
#: hand-copy", and the constant used to recommend precisely that forbidden copy:
#: `cp ~/.config/qmd/index.yml ~/.config/qmd/evalpin.yml`, printed at the drift row
#: and published under `retake_pin_command` in the dated artifact. #3394.
RECOMMEND_RETAKE_PIN = "retake_pin"
#: Repo-root-relative like `RESYNC_COMMAND` above, whose second operand is
#: `agent-services/conf/qmd-index.yml`; the report's convention is that the reader
#: is standing in the checkout. The call prints the report `sync_pin_config`
#: returns, which is what tells the operator whether the sync was WRITTEN or
#: RECORDED-AND-REFUSED (evalpin.py:426 — a refusal there is reported in
#: `sync_refused`, never raised, so a silent run would not be a successful one).
RETAKE_PIN_COMMAND = (".venvs/lloyd/bin/python -c 'from scripts.automod.evalpin import "
                      "sync_pin_config; print(sync_pin_config())'"
                      f"   # regenerates ~/.config/qmd/{PIN_CONFIG_NAME}"
                      " from ~/.config/qmd/index.yml")
RETAKE_PIN_DIRECTION = ("live -> pin config (`evalpin.sync_pin_config` regenerates it "
                        "on the next pin; retaking a pin is what reconciles this)")

# Prune when orphans exceed this share of all vectors. The threshold was set
# when a cleanup cost a daemon stop; it no longer does, and the nightly
# `lloyd-qmd-cleanup.timer` prunes unconditionally, so this is the backstop for
# a day that outruns it (2026-09-19: 17% by evening, fifteen hours after the
# 04:45 cleanup) rather than the primary.
ORPHAN_RATIO_TRIGGER = 0.20
# Floor, in absolute rows, so a nearly-empty index doesn't trip the ratio on
# noise. It is a floor and not a second gate: the two were ANDed at 50,000,
# which on a ~21,000-vector live corpus meant the ratio had to reach ~70%
# before the AND could pass — the absolute trigger sat above the entire live
# index, so `ORPHAN_RATIO_TRIGGER` was unreachable and the prune never ran on
# ratio alone. Found 2026-09-07 at 65% orphans (38,910 of 59,897) with
# `need_prune: false`, costing ~49% of every vec query. A threshold that can
# only fire when the corpus is mostly garbage is not a safety margin.
ORPHAN_ABS_TRIGGER = 2_000
# Cap on the unattended embedding backfill (#1367), as a fraction of the
# `documents` count this job already reports. It exists because `qmd status`'s
# pending number is counted per *configured model*:
# `getHashesNeedingEmbedding` (qmd/src/store.ts:2561-2580) LEFT-JOINs on
# `model` + `embed_fingerprint` rather than on the content hash, so editing the
# single `models: embed` line in ~/.config/qmd/index.yml to any other
# same-dimension model makes every hash read as unembedded. Measured read-only
# against the live index at triage (2026-09-22): 10,798 pending = every active
# distinct hash, over 16,127 `documents` rows — ratio 0.67. The ordinary nightly
# figure in the three most recent reports is 0, 3 or 2, so this fraction sits
# orders of magnitude clear of real work and is nowhere near tuning away: what
# it separates is a handful of new documents from a full rewrite of the live
# vector table while the daemon serves from it. Two models cannot share
# `vectors_vec` — it is keyed `hash_seq` with no model column, and only a
# *dimension* change is caught (qmd/src/store.ts:1518-1523) — so an interrupted
# same-dimension re-embed leaves both models' vectors in one cosine table,
# indistinguishable at query time. That is the state being protected, not the
# hour of GPU.
EMBED_PENDING_MAX_RATIO = 0.25
# WAL reset (#2709). The live index's WAL sat at 99.5-100.6 % of the main file on every
# nightly report from 2026-10-01 to 2026-10-14 (main 886 MiB, WAL 891 MiB on the 10-14
# run, whose `before` and `after` footprints are byte-equal - measured, changed
# nothing), and no reachable path could reset it: the only `PRAGMA wal_checkpoint`
# against a qmd index is inside `swap_side_copy`, which checkpoints the SIDE copy and is
# gated behind an interactive stdin (#2458), so a scheduled run never reaches it.
#
# Two gates, not one. The RATIO says this WAL is abnormal FOR THIS DATABASE - a WAL at a
# few percent of main is ordinary in-flight write traffic. The ABSOLUTE floor says the
# reclaim is worth the lock it costs: `PRAGMA wal_checkpoint(TRUNCATE)` takes the WAL
# write lock on a daemon that is serving queries, and taking it to reclaim a
# kilobyte-scale WAL is a bad trade whatever the ratio says. That collision is not
# incidental: the rule this job already carries (#1598, "the live trio is never this
# job's to touch", asserted by tests/test_qmd_index_maintenance.py) is precisely a
# prohibition on mutating the live `-wal`, and it is only enforceable while the acting
# path leaves a small WAL alone. 16 MiB is fifty times below the smallest WAL ever
# measured here (804 MiB on 2026-10-12) and four orders above a fixture's.
WAL_TRUNCATE_TRIGGER = 0.5
WAL_TRUNCATE_MIN_BYTES = 16 * 1024 * 1024
#: SQLite's own 16-byte magic, checked byte-for-byte before a connection is opened.
SQLITE_HEADER = b"SQLite format 3\x00"
# How long the checkpoint's own connection waits for the WAL write lock before it
# reports busy. No measurement sets this number: the qmd daemon was measured holding
# ZERO file descriptors on the index (a /proc/*/fd scan, a /proc/*/maps scan and `fuser`
# all empty against 770 visible PIDs), so nothing here knows what real contention on
# this database costs in wall clock. It is the sqlite3 driver's own default busy
# timeout, stated rather than inherited so that changing it is a decision.
CHECKPOINT_BUSY_TIMEOUT_S = 5.0
# vec0 capacity verdict (#844). Occupancy is live vector rows over allocated
# slots; the dead-MiB floor plays ORPHAN_ABS_TRIGGER's part, so a small index
# does not trip on a ratio over a few chunks. At the 2026-09-18 shape (12.8%,
# 766 MiB dead) both are far past; after the 09-21 rebuild (56%) neither is.
CAPACITY_OCCUPANCY_TRIGGER = 0.25
CAPACITY_DEAD_MIB_FLOOR = 256
#: Lead-time bound (#3072), the upper edge of the band in FRONT of the red trigger.
#: `capacity_verdict` is red-only and fires once occupancy drops below 0.25, which is
#: the night the hand rebuild is already overdue: the measured decay after the
#: 2026-10-05 swap walked 0.822 (10-06) down to 0.3285 (10-20) at 0.0134–0.0189
#: occupancy/night with `need_capacity: false` on every one of those nightly reports,
#: so the first red exit was a person's first notice of a 37-minute job. Between 0.50
#: and 0.25 the same measurement is ~12 nights of notice at that rate, which is why
#: the bound is 0.50 and not simply "not yet red" — 0.822 is the night after a
#: rebuild, and a warning printed for two weeks after every swap is one nobody reads.
#: `_exit_code` deliberately does not read this band: a notice, not a second alarm.
CAPACITY_APPROACHING_OCCUPANCY = 0.50
#: Occupancy strictly below which the nightly run takes the vec0 side-copy SWAP itself
#: (#3978, Alan's 2026-11-08 ruling on #3119). Three numbers set it, all measured:
#: `CAPACITY_APPROACHING_OCCUPANCY` (0.50) is the night the BUILD starts, so the ceiling
#: must sit below it or there would be no copy to take; `CAPACITY_OCCUPANCY_TRIGGER`
#: (0.25) is the red night AND this function's own floor, because its one production
#: caller sits under `if report["capacity_approaching"]`, which is False below the trigger
#: — so the band a nightly can actually hand it is [0.25, 0.35), and a fired night reaches
#: neither this SWAP nor the scheduled BUILD beside it.
#: Whether 0.35 is the right number is RULED, not owed: #3978's 2026-11-16 owed-check run
#: said keep 0.35, do not raise or lower it, and retired the two-observed-threshold-nights
#: precondition — a guard against a fired red night arriving before the nightly could swap,
#: which that same caller bounds, since a fired night attempts no swap at all.
#: No occupancy/night rate is quoted here, deliberately: an occupancy/night figure is a
#: function of the allocation it is measured against, and a swap rewrites that denominator
#: — reclaiming dead slots shrinks `allocated_mib` far faster than it moves the live row
#: count, so occupancy RISES while the footprint falls. Measured across the 2026-11-20
#: swap: `qmd-side-copy-rebuild-20261108-2026-11-20T050054.json` puts `side_after.vec0` at
#: occupancy 0.7511 over 464.0 MiB with 89216 live rows where the live index it replaced
#: stood at 0.3419 over 1020.0 MiB with 89277 rows, and
#: `qmd-index-maintenance-2026-11-21.json` reads 0.6691 over 528.0 MiB with 90436 live rows
#: the next morning — -0.0820 in the one night since, on a 464 MiB base. Slack in nights is
#: therefore a property of the allocation and of whichever copy is standing, not of this
#: constant, and one post-swap threshold night is far too thin a sample to re-derive a
#: ruled number from. Both reports are committed under `tests/fixtures/`, and
#: `tests/test_qmd_doc_claims.py` re-derives every figure above out of them on every run.
#: Read only by `scheduled_side_copy_swap`; `--swap` from a command line never consults it.
SWAP_OCCUPANCY_CEILING = 0.35
VEC0_REBUILD_RULED_OUT = (
    "ruled out as an unattended action: the one measured rebuild (2026-09-21 "
    "model switch) was a side copy re-embedded in full and swapped in, 1.25 GB "
    "-> 481 MB, 56% occupancy after; an in-place drop would leave the serving "
    "daemon with no vector leg for the whole re-embed. A fired need_capacity means a "
    "side copy has to be built and then swapped in: the BUILD is this script's own "
    "`--rebuild-side-copy NAME`, needs no terminal and may run unattended, and the "
    "SWAP is the half a person does from a terminal (#3314). Since #3460 the nightly "
    "run whose report reads `capacity_approaching` is what launches that BUILD, and "
    "since #3978 the same nightly run takes that SWAP itself when its own measured "
    "occupancy is below 0.35 — for the copy it built or topped up in that same run, with "
    "the backup put back automatically if the check after the swap fails. A command-line "
    "`--swap` still needs a terminal.")

#: qmd's card, GPU 0 since 2026-12-08 (GPU 4 from 2026-11-10, a372c876, until that
#: card was cleared for another use). This dict is qmd's FOURTH runner: every qmd CLI call this route
#: makes passes it as `env=`, and `subprocess` replaces the child's environment
#: wholesale, so the card named here is the card the nightly's `qmd embed` — a
#: multi-GB GGUF load — lands on. Until #4572 it named the card qmd had been moved
#: OFF of, which no guard could see because the three #4473 sweeps read only
#: `conf.d` and `systemd`, never a Python dict. `tests/test_gpu_placement_comments.py`
#: now parses this dict and compares its card to the one
#: `agent-services/supervisor/conf.d/agent-qmd-daemon.conf` pins, naming both cards on
#: a mismatch: a card move is a sweep over the confs, `lloyd-qmd-cleanup.service` and
#: this file together, and the test goes red on the file that gets missed.
#:
#: `QMD_LLAMA_GPU=cuda` is the value all three service runners set. Without it the
#: fork's `auto` device mode can pick its Vulkan build, and ggml-vulkan then creates a
#: logical device for every GPU it can see — measured 2026-11-25 on a box with GPU 1 at
#: 95,094/97,887 MiB and GPU 2 at 24,168/24,576 MiB, that aborts the model load with rc
#: 134, which #4571 misread as a broken CLI. The env rule for a hand `vsearch`, and the
#: `qmd doctor` reading that identifies which card a load actually landed on, are in
#: `~/obsidian/skills/qmd-index-maintenance/daemon-health-probe.md`.
QMD_ENV = {
    "HOME": str(Path.home()),
    "PATH": f"/opt/cuda/bin:{Path.home()}/.local/bin:/usr/local/bin:/usr/bin:/bin",
    "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
    "CUDA_VISIBLE_DEVICES": "0",
    "CUDA_PATH": "/opt/cuda",
    "CUDA_HOME": "/opt/cuda",
    "LD_LIBRARY_PATH": "/usr/lib:/opt/cuda/lib64",
    "QMD_LLAMA_GPU": "cuda",
    "QMD_VEC_BACKEND": "bit",
}


#: Post-action pending re-read (#1545). `inspect_index()` reports no pending
#: figure, so before this the job's own report could not show the number it was
#: launched to move: `pending_embeddings()` was called exactly once, before any
#: action. Three tries five seconds apart is bounded on purpose — a wedged embed
#: must not turn a nightly job into a hang — and long enough to cover the case
#: the 2026-09-26 run had: the watcher embedding under its own lock while this
#: process was still alive.
AFTER_PENDING_RETRIES = 3
AFTER_PENDING_SLEEP_S = 5

#: Substrings that mean "`qmd embed` exited 0 and wrote no vectors". All three are
#: early returns in `vectorIndex()` (the fork's `src/cli/qmd.ts`): the embed-lock
#: skip at :2173-2178 printing `EMBED_LOCK_BUSY_MESSAGE`
#: (`src/cli/embed-lock.ts:99-100`), the nothing-pending case at :2187-2191, and
#: no-text-to-embed at :2240. The lock skip is this job's *normal* outcome — the
#: watcher holds `~/.cache/qmd/.qmd-embed.lock` most of the day, which is exactly
#: why "pending is never zero while the loop is writing" (header above). So
#: `rc == 0` on the embed leg answers "the process finished", never "the vectors
#: arrived", and the run's own report is the only surface that could say so.
EMBED_NO_WORK_MARKERS = (
    "Another embed process is already running",
    "already have embeddings",
    "No non-empty documents to embed",
)


def _last_line(out: str) -> str:
    """The subprocess's own last non-empty sentence, or ""."""
    lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def embed_did_work(rc: int, out: str) -> bool:
    """True only when `qmd embed` both exited 0 and did not say it skipped.

    rc 0 is necessary and not sufficient: see EMBED_NO_WORK_MARKERS. The exit code
    is still checked first, so a crash reads False without parsing its output.
    """
    if rc != 0:
        return False
    return not any(marker in out for marker in EMBED_NO_WORK_MARKERS)


def pending_after_action(retries: int = AFTER_PENDING_RETRIES,
                         sleep: float = AFTER_PENDING_SLEEP_S) -> int:
    """Re-read pending now that the actions have run, retrying while it is nonzero.

    `sleep` and `retries` are parameters so a test can pin the bound without
    waiting five seconds per try. -1 (unreadable) keeps being retried: it is not
    zero, and a run that cannot finish measuring says so rather than reporting a
    clean zero it never saw.
    """
    pend = pending_embeddings()
    for attempt in range(retries - 1):
        if pend == 0:
            break
        time.sleep(sleep)
        pend = pending_embeddings()
    return pend


def snapshots_identical(before: dict, after: dict) -> bool:
    """True when the two index reads are the same measurement.

    `after` carries `pending_embeddings`, which `before` cannot (the pre-run figure
    lives at the top of the report), so comparing the blocks whole would find a
    difference on every run and the check would prove nothing.
    """
    a = {k: v for k, v in after.items() if k != "pending_embeddings"}
    return a == before


def _sh(cmd: list[str], timeout: int, env: dict | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"timeout after {timeout}s"
    except Exception as e:  # noqa: BLE001
        return 1, repr(e)


def supervisor(action: str, timeout: int = 120, service: str = SERVICE) -> tuple[int, str]:
    return _sh([str(SUPERVISORCTL), "-c", str(SUPERVISOR_CONF), action, service], timeout)


def index_footprint(index: Path) -> dict:
    """Bytes of the main file, its -wal and its -shm, and their total.

    The WAL is part of what the index costs on disk; a size read off the main
    file alone printed 1254 MB on 2026-09-20 against a real 2.5 GB.
    """
    parts = {}
    for key, path in (("main", index),
                      ("wal", index.with_name(index.name + "-wal")),
                      ("shm", index.with_name(index.name + "-shm"))):
        parts[key] = path.stat().st_size if path.exists() else 0
    return {"total": sum(parts.values()), **parts}


# ---- #1598: the files beside the live index ----------------------------------
#
# On 2026-09-27 `du -sh ~/.cache/qmd/*` found four non-live databases there: the
# 09-07 `index.backup-*.sqlite` (998 MB), two model-switch copies from 09-19 and
# 09-21 (1.25 GB and 1.27 GB) and `perfbench.sqlite` (1.24 GB) — 4,863,918,080 B in
# total against a live `index.sqlite` of 582,688,768 B — while the nightly run
# printed `need_prune False`, exit 0 and nothing about them. `index_bytes` is
# main+wal+shm of the *live* index, so the pile was invisible to the job's verdict
# and every run inherited nobody's number. #844 closed on 2026-09-24 carrying #855's
# "decide their retention in the same change" unexecuted, and #855, #408 and #1126
# are closed too: a closed item is not an owner. This job is the only one that looks
# at the directory at all — `lloyd-qmd-cleanup.service` runs `qmd.js cleanup`, which
# prunes vectors *inside* the live DB, and the `retention-sweep` skill bounds nine
# stores and `~/.cache/qmd` is not one of them.
#
# No concrete `index.sqlite.bak-<date>` name is spelled out anywhere in this file,
# and that is deliberate: `code_reference_hits` below matches a candidate's exact
# filename against the text of every `*.py`/`*.ts`/`*.sh`/`*.yml` in this tree, so a
# mention of one here would "find a reader" in the file that is deciding its fate —
# prose mistaken for a program, and a hold nobody could justify afterwards. That is not
# hypothetical: on 2026-10-06 two candidates totalling 2,577,506,304 B were held by
# prose in this tree, one of them by a docstring in this very file that substring-matched
# the base name through its `-wal`. A measured name belongs in the report that measured
# it (`tests/fixtures/*.json`, which `CODE_REF_SUFFIXES` does not read), never in scanned
# source, and `tests/test_qmd_index_maintenance.py` re-derives both halves of that rule.
#
# LIVE_SIDECARS are sqlite's own companions, not separate copies of anything.
LIVE_SIDECARS = ("-wal", "-shm")
#: qmd's own lock files, as they appear in the index directory. Not inventory: `~/.cache/qmd
#: /.qmd-embed.lock` is created by an embed for the seconds it runs and unlinked by its
#: holder, so a run overlapping a watcher cycle finds one there and finds nothing of the
#: sort it is being asked to triage. #3247 measured what counting it cost: the 2026-10-24
#: report's entire human delete queue — `held_for_person` had exactly one entry, that
#: 8-byte lock, already unlinked by the time anyone read the artifact — and its `stray`
#: headline overstated the backlog by a file no person can rule on.
#:
#: They are excluded from the inventory rather than classified as someone's call, for two
#: reasons. A held entry that names a file which no longer exists is a question nobody can
#: answer, and the file is not a candidate for deletion either: `qmd/src/cli/embed-lock.ts:44`
#: creates it with `{flag: "wx"}` and **closes the descriptor**, keeping liveness in the
#: name plus the PID inside it — so #2481's open-handle witness, which measures descriptors,
#: can never report a live embed lock as a `live_side_index`. Whatever safety a widening of
#: the delete rule leans on has to be this exclusion and the deletable-name rail in
#: `apply_stray_retention`, not a handle check.
QMD_LOCK_GLOBS = (".qmd-*.lock",)
# The side-copy series a rebuild leaves behind (`index.sqlite.bak-<something>`).
BACKUP_INFIX = ".bak"
#: How much newer than its own main file a `-wal`/`-shm` may be and still be the copy
#: rather than a reader (#2119). A `cp` stamps a database and then its sidecars a few
#: milliseconds apart and never returns to them: the 2026-09-19 copy in `~/.cache/qmd`
#: has main at 1789875257.592136740 and `-wal` at 1789875257.594136775 — 2.0 ms newer,
#: 0 bytes, unmodified since it was made — and with no window that artifact held
#: 1,250,205,696 B unreclaimable across every run from 2026-09-28 to 2026-10-03, on a
#: reason ("something has opened it read-write since") that was false on its face. The
#: touches that *do* mean a reader are days wide: the 2026-09-27 pile had
#: the 09-21 copy's `-wal` at 09-24 13:36 and both `-shm` files at 09-24 14:07 against
#: main files from 09-19 and 09-21, and both `-shm` files were stamped again
#: 2026-10-02 19:11:48 and 19:12:39 — 51 s apart, the evening before that night's run.
#: 60 seconds leaves the 2 ms artifact four orders of magnitude below it and the
#: tightest days-wide touch on record three orders above, so it separates the copy from
#: the reader without ever having to decide between two candidates that are days apart.
SIDECAR_COPY_TOLERANCE_S = 60.0
#: What this job names its own dated reports. `previous_run_started` reads the series
#: and `_write_report` writes it, so the pattern lives in one place.
REPORT_PREFIX = "qmd-index-maintenance-"
#: The one place a person's "do not delete this copy" ruling can live (#2420). It sits in
#: the same directory as this job's dated reports and must never be mistaken for one, so
#: the name carries no `REPORT_PREFIX`: `previous_run_started`'s glob cannot read it as an
#: earlier run's `ran_at` (which would move the #2119 sidecar bound out from under the
#: hold), and `_write_report`'s dated name can never land on it. It is written by a hand:
#: nothing in this module creates, edits or deletes it.
KEEP_LIST_NAME = "qmd-stray-keep-list.json"
#: The mirror of `KEEP_LIST_NAME` (#2723): where a ruled *delete* lives, in the same
#: directory, named so `previous_run_started`'s glob can never read it as a report and
#: `_write_report`'s dated name can never land on it. Unlike the keep-list it is
#: OPTIONAL and is not the only release route — see `RELEASED_STRAYS`, which is the
#: seed a round can actually write, because this directory is outside the repo and no
#: unattended change may create a file in it.
RELEASE_LIST_NAME = "qmd-stray-release-list.json"
#: The ruled deletes this job carries in code, where a review can read them (#2723).
#: One entry per side-copy stem, each with a `reason` and a `source`; the paths it owns
#: are derived (`release_paths_for`), never listed here. These two exist because a
#: ruling that names an interactive session as its executor has no executor: #2481's
#: owed entry was ruled "Delete it" on 2026-10-14 and nothing ran, so the 506,781,794 B
#: of the 2026-10-04 rehearsal has been re-measured as `held_for_person` by ten nightly
#: runs since, each quoting a #844 reason that ruling superseded.
#:
#: A release is NOT checked against `code_reference_hits`, and has to be read as
#: exempt rather than as an oversight. That scan walks `REPO_ROOT` with a plain
#: substring test, and this module's own prose is its most durable hit:
#: `main_database_of` and the #2481 paragraph in `plan_stray_retention` both name
#: `rebuild-20261004.sqlite` because they are the explanation of why the bucket split
#: exists. A gate that refused to delete a file any `*.py` mentions could therefore
#: never pass for as long as this file is honest about it — and deleting those two
#: sentences to make it pass would remove the reason the `live_side_indexes` bucket was
#: built. `test_a_released_stem_is_released_although_its_own_module_names_it` pins the
#: exemption by measuring the hit and releasing anyway.
RELEASED_STRAYS: tuple[dict, ...] = (
    {"name": "rebuild-20261004",
     "reason": ("the 2026-10-04 rehearsal side copy: the swap that shipped the fix was "
                "the next day's rebuild-20261005, and the newest index.sqlite.bak* copy "
                "this job already keeps is the fallback, so this is not anyone's only "
                "copy of anything (#2481 owed entry 2, ruled 'Delete it' "
                "2026-10-14T05:15:40)"),
     "source": "#2680"},
    {"name": "rebuild-20261005",
     "reason": ("its database was renamed to index.sqlite by the 2026-10-05 swap and the "
                "pre-swap live index it left behind is the retained newest `.bak*` copy, "
                "so what is left of this name is only the config the rebuild route "
                "copied beside it — a byte-identical duplicate of ~/.config/qmd/index.yml "
                "(measured with cmp, 2026-10-14), which the live file already is"),
     "source": "#2723"},
)
# What counts as "Lloyd's own code" when asking whether a file still has a reader.
# Prose is deliberately absent: the four 2026-09-27 strays are named in
# `architecture/qmd.md` and `qmd/WORKLOG.md` and opened by no program, and the
# excluded trees are neither ours nor read by us.
CODE_REF_SUFFIXES = {".py", ".ts", ".sh", ".yml"}
CODE_REF_EXCLUDED_DIRS = {".venvs", "llama.cpp", "qmd", "node_modules", ".git"}
#: Where `open_handle_holders` asks who has a file open. Linux publishes every process's
#: file-descriptor table as a directory of symlinks to the open files themselves, and
#: reading another process's table is permitted only to its owner and root — so the
#: answer is a measurement this job can always take of its own user's processes, needs no
#: new dependency for, and takes in one pass over a directory that costs nothing to walk.
PROC_ROOT = Path("/proc")


def _live_index_names(index: Path) -> set[str]:
    """The three files that *are* the live index: the DB and its two sqlite sidecars."""
    return {index.name, *(index.name + s for s in LIVE_SIDECARS)}


def _is_qmd_lock(name: str) -> bool:
    """Is this index-directory name one of qmd's own lock files (#3247)?

    Case-sensitive on purpose: `fnmatchcase`, because the names on disk are written by
    qmd and a pattern that folded case would also match a `.QMD-EMBED.LOCK` nobody
    recognises as infrastructure.
    """
    return any(fnmatch.fnmatchcase(name, g) for g in QMD_LOCK_GLOBS)


def stray_files(index: Path | None = None) -> dict:
    """Measure every regular file in the index directory that is not the live index.

    Directories are excluded (`models/` and `dist.prev-*/` are qmd's own, and their
    contents are not this job's to count), as are symlinks, which are not regular
    files, as are qmd's own lock files (`QMD_LOCK_GLOBS`), which are neither a backup
    nor an index but an embed in progress. A missing directory is a measured empty
    pile, never an exception: this runs on every report, including a night that found
    no index at all.

    Excluding the locks here rather than in `plan_stray_retention` is what makes the
    two halves agree: this is the only inventory, and both its readers — the
    classifier's `outside` list and the report's `stray`/`stray_bytes` — take their
    numbers from it, so a lock cannot be missing from one headline and present in the
    other.
    """
    index = INDEX if index is None else index
    d = index.parent
    files: list[dict] = []
    if d.is_dir():
        live = _live_index_names(index)
        for p in sorted(d.iterdir()):
            if p.name in live or _is_qmd_lock(p.name) or p.is_symlink() or not p.is_file():
                continue
            st = p.stat()
            files.append({
                "name": p.name,
                "bytes": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            })
    return {"files": files, "bytes": sum(f["bytes"] for f in files)}


def code_reference_hits(names: list[str] | set[str],
                        root: Path | None = None) -> dict[str, list[str]]:
    """Which of `names` appear in Lloyd's own code, and in which files. One walk.

    This is the grep gate #855 asked for — delete "unless a named benchmark still
    reads it" — re-run at the moment of the delete rather than inherited from a
    closed item's note. It is one pass over the tree answering every name at once,
    because the question is symmetric and doing it per-file multiplies a ~0.4 s walk.
    """
    root = REPO_ROOT if root is None else root
    wanted = sorted(set(names))
    hits: dict[str, list[str]] = {n: [] for n in wanted}
    if not wanted or not root.is_dir():
        return hits
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in CODE_REF_EXCLUDED_DIRS)
        for fn in filenames:
            if Path(fn).suffix not in CODE_REF_SUFFIXES:
                continue
            p = Path(dirpath) / fn
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rel = p.relative_to(root).as_posix()
            for n in wanted:
                if n in text:
                    hits[n].append(rel)
    return hits


def bak_series(index: Path | None = None) -> list[Path]:
    """The `index.sqlite.bak*` main files, newest mtime first.

    Sidecars are excluded even though a copy's own `-wal` or `-shm` matches the same
    prefix as a string — the file suffixes in `LIVE_SIDECARS` are what say so, and no
    concrete backup name is spelled out here to show it, for the reason the block above
    `LIVE_SIDECARS` gives. A sidecar is not a copy of anything: it belongs to the
    database beside it, and counting it would let a 0-byte WAL be "the newest backup"
    and put the real copy on the delete list. Name order is not the key — the date
    inside a name is whoever made it, so mtime is what decides which copy is newest.
    """
    index = INDEX if index is None else index
    d = index.parent
    if not d.is_dir():
        return []
    mains = [p for p in d.iterdir()
             if p.name.startswith(index.name + BACKUP_INFIX)
             and not p.name.endswith(LIVE_SIDECARS)
             and not p.is_symlink() and p.is_file()]
    return sorted(mains, key=lambda p: (p.stat().st_mtime, p.name), reverse=True)


def run_started(at: float | None = None) -> datetime:
    """When a run began, in the shape its stamp is written: local clock WITH its offset.

    #3665. This used to be a bare `datetime.now()`, and a naive stamp cannot be read
    back as the instant it was written during the autumn repeated hour. America/
    Los_Angeles fell back on 2026-11-01, so the local hour 01:00–01:59 occurred twice:
    `datetime.fromtimestamp` carries the right `fold` for the second pass, but
    `.isoformat()` does not serialise a fold, so the report on disk says only `01:30`
    and `datetime.fromisoformat` resolves it to the *first* pass — one hour early. A
    bound one hour early is the unsafe direction for #2119's hold: it releases a held
    `-shm` sidecar an hour before the previous run started. Measured at the fold, the
    naive round-trip is −3600 s and this expression's is 0.0 s, because the offset
    (-08:00 on the second pass, -07:00 on the first) says which pass it was.

    The local date is unchanged — `f"{naive:%Y-%m-%d}" == f"{aware:%Y-%m-%d}"` — so the
    dated report name `_write_report` builds is the same file it always built.

    `at` exists because the fold cannot be waited for. It happens once a year and lasts
    one hour, so a check that only runs inside that window is a check that does not
    run: passing an epoch asks this same expression what it would have stamped then.
    """
    return (datetime.now() if at is None else datetime.fromtimestamp(at)).astimezone()


def previous_run_started(report_dir: Path | None = None) -> float | None:
    """When the run before this one began, in epoch seconds — or None for no bound.

    #2119 needed a way to tell "a sidecar is newer than its database" from "a sidecar
    is evidence somebody has it open *now*", and the job already writes the bound
    itself: `_write_report` lands one dated report per day, named
    `REPORT_PREFIX + "<YYYY-MM-DD>.json"`, whose `ran_at` is that run's own start —
    `run_started()` taken before it touched anything. So the question is answerable
    from artefacts this job produces, with no new state to keep in sync and no new
    clock to trust.

    None means *no bound*, and every road to it keeps the hold on purpose: no such
    directory, no earlier file, JSON that will not parse, a `ran_at` that is absent or
    will not parse, or a stamp that is not before now — a report from a clock that ran
    ahead is not an earlier run, and reading one would release every held file at
    once. This run's own report is never read either, because the plan is made before
    `_write_report`; a same-date report left by an earlier run that day *is* an earlier
    run and does bound the hold.

    A naive `ran_at` is read back in the current local zone, which is the zone it was
    written in; an offset-bearing one parses aware and converts exactly.
    """
    report_dir = REPORT_DIR if report_dir is None else report_dir
    now = time.time()
    best: float | None = None
    try:
        reports = list(report_dir.glob(REPORT_PREFIX + "*.json"))
    except OSError:
        return None
    for p in reports:
        try:
            stamp = datetime.fromisoformat(json.loads(p.read_text())["ran_at"])
        except (OSError, ValueError, TypeError, KeyError):
            continue
        started = stamp.timestamp()
        if started < now and (best is None or started > best):
            best = started
    return best


def keep_list_path(report_dir: Path | None = None) -> Path:
    """Where the human keep-list lives: beside this job's own dated reports (#2420)."""
    return (REPORT_DIR if report_dir is None else report_dir) / KEEP_LIST_NAME


def read_keep_list(path: Path | None = None) -> dict:
    """Read the human keep-list: the rulings no scanned file is allowed to carry.

    Shape, one entry per protected copy::

        {"entries": [{"name": "<a main file>", "reason": "...", "source": "#2420"},
                     {"glob": "<a fnmatch pattern>", "reason": "...", "source": "..."}]}

    `name` matches a `.bak*` main file exactly and `glob` matches it through `fnmatch`;
    `reason` and `source` are required on every entry, because the failure this file
    replaces was a protection nobody could point at. A hold that cites no item and no
    reason is the same unauditable state as the prose that got two 1 GB-plus copies
    deleted under it, so an entry missing either is refused as malformed rather than
    honoured without it.

    Absent, blank, `{}`, or `{"entries": []}` is *no rulings* and no error: the plan then
    comes out exactly as it did before this file existed (#2420 clause 3). Anything else
    that will not read as a list of rulings is a broken instruction, not an absent one,
    and the caller holds every candidate on the strength of `error` — a keep-list that
    failed open would delete the copy somebody was reaching for, which is the exact loss
    that cost the pre-wipe session corpus on 2026-10-07. `error` is a sentence for the
    report, never an exception: an unattended run has to still measure and write its
    artifact.
    """
    p = keep_list_path() if path is None else path
    out: dict = {"path": str(p), "entries": [], "error": None}

    def bad(why: str) -> dict:
        out["error"] = f"{p}: {why}"
        return out

    if not p.exists():
        return out
    try:
        raw = p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return bad(f"could not be read ({e!r})")
    if not raw.strip():
        return out
    try:
        doc = json.loads(raw)
    except ValueError as e:
        return bad(f"is not JSON ({e})")
    if not isinstance(doc, dict):
        return bad(f"top level is a {type(doc).__name__}, not an object with 'entries'")
    if set(doc) - {"entries"}:
        return bad(f"unrecognised top-level key(s) {sorted(set(doc) - {'entries'})}; "
                   "the only key this file reads is 'entries'")
    entries = doc.get("entries")
    if entries is None:
        return out                       # `{}` or `"entries": null`: nothing asked for
    if not isinstance(entries, list):
        return bad(f"'entries' is a {type(entries).__name__}, not a list")
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            return bad(f"entry {i} is a {type(e).__name__}, not an object")
        name, glob = e.get("name"), e.get("glob")
        if not isinstance(name, str) or not name.strip():
            if not isinstance(glob, str) or not glob.strip():
                return bad(f"entry {i} carries neither a non-empty 'name' nor a 'glob'")
        for field in ("reason", "source"):
            if not isinstance(e.get(field), str) or not e[field].strip():
                return bad(f"entry {i} has no non-empty '{field}': a hold has to say "
                           "why it exists and who asked for it")
        out["entries"].append({
            "name": name.strip() if isinstance(name, str) else None,
            "glob": glob.strip() if isinstance(glob, str) else None,
            "reason": e["reason"].strip(), "source": e["source"].strip()})
    return out


def keep_list_hold(name: str, entries: list[dict]) -> dict | None:
    """The keep-list entry that protects `name`, or None. An exact name beats a glob.

    Matching is against a main file's name only: a sidecar is held because the database
    it belongs to is held, never because a pattern happened to reach it.
    """
    for e in entries:
        if e["name"] == name:
            return e
    for e in entries:
        if e["glob"] and fnmatch.fnmatchcase(name, e["glob"]):
            return e
    return None


def sidecar_open_reasons(main: Path, prev_run: float | None) -> list[str]:
    """Why sqlite's own sidecars beside `main` say a reader is in there NOW (#2119).

    Two bounds, both already the candidate rule's and unchanged here: a sidecar stamped
    within `SIDECAR_COPY_TOLERANCE_S` of its main file was stamped by the copy, and one
    last touched at or before the previous run's start stopped reading as a current open
    before this job last looked. Extracted from the candidate loop so the release check
    (#2723 clause 4) asks the same question of the same files with the same numbers
    instead of writing a second answer to it — and a second answer is what drifts.

    A missing `main` has no sidecars to read: `rebuild-20261005` is exactly that case, a
    name whose database was renamed to `index.sqlite` by the swap, leaving its config
    behind. Without the guard the stat below would raise on a ruling about a file that is
    already gone, and an unattended run does not get to raise over a measurement.
    """
    if not main.is_file():
        return []
    reasons = []
    for sfx in LIVE_SIDECARS:
        side = main.with_name(main.name + sfx)
        if not side.is_file():
            continue
        touched = side.stat().st_mtime
        if touched - main.stat().st_mtime <= SIDECAR_COPY_TOLERANCE_S:
            continue          # stamped by the copy, not by a reader (#2119)
        if prev_run is not None and touched <= prev_run:
            continue     # stale before the last run even looked (#2119)
        reasons.append(f"its {sfx} sidecar is newer than the database itself, "
                       f"so something has opened it read-write since")
    return reasons


def release_list_path(report_dir: Path | None = None) -> Path:
    """Where a ruled release can be written: beside the keep-list and this job's reports."""
    return (REPORT_DIR if report_dir is None else report_dir) / RELEASE_LIST_NAME


def _release_entry_error(e, origin: str) -> str | None:
    """Why this release entry may not be honoured, or None. Both channels, one rule.

    `origin` is in the message because the two channels fail differently for a reader: a
    bad entry in `RELEASED_STRAYS` is a bug in a file a review just read, while a bad
    entry in the hand list is somebody's ruling they will have to rewrite.
    """
    if not isinstance(e, dict):
        return f"({origin}) is a {type(e).__name__}, not an object"
    name = e.get("name")
    if not isinstance(name, str) or not name.strip():
        return (f"({origin}) has no non-empty 'name': a release names one side copy, by "
                "its stem")
    try:
        _check_side_name(name.strip())
    except SideCopyRefused as exc:
        return (f"({origin}) names {name!r}, which the side-copy route itself would "
                f"refuse: {exc}")
    for field in ("reason", "source"):
        if not isinstance(e.get(field), str) or not e[field].strip():
            return (f"({origin}) names {name!r} with no non-empty '{field}': a delete has "
                    "to say why it is a delete and which ruling made it one")
    return None


def read_release_list(path: Path | None = None) -> dict:
    """Read the optional release-list: the ruled deletes written after this file was.

    Shape, one entry per released side copy::

        {"entries": [{"name": "<a side-copy stem>", "reason": "...", "source": "#2680"}]}

    `name` is the STEM the rebuild route would have used (`_check_side_name`'s rule), not
    a file name: the paths it owns are derived by `release_paths_for`, so a hand-written
    list cannot name the live index, a `models/` directory, or a path at all. There is no
    `glob` key here, unlike the keep-list — a wildcard is not a ruling about one copy some
    one named, and on this side of the mirror a wildcard is a request to delete whatever
    happens to match next. `reason` and `source` are required for the reason the keep-list
    requires them: the loss this replaces was a delete nobody could point a decision at.

    Absent, blank, `{}` or `{"entries": []}` is *no rulings* and no error. Anything else
    that will not read as a list of rulings sets `error` and returns no entries, so the
    caller releases NOTHING: fail closed, because the failure this channel can cause is
    unlinking a database some process is reading.
    """
    p = release_list_path() if path is None else path
    out: dict = {"path": str(p), "entries": [], "error": None}

    def bad(why: str) -> dict:
        out["error"] = f"{p}: {why}"
        return out

    if not p.exists():
        return out
    try:
        raw = p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return bad(f"could not be read ({e!r})")
    if not raw.strip():
        return out
    try:
        doc = json.loads(raw)
    except ValueError as e:
        return bad(f"is not JSON ({e})")
    if not isinstance(doc, dict):
        return bad(f"top level is a {type(doc).__name__}, not an object with 'entries'")
    if set(doc) - {"entries"}:
        return bad(f"unrecognised top-level key(s) {sorted(set(doc) - {'entries'})}; the "
                   "only key this file reads is 'entries' (a side copy is named, never "
                   "matched by pattern)")
    entries = doc.get("entries")
    if entries is None:
        return out                       # `{}` or `"entries": null`: nothing asked for
    if not isinstance(entries, list):
        return bad(f"'entries' is a {type(entries).__name__}, not a list")
    for i, e in enumerate(entries):
        why = _release_entry_error(e, "release-list")
        if why is not None:
            return bad(f"entry {i} {why}")
        out["entries"].append({"name": e["name"].strip(), "reason": e["reason"].strip(),
                               "source": e["source"].strip(), "origin": "release-list"})
    return out


def release_rulings(path: Path | None = None) -> dict:
    """Every release ruling in force: `RELEASED_STRAYS` plus the optional hand list.

    The constant is the seed a review can read and a gate can run — `release_list_path`
    resolves into the reports directory, which is outside the repo and the vault, so an
    unattended change may not create the file there and the constant is the only ruling
    route this loop can itself fill (#2723). The file is for a ruling made afterwards; it
    is optional, and its absence is not an error.

    A file entry naming a stem the constant already carries REPLACES it — the fresher
    ruling is the one that was written later — and the fact is reported in `shadowed`, so
    a later reader can see the constant was overridden rather than obeyed. Both channels
    are validated by the same `_release_entry_error`, because a constant is code and code
    rots: an entry that lost its `reason` in a rebase fails the whole release, exactly as
    a malformed file does. One bad ruling releases NOTHING, in either direction.
    """
    j = read_release_list(path)
    out: dict = {"path": j["path"], "entries": [], "error": j["error"], "shadowed": []}
    rows = [(e.get("name"), e.get("reason"), e.get("source"), "RELEASED_STRAYS")
            for e in RELEASED_STRAYS] + \
           [(e["name"], e["reason"], e["source"], "release-list") for e in j["entries"]]
    by_name: dict[str, dict] = {}
    for name, reason, source, origin in rows:
        why = _release_entry_error({"name": name, "reason": reason, "source": source},
                                   origin)
        if why is not None:
            out["error"] = out["error"] or f"entry {why}"
            continue
        if name in by_name and origin == "release-list":
            out["shadowed"].append(name)
        by_name[name] = {"name": name, "reason": reason, "source": source,
                         "origin": origin}
    if out["error"]:
        return out                       # entries stays []: nothing is released
    out["entries"] = list(by_name.values())
    return out


def release_paths_for(stem: str) -> dict[str, list[Path]]:
    """Every path a released side-copy stem owns, split by the directory it lives in.

    Returns `{"index_dir": [...], "config": [...]}`. The index-directory half is exactly
    `side_index_path(stem)` with its two sqlite sidecars and this route's own marker
    (`side_marker_path`) — the marker travels with the database because a leftover marker
    is what lets `find_side_copies` offer a name whose database something else made. The
    config half is `side_config_path(stem)`, in `~/.config/qmd`, and it travels separately
    for a reason: `stray_files` never scans that directory, so a config can never appear
    in `planned` and its bytes are never in `stray_bytes` — which is why releasing
    `rebuild-20261005` moves no byte of that figure at all.
    """
    main = side_index_path(stem)
    return {"index_dir": [main,
                          *(main.with_name(main.name + s) for s in LIVE_SIDECARS),
                          side_marker_path(stem)],
            "config": [side_config_path(stem)]}


def release_is_blocked(stem: str, live_dbs: set[str], prev_run: float | None) -> list[str]:
    """Why a released stem may NOT be unlinked this run; `[]` when it may (#2723 clause 4).

    #2481 outranks any ruling, because the ruling is a sentence written earlier and these
    two are measurements taken now: `open_handle_holders` finding a descriptor on the
    database (which is how a name enters `live_dbs`), or a sqlite sidecar still reading as
    a current open under #2119's two bounds. The case is not hypothetical for the seeded
    entry: `rebuild-20261004.sqlite-shm` moved from 2026-10-07T05:06:45 to 2026-10-13
    05:34:13, so whatever fooled #2481 into filing it as an abandoned backup is still
    touching it.

    Asked once per STEM, and the answer covers the marker and the config too: holding
    three of a name's four paths and deleting the fourth would leave a marker pointing at
    a database that is gone, which is worse for the next reader than either state.
    """
    main = side_index_path(stem)
    reasons = []
    if main.name in live_dbs:
        reasons.append(f"a process of this user has {main.name} open right now")
    reasons += sidecar_open_reasons(main, prev_run)
    return reasons


def main_database_of(name: str) -> str:
    """The database a file belongs to: `<db>-wal` and `<db>-shm` map to `<db>`.

    A sqlite sidecar is not a copy of anything and is never opened on its own: whatever
    has the `-wal` open has the database beside it open too, and whatever has the
    database open owns both. So "is this file in use?" is a question with one answer per
    database, and asking it per-file is exactly what filed a live server's `-shm` as
    somebody's abandoned backup (#2481): the 2026-10-09 report's
    `rebuild-20261004.sqlite-shm` carries the mtime signature of a reader, and the file
    beside it does not, because they are one database.
    """
    for sfx in LIVE_SIDECARS:
        if name.endswith(sfx):
            return name[:-len(sfx)]
    return name


def open_handle_holders(paths) -> dict[str, list[int]]:
    """Which of `paths` some process of this user holds open right now, keyed by name.

    One pass over `/proc/<pid>/fd`, reading each descriptor's symlink and comparing it to
    the wanted files by `(st_dev, st_ino)` — by inode rather than by path because
    `~/.cache` can be reached by more than one spelling and an inode cannot be two files.
    A process whose `/proc/<pid>` is owned by somebody else is skipped rather than
    opened: another user's descriptor table is not readable by us, so it is absence of
    evidence and not evidence of absence, and the classification this feeds is
    conservative without it (a file nobody is measured holding stays where it was).

    Nothing here consults a name. The liveness of a database is a fact about a file
    descriptor, and the two candidates this was written for disagree on name alone:
    `evalpin.sqlite` is an eval pin's database at 05:01 and gone by 05:16, while
    `perfbench.sqlite` has had no reader for months and is still a person's call to
    delete. Keying the split on either name, or on "a name some eval script mentions",
    would move all of them (#2481). The same holds for a database nobody in this tree
    refers to at all: what decides its bucket is the handle, so a test can open one in
    its own process and be seen, which is also the only way to exercise this function
    without waiting for a real daemon to be alive at 05:00.

    Returns `{name: [pids]}` for the measured ones only; a file with no reader is simply
    absent, and an unreadable `/proc` is an empty answer, never an exception.
    """
    wanted: dict[tuple[int, int], str] = {}
    for p in paths:
        try:
            st = p.stat()
        except OSError:
            continue
        wanted[(st.st_dev, st.st_ino)] = p.name
    if not wanted:
        return {}
    holders: dict[str, set[int]] = {}
    me = os.getuid()
    try:
        pids = sorted(int(e.name) for e in os.scandir(PROC_ROOT) if e.name.isdigit())
    except OSError:
        return {}
    for pid in pids:
        try:
            if (PROC_ROOT / str(pid)).stat().st_uid != me:
                continue          # not ours to read, and not "this user's" either
            fds = os.scandir(PROC_ROOT / str(pid) / "fd")
        except OSError:
            continue              # exited between the listing and the read
        with fds:
            for fd in fds:
                try:
                    link = os.readlink(fd.path)
                    if link.endswith(" (deleted)"):
                        continue  # unlinked already: nobody could delete it again
                    st = os.stat(link)
                except OSError:
                    continue      # a socket, a pipe, an anon_inode: not a file
                name = wanted.get((st.st_dev, st.st_ino))
                if name:
                    holders.setdefault(name, set()).add(pid)
    return {n: sorted(v) for n, v in sorted(holders.items())}


def plan_stray_retention(index: Path | None = None,
                         repo_root: Path | None = None,
                         report_dir: Path | None = None,
                         keep_list: Path | None = None,
                         release_list: Path | None = None) -> dict:
    """Decide what the retention rule would do to the index directory. Touches nothing.

    Before any of the rules below, every candidate is asked of the human keep-list
    (`read_keep_list`, #2420): an entry naming it — exactly or by glob — keeps that main
    file and its `-wal`/`-shm` out of `planned` and reports each of them in the
    `held_for_person` shape carrying that entry's `reason` and `source`. That channel
    exists because #2323 left no other one: naming a candidate in a `*.py`/`*.ts`/`*.sh`
    or `*.yml` is banned and prose was never in the scan, so between that ban and this
    file a "keep this copy" ruling had no machine-readable home, and the 2026-10-07
    acting run deleted two copies that two files' prose had said to keep. An absent or
    blank keep-list changes every figure below exactly as it stands; one that will not
    parse holds every candidate rather than deleting against an instruction it could not
    read.

    Then the mirror, asked of the non-series files (#2723). `release_rulings` merges
    `RELEASED_STRAYS` with the optional `release_list`, and a stem it releases has its
    `side_index_path`, that database's `-wal`/`-shm`, and its `side_marker_path` moved out
    of `held_for_person` and into `planned`, each reported in `release.released` carrying
    that entry's own `reason` and `source`; `apply_stray_retention` is what unlinks them,
    and `side_config_path` only after the database is gone. Ruling #2481 still outranks a
    ruling from a list: a descriptor `open_handle_holders` measures on the database, or a
    sidecar still reading as a current open under #2119, holds every path of that stem and
    puts the reason in `release.blocked` instead. A release is not gated on
    `code_reference_hits` — see `RELEASED_STRAYS` for why that gate could never pass — and
    it fails closed: an entry with no `reason` or no `source`, from either channel, or a
    list that will not parse, releases NOTHING and reports the error.

    Three rules, in the order the safety of each matters:

    1. The newest `.bak*` main file is kept, always. "Keep one copy" with only one
       copy present means keep it — the rule is a series rule, not "free everything
       that is not the live index".
    2. An older one is a delete candidate, together with its own `-wal`/`-shm`, and
       is *held* instead if a code reference still names it or if either sidecar is
       mtime evidence of a read-write open that is still current. "Newer than its main
       file" alone is not that evidence — it is a comparison with no tolerance and no
       upper bound, so a sidecar stamped by the copy itself holds a file forever, and
       a sidecar last touched before the last nightly run looked at it protects
       nothing that run did not already know. Both legs are measured against
       `SIDECAR_COPY_TOLERANCE_S` and `previous_run_started()` (#2119); with no
       readable earlier report the tolerance is the only bound that applies, which is
       the state the 2026-09-28 to 2026-10-03 reports were written in — except that
       they had no tolerance either, and that is why a sidecar 2 ms newer than its own
       main file held 1.19 GB for six runs.
       The touches that do read as a current open are days wide — on the 2026-09-27
       pile the newest copy's `-wal` was 09-24 13:36 and both `-shm` files 09-24 14:07
       against main files from 09-19 and 09-21, three days after each of them stopped
       being the newest thing in the directory, and both `-shm` files were stamped
       again 2026-10-02 19:11:48 and 19:12:39 — and a filename grep structurally cannot
       see whoever did it, because a grep cannot match a path assembled at runtime. So
       a sidecar that still reads as a current open is reported and held, not resolved;
       one that stopped reading as one is a delete candidate like any other.
    3. Anything outside the series is not this job's to delete on the strength of the
       series rule, but it is not all one thing either. The directory is shared write home
       for live eval side-indexes
       (`eval/contextual_titles.py:41,71` opens `sub06.sqlite`,
       `eval/embed_side_index.py:52` builds `subctx.sqlite`), and #844:141-142
       already ruled that deleting someone's backup database is not a code round's
       call. `perfbench.sqlite` is in that group too: deleting it retires #408's
       subject, which is a person's decision, not a clause. A candidate the keep-list
       holds is reported in this same `held_for_person` shape, because the reason it
       survives is a person's ruling rather than a reader this run can measure; the
       two kinds are told apart by that entry's `reason`/`source`, never by shape.

       Whether a non-series file is somebody's abandoned copy or somebody's running
       server is measured, never guessed from its name (#2481): a file whose database
       `open_handle_holders` finds a descriptor on goes to `live_side_indexes` with
       that database's `-wal`/`-shm` beside it, and everything else keeps its
       `held_for_person` entry with the same #844 reason. Before this, the bucket
       reading "awaiting a human delete decision" was fed by `evalpin.sqlite` for the
       minutes a paired A/B check was alive — 720,035,840 B appearing at 05:02 and
       gone by 05:16 — so its byte total tracked eval traffic, not neglect, and the
       first name on a list presented as abandoned backups was a database a running
       process owned at that instant. Moving buckets never made anything deletable: both
       are report-only, and `apply_stray_retention` still refuses a name that is neither a
       member of the backup series nor a path a release ruling owns (#2723) — which is the
       sense in which #2481 is still only a reporting fix, and the release ruling above is
       the separate thing that carries a delete.
    """
    index = INDEX if index is None else index
    repo_root = REPO_ROOT if repo_root is None else repo_root
    report_dir = REPORT_DIR if report_dir is None else report_dir
    keep_list = keep_list_path(report_dir) if keep_list is None else keep_list
    release_list = release_list_path(report_dir) if release_list is None else release_list
    out: dict = {"bak_series": [], "kept": [], "planned": [], "deleted": [],
                 "deleted_bytes": 0, "held": [], "held_for_person": [],
                 "live_side_indexes": [], "errors": []}
    if not index.exists():
        # No live index means a swap or a restore is in flight — the one moment
        # when freeing a backup is unambiguously the wrong thing to do. Measuring
        # stays safe, so `stray`/`stray_bytes` still say what is on disk.
        out["skipped"] = ("no live index.sqlite in the directory: a side-copy swap or "
                          "a restore is in progress, so nothing is deleted this run")
        return out
    mains = bak_series(index)
    out["bak_series"] = [p.name for p in mains]
    out["kept"] = [p.name for p in mains[:1]]
    candidates = mains[1:]
    kl = read_keep_list(keep_list)
    kl_held: list[str] = []          # the protected mains; `files` adds their sidecars
    kl_files: list[str] = []
    out["keep_list"] = {"path": kl["path"], "entries": len(kl["entries"]),
                        "held": kl_held, "files": kl_files, "error": kl["error"]}
    if kl["error"]:
        out["errors"].append(kl["error"])
    hits = code_reference_hits([p.name for p in candidates], repo_root)
    prev_run = previous_run_started(report_dir)
    for p in candidates:
        entry = None if kl["error"] else keep_list_hold(p.name, kl["entries"])
        if entry is not None or kl["error"]:
            # Somebody asked for this one, or asked for something this run could not
            # read: either way it stays, and the report says which. Held here rather
            # than in `held` because `held` means "a reader was measured" — this is a
            # ruling, and the two are never to be conflated by a later reader.
            out["keep_list"]["held"].append(p.name)
            for sfx in ("", *LIVE_SIDECARS):
                target = p.with_name(p.name + sfx)
                if not target.is_file():
                    continue
                if kl["error"]:
                    reason, source = kl["error"], "keep-list unreadable"
                    because = (f"the keep-list at {kl['path']} could not be read "
                               f"({kl['error']}), so nothing in the series is deleted "
                               "until a person can read it")
                else:
                    reason, source = entry["reason"], entry["source"]
                    because = (f"the keep-list at {kl['path']} names it: {reason} "
                               f"(source {source})")
                if sfx:
                    because += (f" — held with {p.name}, whose {sfx} sidecar never "
                                "goes without the database it belongs to")
                out["held_for_person"].append({"name": target.name,
                                               "bytes": target.stat().st_size,
                                               "because": because,
                                               "reason": reason, "source": source})
                kl_files.append(target.name)
            continue
        ref = hits.get(p.name, [])
        reasons = []
        if ref:
            reasons.append("a code reference in Lloyd's own tree names it: "
                           + ", ".join(ref[:3]))
        reasons += sidecar_open_reasons(p, prev_run)
        if reasons:
            out["held"].append({"name": p.name, "bytes": p.stat().st_size,
                                "code_references": ref, "because": reasons})
        else:
            out["planned"].append(p.name)
    in_series = {p.name for p in mains} | {p.name + s for p in mains
                                          for s in LIVE_SIDECARS}
    # `+=`, not `=`: the keep-list holds above are in this list too, and replacing it here
    # is what made a protected copy vanish from the one artifact that records why it
    # survived — the 2026-10-07 report's `held: []` with 2.58 GB gone.
    outside = [f for f in stray_files(index)["files"] if f["name"] not in in_series]
    # One measurement, asked of the kernel rather than of a name list: which of these a
    # process of this user has open right now. Grouped by database, because a `-wal` is
    # in use exactly when the database beside it is and never otherwise — deciding it
    # per-file is what let `rebuild-20261004.sqlite-shm`, stamped 2.7 days after its own
    # main file, be filed as an abandoned backup beside a main nobody had opened (#2481).
    readers = open_handle_holders([index.parent / f["name"] for f in outside])
    db_pids: dict[str, set[int]] = {}
    for name, pids in readers.items():
        db_pids.setdefault(main_database_of(name), set()).update(pids)
    live_dbs = set(db_pids)
    # The mirror of the keep-list (#2723): rulings that a delete was decided, read after
    # the measurements above so a ruling never outranks one. `owned` is per file — every
    # path of a released stem, derived rather than listed — and `blocked` is per stem, so
    # one open descriptor holds a name's database, sidecars, marker and config together.
    rl = release_rulings(release_list)
    out["release"] = {"path": rl["path"], "entries": len(rl["entries"]),
                      "released": [], "blocked": [], "configs": [],
                      "shadowed": rl["shadowed"], "error": rl["error"]}
    if rl["error"]:
        out["errors"].append(rl["error"])
    owned: dict[str, dict] = {}
    blocked: dict[str, list[str]] = {}
    for e in rl["entries"]:
        for p in release_paths_for(e["name"])["index_dir"]:
            owned[p.name] = e
        blocked[e["name"]] = release_is_blocked(e["name"], live_dbs, prev_run)
    for f in outside:
        db = main_database_of(f["name"])
        if db in live_dbs:
            holders = sorted(db_pids[db])
            entry = {"name": f["name"], "bytes": f["bytes"], "database": db,
                     "pids": holders,
                     "because": (f"a process of this user has {db} open right now "
                                 f"(pid {', '.join(map(str, holders))}), so this is "
                                 "running infrastructure and "
                                 "not an abandoned copy: nothing here may be deleted "
                                 "while it is live, and its size belongs in no queue "
                                 "of backups awaiting a person")}
            if db != f["name"]:
                entry["because"] += (f" — listed with {db} because a sqlite sidecar "
                                     "goes wherever the database it belongs to goes")
            out["live_side_indexes"].append(entry)
            continue
        e = owned.get(f["name"])
        if e is not None:
            if blocked[e["name"]]:
                # Ruled a delete, and #2481 still says something is in there. Held, with
                # the block recorded beside the ruling rather than in its place: a later
                # reader has to see both that the delete was decided and that this run
                # could not carry it out, or the file looks forgotten instead of blocked.
                out["release"]["blocked"].append(
                    {"name": f["name"], "bytes": f["bytes"], "stem": e["name"],
                     "reason": e["reason"], "source": e["source"],
                     "because": blocked[e["name"]]})
                out["held_for_person"].append(
                    {"name": f["name"], "bytes": f["bytes"],
                     "because": (f"released for deletion by {e['source']} "
                                 f"({e['reason']}) but held this run: "
                                 + "; ".join(blocked[e["name"]]))})
                continue
            out["planned"].append(f["name"])
            out["release"]["released"].append(
                {"name": f["name"], "bytes": f["bytes"], "stem": e["name"],
                 "reason": e["reason"], "source": e["source"]})
            continue
        out["held_for_person"].append(
            {"name": f["name"], "bytes": f["bytes"],
             "because": ("outside the index.sqlite.bak* series, so not this job's to "
                         "delete: this directory is shared with live eval side-indexes, "
                         "and #844:141-142 ruled that deleting someone's backup "
                         "database is not a code round's call")})
    # The config half of a released stem never reaches the loop above: it lives in
    # `~/.config/qmd`, which `stray_files` does not scan, so it is offered here, reported
    # apart, and unlinked by `apply_stray_retention` only once its database is gone.
    for e in rl["entries"]:
        cfg = side_config_path(e["name"])
        if not cfg.is_file() or cfg.is_symlink():
            continue
        if blocked[e["name"]]:
            out["release"]["blocked"].append(
                {"name": cfg.name, "bytes": cfg.stat().st_size, "stem": e["name"],
                 "reason": e["reason"], "source": e["source"],
                 "because": blocked[e["name"]]})
            continue
        out["release"]["configs"].append(
            {"name": cfg.name, "path": str(cfg), "stem": e["name"],
             "bytes": cfg.stat().st_size, "reason": e["reason"], "source": e["source"]})
    return out


def apply_stray_retention(plan: dict, index: Path | None = None) -> dict:
    """Delete the planned backups, the released side copies, and record what went.

    Two classes of name are deletable, and each is re-derived here rather than trusted
    from the plan, because the plan is a report that a caller could have edited:

    * A member of the backup series: the name carries the backup prefix, and its
      `-wal`/`-shm` go with it. Anything else in the series shape is refused as "not a
      deletable member of the series" — the rail that held for every one of the
      2026-10-04 strays before #2723, and the reason clause 4 of that item is
      load-bearing rather than optional: a released name pushed into `planned` without
      this half of the change would be errored, not deleted.
    * A path a release ruling owns (#2723): the stem must survive `_check_side_name`,
      which is the same refusal the rebuild route takes and structurally excludes the
      live index's own name and any path separator, and the name must be one of the
      paths `release_paths_for` derives for that stem — the database, its sqlite
      sidecars, its marker. `models/`, `dist.prev-*/`, the live triple and every
      unreleased stray are not derivable from a stem, so no release can reach them, and
      a stray name that merely resembles a released file is refused:
      "not a path the released side copy ... owns".

    The released stem's config in `~/.config/qmd` is the one path outside the index
    directory this function touches, and only once that stem's database is gone: a
    config beside a live database is how `--index <name>` finds a working side copy, so
    deleting it first would leave a reachable database with no recorded config. Its
    bytes are reported in `release.configs_deleted` and kept out of `deleted_bytes`,
    which counts index-directory files because `stray_bytes` does.

    Every path is checked as a regular non-symlink file, and a failed unlink is recorded
    in `errors` and never raised — an unattended run has to still measure, probe retrieval
    and write its report, and losing the artifact is worse than leaving one 1.25 GB file
    for the next night. Nothing here reaches outside the index directory and that one
    config file.
    """
    index = INDEX if index is None else index
    d = index.parent
    rel = plan.get("release") or {}
    released = {r["name"]: r for r in rel.get("released", [])}
    deleted, freed = [], 0
    rel_deleted, rel_freed = [], 0
    for name in list(plan.get("planned", [])):
        p = d / name
        r = released.get(name)
        if r is not None:
            stem = r["stem"]
            try:
                _check_side_name(stem)
                owned = {q.name for q in release_paths_for(stem)["index_dir"]}
            except SideCopyRefused as exc:
                plan["errors"].append(f"{name}: released but refused: {exc}")
                continue
            if "/" in name or name not in owned or not p.is_file() or p.is_symlink():
                plan["errors"].append(f"{name}: not a path the released side copy "
                                      f"{stem} owns")
                continue
            try:
                size = p.stat().st_size
                p.unlink()
            except OSError as e:
                # A failed unlink stays out of every headline number. The byte figure
                # this run reports is the one the NEXT sweep is measured against
                # (#2723's own post-condition: 1,496,985,698 B down to 990,203,904 B),
                # so a name still on disk may not be counted as bytes that left it —
                # the error line is the honest record of a failed delete.
                plan["errors"].append(f"{name}: {e!r}")
                continue
            deleted.append(name)
            rel_deleted.append(name)
            freed += size
            rel_freed += size
            continue
        if "/" in name or not name.startswith(index.name + BACKUP_INFIX) \
                or not p.is_file() or p.is_symlink():
            plan["errors"].append(f"{name}: not a deletable member of the series")
            continue
        for target in (p, *(p.with_name(name + s) for s in LIVE_SIDECARS)):
            try:
                size = target.stat().st_size if target.is_file() else 0
                target.unlink(missing_ok=True)
                freed += size
            except OSError as e:
                plan["errors"].append(f"{target.name}: {e!r}")
        deleted.append(name)
    configs_deleted = []
    for c in rel.get("configs", []):
        stem, want = c.get("stem"), c.get("name")
        try:
            _check_side_name(stem)
        except SideCopyRefused as exc:
            plan["errors"].append(f"{want}: released config refused: {exc}")
            continue
        cfg = side_config_path(stem)
        if cfg.name != want or cfg.parent != LIVE_CONFIG.parent:
            plan["errors"].append(f"{want}: not the config of side copy {stem}")
            continue
        if side_index_path(stem).exists():
            plan["errors"].append(
                f"{cfg.name}: {side_index_path(stem).name} is still present, so its "
                "config stays beside it — a side copy reachable by name has to keep its "
                "config")
            continue
        if not cfg.is_file() or cfg.is_symlink():
            continue
        try:
            cfg.unlink()
            configs_deleted.append(cfg.name)
        except OSError as e:
            plan["errors"].append(f"{cfg.name}: {e!r}")
    plan["deleted"] = deleted
    plan["deleted_bytes"] = freed
    if rel:
        rel["deleted"] = rel_deleted
        rel["deleted_bytes"] = rel_freed
        rel["configs_deleted"] = configs_deleted
    return plan


def vec0_capacity(con: sqlite3.Connection, table: str = "vectors_vec") -> dict:
    """Allocated slots, live rows, occupancy and dead MiB of a vec0 table.

    Read from sqlite-vec's plain shadow tables, so it needs no extension:
    `<t>_chunks.size` is each chunk's slot count, `<t>_rowids` holds one row per
    live vector, and `<t>_vector_chunks00.vectors` is the chunk storage itself.
    Dead bytes are the allocated bytes times the dead share of slots -- every
    chunk blob is sized for its full slot count whether or not a slot is live.
    An index without the shadow tables reports an error here, never raises.
    """
    try:
        slots = con.execute(f"select coalesce(sum(size), 0) from {table}_chunks").fetchone()[0]
        chunks = con.execute(f"select count(*) from {table}_chunks").fetchone()[0]
        live = con.execute(f"select count(*) from {table}_rowids").fetchone()[0]
        alloc = con.execute(
            f"select coalesce(sum(length(vectors)), 0) from {table}_vector_chunks00"
        ).fetchone()[0]
    except sqlite3.Error as e:
        return {"error": repr(e)}
    occupancy = live / slots if slots else None
    dead_bytes = alloc * (1 - occupancy) if occupancy is not None else 0
    return {
        "chunks": chunks,
        "allocated_slots": slots,
        "live_rows": live,
        "occupancy": round(occupancy, 4) if occupancy is not None else None,
        "allocated_mib": round(alloc / 2**20, 1),
        "dead_mib": round(dead_bytes / 2**20, 1),
    }


def capacity_verdict(vec0: dict | None) -> bool:
    """True when vec0 is mostly dead slots, whatever the orphan ratio says."""
    if not vec0 or vec0.get("occupancy") is None:
        return False
    return (vec0["occupancy"] < CAPACITY_OCCUPANCY_TRIGGER
            and vec0.get("dead_mib", 0) >= CAPACITY_DEAD_MIB_FLOOR)


def capacity_approaching(vec0: dict | None) -> bool:
    """True in the lead-time band in front of the red trigger, False everywhere else.

    Exactly `CAPACITY_OCCUPANCY_TRIGGER <= occupancy < CAPACITY_APPROACHING_OCCUPANCY`
    with `CAPACITY_DEAD_MIB_FLOOR` cleared — the same three constants `capacity_verdict`
    reads, no new number invented here. The two are disjoint by construction: the red
    verdict owns every reading below the trigger, this owns the run-up to it, so a
    fired night never also prints the approaching line.

    It exists because #1897's verdict is a tripwire and a tripwire cannot give notice:
    on the measured 2026-10 series it stayed False for fifteen nightly runs while
    occupancy decayed 0.822 → 0.3285, and the run that fired was the run that first
    said anything at all. An UNMEASURED vec0 (no tables, a query that raised, an empty
    index) is not a low-occupancy vec0, so the guard is the same one above.
    """
    if not vec0 or vec0.get("occupancy") is None:
        return False
    occ = vec0["occupancy"]
    return (CAPACITY_OCCUPANCY_TRIGGER <= occ < CAPACITY_APPROACHING_OCCUPANCY
            and vec0.get("dead_mib", 0) >= CAPACITY_DEAD_MIB_FLOOR)


#: What the person owes, in their own words: what to build, and the one thing that
#: must not happen. Kept out of VEC0_REBUILD_RULED_OUT because that string is the
#: *ruling*, printed on every run fired or not, and this is the *instruction* that
#: only exists once the trigger has fired.
CAPACITY_WHAT_TO_DO = (
    "rebuild a side copy re-embedded in full and swap it in while the daemon "
    "serves the old one, BY HAND (the 2026-09-21 procedure: 1.25 GB -> 481 MB at "
    "56% occupancy). Never in place: an in-place vec0 drop leaves the serving "
    "daemon with no vector leg for the whole re-embed. Two steps: BUILD with this "
    "script's `--rebuild-side-copy <name>` — a full "
    "re-embed of about 36 minutes that stops no service and moves no exit code, so it "
    "may run unattended — then SWAP from a terminal with the same command plus "
    "`--swap`, which on a copy that build left behind re-verifies it and moves it in in "
    "seconds. Ask for `--swap` with no copy present and it builds first, paying the 36 "
    "minutes again. Since #2458 the script refuses a command-line `--swap` outright "
    "unless stdin is an "
    "interactive terminal, and no flag, environment variable or marker file lifts it. The "
    "SWAP has one unattended caller, and it is not a command line: since #3978 the nightly "
    "run takes the swap in-process for the copy IT built or topped up minutes earlier, but "
    "only while its measured occupancy is in the band below 0.35 and at or above the 0.25 "
    "red trigger. A fired verdict like this one sits UNDER that trigger rather than inside "
    "the band, so the nightly tries neither half on a night like this one: it starts no "
    "build, attempts no swap and records no `side_copy_swap` block at all. On the night the "
    "index is actually out of room the whole route is this terminal's job. Read the run's "
    "`side_copy_swap` block before concluding anything is owed to you: a nightly that took "
    "it says `swapped: true` there, and only a `skipped` or a `failed` line leaves the "
    "terminal route below. The BUILD is scheduled as of "
    "#3460: the nightly run that reports `capacity_approaching` and finds no copy of this "
    "route's on disk launches its own `--rebuild-side-copy rebuild-YYYYMMDD`, refuses to "
    "start one whose projected end (priced with that night's own live-vector count since "
    "#4654, not the 2400-second budget) would land inside the 22:00-04:00 nightly hours, "
    "starts that build in its own session in the background rather than handing it to a "
    "terminal whenever the projection is over the 2400-second budget the job must finish "
    "inside (#4654), and when a copy of this route's is already waiting prints the `--swap` command for a "
    "terminal instead of running it. Since #3978 the seconds-scale swap is scheduled too, so "
    "what is owed a person on a fired night is only what that run could not do, and since #3954 one full rebuild per capacity cycle rather than "
    "per in-band night: a later in-band night that finds an earlier night's copy on disk "
    "tops that copy up under its own name in seconds instead of minting a new dated one.")


def capacity_owed(vec0: dict | None, footprint: dict | None) -> dict:
    """The owed-to-a-person entry a fired capacity verdict leaves behind (#1897).

    Built from the same measured numbers the verdict fired on, so the report says
    what is owed in the units a person can act on instead of a bare boolean:
    occupancy, dead MiB and the footprint a rebuild would reclaim, beside the
    ruling that forbids this job from doing it.

    The entry exists because a verdict nobody can service has to reach a surface a
    person reads. Until #1897 the fired case was one JSON field and the summary's
    `capacity verdict True` suffix, on a run that still exited 0 — both exit lines
    read only `daemon_healthy`. That is the same defect #958 fixed for a dead
    daemon in this file: the condition an unattended run cannot service must move
    the exit code, which is how the fleet health tool sees it at all.
    """
    return {
        "owed_to": "a person, by hand — this job will not do it",
        "because": VEC0_REBUILD_RULED_OUT,
        "what_to_do": CAPACITY_WHAT_TO_DO,
        "occupancy": (vec0 or {}).get("occupancy"),
        "dead_mib": (vec0 or {}).get("dead_mib"),
        "footprint_bytes": (footprint or {}).get("total"),
    }


def checkpoint_live_wal(index: Path | None = None) -> dict:
    """Reset the LIVE index's WAL in place, with the daemon up, and record the answer.

    #2709. The condition is eight-plus nights of `footprint.wal` at ~100 % of
    `footprint.main` - a 1.87 GB real footprint against a 0.93 GB main file - with every
    nightly run measuring it and none able to change it, and the three backlog items
    that owned it (#1126, #844, #1598) all reading `status: done`. This is the reset that
    the TTY-gated `--swap` route cannot provide, and it deliberately does not stop
    `agent-qmd-daemon` to get one: `swap_side_copy` is that program's only caller.

    The returned dict is the report's `wal_checkpoint` block and every field in it comes
    from a measurement taken here:

      `attempted`   False on every skip, so a run that did nothing says so instead of
                    leaving the reader to infer it from an unchanged footprint.
      `trigger`, `min_bytes`, `ratio`, `busy_timeout_s`
                    the two gate values, the ratio they were compared against, and the
                    lock-wait this run used.
      `busy`, `log`, `checkpointed`
                    SQLite's own `(busy, log, checkpointed)` triple, read from the
                    PRAGMA's result row. Nothing here re-derives them: the hand-rolled
                    WAL-header parse an earlier investigation attempted read the format
                    version out of the `nBackfill` slot and reported `nBackfill=3007000`,
                    which is the argument for asking SQLite rather than decoding it.
      `wal_before_bytes`, `wal_after_bytes`, `main_bytes`
                    `index_footprint` before and after, so the row is auditable after
                    the window closes.
      `holders`, `refusal`
                    on a busy, who `/proc/<pid>/fd` measured holding the trio at that
                    moment, or the string "no holder found" when the scan was empty -
                    which is what this box actually measured on 2026-10-14, so the
                    empty set has to be reportable rather than assumed away.
      `reason`      one sentence, for the morning read.

    Every failure mode - busy, an unreadable file, a non-database, an absent index -
    returns a dict with a `reason` and raises nothing. The caller must not be able to
    fail the job because a WAL could not be reset.
    """
    index = INDEX if index is None else Path(index)
    fp_before = index_footprint(index)
    out: dict = {
        "attempted": False,
        "trigger": WAL_TRUNCATE_TRIGGER,
        "min_bytes": WAL_TRUNCATE_MIN_BYTES,
        "busy_timeout_s": CHECKPOINT_BUSY_TIMEOUT_S,
        "ratio": None,
        "main_bytes": fp_before["main"],
        "wal_before_bytes": fp_before["wal"],
        "wal_after_bytes": None,
        "busy": None, "log": None, "checkpointed": None,
        "holders": None,
    }
    if not index.exists():
        out["reason"] = f"no live index at {index}; nothing to checkpoint"
        return out
    if fp_before["main"] <= 0:
        out["reason"] = (f"main file is {fp_before['main']} B, so a WAL/main ratio is "
                         "undefined; not checkpointing")
        return out
    ratio = fp_before["wal"] / fp_before["main"]
    out["ratio"] = round(ratio, 4)
    # Read the header BEFORE opening anything, and do not replace this with a
    # try/except around the connect. Against a main file SQLite cannot parse, the PRAGMA
    # raises `DatabaseError: file is not a database` - and by the time that exception
    # surfaces SQLite has already UNLINKED the `-wal`, so every frame in it is gone with
    # nothing checkpointed. This round's own fixtures found that by removing an 882 MB
    # WAL, which is the exact opposite of the thing this function is for. Not
    # hypothetical either: the GPU fall-off-the-bus defect (Xid 79, see
    # `agent-services/bin/set-gpu-power-limit.sh`) is this box's known way of producing a
    # main file caught mid-write. A 16-byte read is the cheap side of that trade.
    try:
        with open(index, "rb") as fh:
            head = fh.read(len(SQLITE_HEADER))
    except OSError as e:
        out["reason"] = f"skipped - the main file could not be read: {e}"
        return out
    if head != SQLITE_HEADER:
        out["reason"] = (f"skipped - main file header is {head!r}, not "
                         f"{SQLITE_HEADER!r}: not a SQLite database, and opening a "
                         "connection to one deletes its WAL without checkpointing it")
        return out
    if fp_before["wal"] < WAL_TRUNCATE_MIN_BYTES:
        # The #1598 side of the gate, and it runs before the ratio so a reader can tell
        # "nothing worth reclaiming" apart from "proportionally normal".
        out["reason"] = (f"WAL is {fp_before['wal']} B, under the "
                         f"{WAL_TRUNCATE_MIN_BYTES} B reclaim floor - the write lock on "
                         "a serving daemon is not worth that")
        return out
    if ratio < WAL_TRUNCATE_TRIGGER:
        out["reason"] = (f"WAL is {ratio:.1%} of main, under the "
                         f"{WAL_TRUNCATE_TRIGGER:.0%} trigger - not checkpointed")
        return out

    out["attempted"] = True
    try:
        con = sqlite3.connect(index, timeout=CHECKPOINT_BUSY_TIMEOUT_S)
        try:
            row = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            con.close()
    except sqlite3.Error as e:
        out["reason"] = f"checkpoint raised {type(e).__name__}: {e}"
        out["holders"] = open_handle_holders([index])
        return out
    if row is None:
        out["reason"] = "PRAGMA wal_checkpoint returned no row"
        return out
    busy, log, checkpointed = (int(v) if v is not None else None for v in row[:3])
    out.update({"busy": busy, "log": log, "checkpointed": checkpointed})
    fp_after = index_footprint(index)
    out["wal_after_bytes"] = fp_after["wal"]
    if busy:
        # The refusal is the deliverable here. The reader that holds the read mark is
        # named by inode from /proc, whatever that set turns out to be - including
        # empty, which is what this box measured on 2026-10-14 with the WAL pinned at
        # 100.5 %, so "no holder found" is a real answer and not a placeholder.
        holders = open_handle_holders([index, index.parent / (index.name + "-wal"),
                                       index.parent / (index.name + "-shm")])
        out["holders"] = holders
        named = ", ".join(f"{pid}" for pids in holders.values() for pid in pids)
        out["refusal"] = (
            f"busy after {CHECKPOINT_BUSY_TIMEOUT_S}s: log held {log} frames, "
            f"{checkpointed} checkpointed, WAL still {fp_after['wal']} B; holders: "
            + (named or "no holder found"))
        out["reason"] = out["refusal"]
    else:
        out["reason"] = (f"truncated: {checkpointed} of {log} frames checkpointed, WAL "
                         f"{fp_before['wal']} B -> {fp_after['wal']} B")
    return out


def _exit_code(report: dict) -> int:
    """The run's exit status: a dead daemon or a fired capacity verdict is red.

    The capacity half is #1897. A fired verdict means work is owed that this job is
    ruled out of doing, so a green run would be reporting a health it does not have
    — and the nightly run is then red every night until a person performs the
    rebuild, which is the mechanism and not a regression: the alternative is the
    2026-09-30 state, six nightly readings of a strictly decaying occupancy and no
    signal anywhere. A False verdict on a healthy daemon still exits 0.

    The third red is #3978's: a swap this run ATTEMPTED and its own post-check rejected.
    It is red even though the auto-restore put the old index back and the daemon answers
    again, because the run stopped the serving path for nothing, the capacity is still
    owed, and nobody was there to see it. A night that merely `skipped` — at or above the
    ceiling, nothing built, stdin a terminal, occupancy unmeasured — leaves the exit code
    exactly where it was: that night asked for nothing.
    """
    if report.get("need_capacity"):
        return 1
    if (report.get("side_copy_swap") or {}).get("failed"):
        return 1
    return 0 if report["daemon_healthy"] else 1


def inspect_index(index: Path | None = None) -> dict:
    """Read orphan counts straight from SQLite (read-only, daemon can be up).

    `index` defaults to the live `INDEX`; the side-copy route (#1992) passes its
    own database. Either way the open is `mode=ro`.
    """
    index = INDEX if index is None else index
    fp = index_footprint(index)
    out: dict = {"index_bytes": fp["total"], "footprint": fp}
    if not index.exists():
        out["error"] = "index missing"
        return out
    try:
        con = sqlite3.connect(f"file:{index}?mode=ro", uri=True, timeout=30)
        q = lambda s: con.execute(s).fetchone()[0]  # noqa: E731
        out["vectors_total"] = q("select count(*) from content_vectors")
        out["vectors_orphaned"] = q(
            "select count(*) from content_vectors v "
            "left join content c on v.hash = c.hash where c.hash is null"
        )
        out["documents"] = q("select count(*) from documents")
        out["vec0"] = vec0_capacity(con)
        con.close()
    except Exception as e:  # noqa: BLE001
        out["error"] = repr(e)
        return out
    tot = out.get("vectors_total") or 0
    out["vectors_live"] = tot - out.get("vectors_orphaned", 0)
    out["orphan_ratio"] = round(out["vectors_orphaned"] / tot, 4) if tot else 0.0
    return out


def pending_embeddings() -> int:
    """Docs indexed but not embedded, per `qmd status`. -1 if unreadable."""
    rc, out = _sh(["/usr/bin/node", str(QMD_CLI), "status"], 180, env=QMD_ENV)
    if rc != 0:
        return -1
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("Pending:"):
            digits = "".join(ch for ch in s if ch.isdigit())
            return int(digits) if digits else 0
    return 0


def configured_embed_model(path: Path = LIVE_CONFIG) -> str | None:
    """The embed model from the config's `models: embed`, or None if unreadable.

    Read from the file the daemon actually reads — `~/.config/qmd/index.yml`,
    which overrides `QMD_EMBED_MODEL` (src/llm.ts::resolveEmbedModel). This is
    the one line whose edit turns the whole index pending, so it is what a
    reader of the report needs; None is a legitimate answer and never a reason to
    skip the guard.
    """
    if not path.exists():
        return None
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except Exception:  # noqa: BLE001 — unreadable config is not this check's failure
        return None
    if not isinstance(data, dict):
        return None
    models = data.get("models")
    if not isinstance(models, dict):
        return None
    model = models.get("embed")
    return str(model) if model else None


def embed_backfill_guard(pend: int, documents: int | None,
                         configured_model: str | None) -> dict:
    """Decide whether `pend` is a backfill or a whole-index re-embed (#1367).

    The denominator is `documents` — the row count `inspect_index` already puts
    in the report — not the pending count itself, so the ratio stays auditable
    from the file alone. It is deliberately the *rows* figure and not the
    distinct-hash figure the pending number counts (16,127 rows over 10,798
    distinct hashes on the live index: many documents share one hash), which is
    why the denominator is named in the verdict rather than implied.

    An index of zero documents with something pending trips: with nothing to
    compare against there is no ratio, and the unattended path is the one that
    has to fail closed.
    """
    docs = documents or 0
    max_pending = int(EMBED_PENDING_MAX_RATIO * docs)
    return {
        "pending_embeddings": pend,
        "denominator": "documents (rows in the `documents` table, from inspect_index)",
        "denominator_value": docs,
        "ratio": round(pend / docs, 4) if docs else None,
        "threshold_fraction": EMBED_PENDING_MAX_RATIO,
        "max_pending": max_pending,
        "configured_embed_model": configured_model,
        "tripped": pend > max_pending,
    }


#: The daemon endpoint both health probes hit. It is a named constant because the
#: no-op path probes it too (#958), and the test that pins "the health line came
#: from a real probe" has to assert on the same string the probe sends.
DAEMON_PROBE_URL = "http://localhost:8181/mcp"

#: Tries the *no-op* path spends on that probe. The mutating path's default of 10
#: (with a 3 s sleep between tries) exists to wait out a restart it just performed;
#: a run that pruned and embedded nothing restarted nothing, so the ~30 s that
#: default can cost was pure waiting on a daemon that was already down. A few tries
#: still ride out a transient blip instead of turning a 3 s hiccup into a failed
#: nightly run.
NOOP_HEALTH_RETRIES = 3


def daemon_healthy(retries: int = 10) -> bool:
    """True once the daemon answers an HTTP request on its MCP endpoint.

    *Answers*, not "retrieval verified": curl exits 0 on any HTTP response, and the
    MCP endpoint replies 405 to a GET, so a listening-but-wedged daemon reads
    healthy here. Telling that apart needs a real query (`qmd vsearch`), which is a
    different change than the one that asked for this probe.
    """
    for _ in range(retries):
        rc, _ = _sh(["curl", "-s", "-m", "3", "-o", "/dev/null", DAEMON_PROBE_URL], 10)
        if rc == 0:
            return True
        time.sleep(3)
    return False


def _qmd_collections(
    path: Path,
) -> tuple[dict[str, dict] | None, str | None, list[str]]:
    """Read a qmd config's `collections:` block.

    Returns `(collections, note, malformed)`. `collections` is None when there is
    nothing to compare — the file is absent, or it could not be parsed — with the
    reason in `note`; a dict (possibly empty) when it read. An absent file and an
    empty collections block are different answers, so they do not come back the
    same. `malformed` names the collections whose body is not a mapping: they are
    carried with no path, so the caller has to say it skipped them rather than
    let two of them read as an agreement.
    """
    if not path.exists():
        return None, f"no qmd config at {path}", []
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except Exception as e:  # noqa: BLE001 — a broken config is reported, never raised here
        return None, f"unparsable qmd config at {path}: {e!r}", []
    if not isinstance(data, dict):
        return None, f"qmd config at {path} is not a mapping", []
    colls = data.get("collections") or {}
    if not isinstance(colls, dict):
        return None, f"qmd config at {path} has no collections mapping", []
    # A collection whose body is not a mapping — `vault: qmd` where
    # `vault:\n    path: ...` belongs — is a shape this has to survive (found in
    # review, 2026-09-20): `dict(spec)` raises ValueError on a string, so one
    # mistyped line took the whole nightly job down. Keep the collection with no
    # known path and name it, rather than raising or quietly dropping it.
    out: dict[str, dict] = {}
    malformed: list[str] = []
    for name, spec in colls.items():
        if isinstance(spec, dict):
            out[name] = dict(spec)
        else:
            out[name] = {}
            malformed.append(str(name))
    return out, None, malformed


def _ignore_of(spec: dict) -> list[str] | None:
    """A collection's `ignore` as a comparison value: sorted unique entries, or None.

    Three shapes mean the same thing here — the key absent, `ignore:` with nothing
    under it, and `ignore: []` — so all three normalise to `None`, and a re-ordered
    or repeated list is agreement rather than drift (#2543 clause 2/3). A scalar
    string is one entry, which is the only reading that cannot invent a difference
    out of a quoting choice.

    The value is a sorted LIST, never a set, because the drift row travels: the
    report is serialised with `json.dumps` on its way to disk and again by
    `--json`, and a `set` in it is a TypeError inside the nightly job rather than
    a comparison — the check that exists to be read would stop producing a file.
    """
    raw = spec.get("ignore")
    if raw is None:
        return None
    if isinstance(raw, str):
        entries = [raw] if raw.strip() else []
    elif isinstance(raw, (list, tuple, set, frozenset)):
        entries = [str(e) for e in raw]
    else:
        entries = [str(raw)]
    return sorted(set(entries)) or None


# ---- #2750: which side of a disagreement somebody chose -----------------------
#
# Four compared fields still do not say which side of a difference is the one a
# person decided. A narrowing ruling is a hand edit to the daemon's file and a
# later commit to the template (#2180's ruling, applied 2026-10-07, carried by
# #2351, template leg committed as c41d85a3 / #2728), and while the two legs are
# apart the pair is diverged ON PURPOSE with the TEMPLATE ahead. For that row
# `RESYNC_COMMAND` is not the remedy but the revert: the live file is 50 lines
# with no comment lines at all and the template is 102 with 52 (`grep -c "^ *#"`
# on both, 2026-10-15), so the cp deletes the provenance header and the
# `autonomy-runs` and `sessions` rationale comments and widens the shipped glob
# back — while looking exactly like the hygiene step SETUP.md prescribes. The
# direction therefore has to come from the only place the ruling is written
# down, which is not YAML: `yaml.safe_load` discards comments, and a collection's
# own `pattern` value cannot tell a decision from a lapse.

#: `#2180` — the item a comment cites as having decided something.
_RULING_ITEM_RE = re.compile(r"#(\d{2,})\b")
#: A glob quoted in the comment. The one that is no longer the collection's own
#: pattern is the glob the ruling replaced.
_BACKTICKED_GLOB_RE = re.compile(r"`([^`\n]+)`")
_NARROWING_RE = re.compile(r"narrow", re.IGNORECASE)
_COLLECTIONS_KEY_RE = re.compile(r"^(?P<indent>[ \t]*)collections:\s*(?:#.*)?$")


def _template_collection_comments(text: str) -> dict[str, str]:
    """Each collection's own comment text, read from the template's raw bytes.

    A ruling that exists only in comments is invisible to everything that parses
    the file, so recovering it means reading it as text. A collection's block is
    every comment line inside its body plus the comment lines that document it
    from above; the tracked template writes rulings both ways — `subliminal`'s
    sits inside the body under its key, `autonomy-runs`' rationale sits above its
    key — so reading one place and not the other misses half the file.

    A comment at the collections' own indent documents the key that FOLLOWS it
    (that is how this template writes them), and a comment deeper in documents
    the collection it is inside. Collections are the keys one indent below
    `collections:`, whatever that indent turns out to be, and the block ends at
    the first shallower line — which is how `models:` closes it. No
    `collections:` block, or one with no key, is an empty answer, and an empty
    answer leaves every drift row on the documented re-sync.
    """
    lines = text.splitlines()
    start, parent = -1, ""
    for i, line in enumerate(lines):
        km = _COLLECTIONS_KEY_RE.match(line)
        if km:
            start, parent = i, km.group("indent")
            break
    if start < 0:
        return {}
    indent = ""
    for line in lines[start + 1:]:
        if line.strip() and not line.lstrip().startswith("#"):
            indent = line[: len(line) - len(line.lstrip())]
            break
    if not indent or indent == parent:
        return {}
    # A key's first character is never whitespace, which is what stops a `path:`
    # line four columns in from being read as a collection called `path`.
    key_re = re.compile(
        "^" + re.escape(indent) + r"(?P<name>[^#: \t][^:]*?):\s*(?:#.*)?$")
    blocks: dict[str, list[str]] = {}
    name: str | None = None
    pending: list[str] = []
    for line in lines[start + 1:]:
        stripped = line.strip()
        if not stripped:
            continue
        cur = line[: len(line) - len(line.lstrip())]
        if stripped.startswith("#"):
            if name is not None and len(cur) > len(indent):
                blocks.setdefault(name, []).append(stripped)
            else:
                pending.append(stripped)
            continue
        if len(cur) < len(indent):
            break
        km = key_re.match(line)
        if km:
            name = km.group("name").strip().strip("\"'")
            blocks.setdefault(name, [])
            blocks[name].extend(pending)
            pending = []
    return {k: "\n".join(v) for k, v in blocks.items() if v}


def _narrow_ruling(comments: str, template_pattern: str | None) -> dict | None:
    """`{"ruling_item": "#2180", "replaced_glob": "**/*.md"}` for a narrowing the
    comment records, else None.

    Three things have to be in the collection's own comments, because each one
    rules out a different false positive:

    * the word "narrow" — `autonomy-runs`' comment cites #67, #78 and #80 and
      quotes a glob, and decided nothing about either file, so a rule on "cites
      an item" would hand its pattern drift the wrong remedy;
    * a `#<digits>` item, because the remedy has to name who ruled: an operator
      choosing between two files reads the ruling before they copy either way,
      and a comment that only says "used to be wider" gives them nothing to read;
    * a backticked glob (a quoted value containing `*`) that is NOT the
      template's current pattern — that is the glob the ruling replaced. The
      `subliminal` block quotes both `**/*.md` (replaced) and `*.md` (the
      survivor), so taking any quoted glob would name the wrong value in the
      remedy line.

    The item cited is the first one, which is the ruling; #2351 is the carry that
    follows #2180 in that block.
    """
    if not comments or not _NARROWING_RE.search(comments):
        return None
    item = _RULING_ITEM_RE.search(comments)
    if not item:
        return None
    for cand in _BACKTICKED_GLOB_RE.findall(comments):
        if "*" in cand and cand != template_pattern:
            return {"ruling_item": "#" + item.group(1), "replaced_glob": cand}
    return None


def _narrow_rulings(path: Path, tmpl: dict[str, dict]) -> dict[str, dict]:
    """Which collections the template records as deliberately narrowed, by name.

    Reads the template a second time as text, because the parse that produced
    `tmpl` has already thrown the ruling away. A file whose bytes cannot be read
    has no rulings recorded, which is the safe direction to fall back to: every
    row keeps the re-sync the code prints today.
    """
    try:
        text = path.read_text()
    except Exception:  # noqa: BLE001 — no recorded ruling is the safe answer
        return {}
    out: dict[str, dict] = {}
    for name, comments in _template_collection_comments(text).items():
        spec = tmpl.get(name) or {}
        ruling = _narrow_ruling(comments, spec.get("pattern"))
        if ruling:
            out[name] = ruling
    return out


def _field_drift_rows(name: str, left: dict, right: dict,
                      left_label: str, right_label: str) -> list[dict]:
    """The rows for one collection declared on BOTH sides of a config comparison.

    Every compared field is judged on its own line, so a collection whose path
    moved *and* whose pattern was narrowed gets two rows. One row per field is
    what lets each row's two values be true: a single row could name one field
    and hide the other's difference. `path` and `pattern` are compared as their
    scalars — so a `**/*.md` narrowed to `*.md` on one side is one `kind:
    pattern` row naming both values, which is the #2543 finding — and `ignore`
    as a sorted set, so entries re-ordered on one side agree.

    The value keys carry the two sides' labels, because the same rows serve two
    pairs: `template`/`live`, and since #3158 the eval pin's copy against
    `live`. One builder is what makes clause 3's "the same per-collection drift
    rows" true by construction instead of by two loops agreeing.
    """
    rows: list[dict] = []
    if left.get("path") != right.get("path"):
        rows.append({"collection": name, "kind": "path_differs",
                     f"{left_label}_path": left.get("path"),
                     f"{right_label}_path": right.get("path")})
    if left.get("pattern") != right.get("pattern"):
        rows.append({"collection": name, "kind": "pattern",
                     f"{left_label}_pattern": left.get("pattern"),
                     f"{right_label}_pattern": right.get("pattern")})
    l_ignore, r_ignore = _ignore_of(left), _ignore_of(right)
    if l_ignore != r_ignore:
        rows.append({"collection": name, "kind": "ignore",
                     f"{left_label}_ignore": l_ignore,
                     f"{right_label}_ignore": r_ignore})
    return rows


def config_drift(template: Path = TEMPLATE_CONFIG, live: Path = LIVE_CONFIG,
                 pin: Path | None = None) -> dict:
    """Compare the committed template with the config the daemon actually reads,
    and the eval pin's copy of that config with the live file it is generated
    from (#3158 — the pin's copy was in nobody's compared set while it carried the
    pre-#2180 `subliminal` pattern for 27 days).

    Both files define the same set of qmd collections by hand, and only by hand:
    SETUP.md:619 installs template -> live and SETUP.md:631-635 re-syncs live ->
    template, and no code enforces either. So the failure mode is silent — the
    2026-09-19 live edit retargeted `sessions` onto the real export directory
    (~650 indexed documents) and deleted `facts`, and the tracked copy still
    described the 2026-09-07 world. A reindex from the stale template drops that
    collection from both the FTS and the vector legs.

    Compared: which collections exist, and each one's `path`, `pattern` and
    `ignore`. Those last two are new (#2543): they were originally skipped as
    fields this check made no claim about, which stopped being true the moment
    #2180 put a narrowing of `subliminal` on the schedule — applied live and
    committed to the template as two separate steps, `pattern` is the ONLY field
    that tells a half-landed pair from a reconciled one, so a check that skipped
    it printed `in_sync: true` over exactly the state it exists to catch.
    `pattern` is compared as its scalar, so a
    `**/*.md` narrowed to `*.md` on one side is one `kind: pattern` row naming
    both values, and `ignore` as a sorted set, so the same entries re-ordered
    agree. A key present on one side and absent on the other is drift with the
    silent side reported as `None` — absent on both sides is agreement, but an
    omitted key must not be allowed to read as agreement forever.
    Deliberately NOT compared: collection *order* and comments — a re-sync
    copies whole files, so those reconcile themselves and calling them drift
    would cry wolf every time the block is re-sorted — and not the files whole,
    which for these two would be a permanently red line: the live config is ~50
    lines and the template ~90 (`wc -l` on 2026-10-11), because the tracked copy
    carries the rationale comments a new host reads, so byte equality would
    report every comment as drift while naming none of the fields.

    Never raises and never changes the job's exit code: with either file missing
    there is nothing to compare, and that is a note in the report, not a failure.
    A malformed file — unparseable, or a `collections:` block that is not a
    mapping — is the same kind of answer, and so is a single collection whose
    body will not read: it is named in `malformed` and skipped, never scored as
    agreement.
    """
    # Derived from the live file's own directory unless a caller names one, so a
    # test (or a host) that moves `live` moves the pin's copy with it and the
    # comparison stays the pair that actually sits side by side.
    pin_path = Path(pin) if pin is not None else Path(live).parent / PIN_CONFIG_NAME
    out: dict = {
        "template": str(template),
        "live": str(live),
        "pin": str(pin_path),
        "drift": [],
        "drift_count": 0,
        "resync_command": RESYNC_COMMAND,
        "resync_direction": RESYNC_DIRECTION,
        "retake_pin_command": RETAKE_PIN_COMMAND,
        "retake_pin_direction": RETAKE_PIN_DIRECTION,
    }
    tmpl, tmpl_note, tmpl_bad = _qmd_collections(template)
    livec, live_note, live_bad = _qmd_collections(live)
    if tmpl_note:
        out["note"] = tmpl_note
        return out
    if live_note:
        out["note"] = live_note
        return out
    out["comparable"] = True
    if tmpl_bad or live_bad:
        out["malformed"] = {"template": tmpl_bad, "live": live_bad}
    # Which collections the template says it narrowed on purpose (#2750). Read
    # once for the whole file, before the loop, so a ruling costs one re-read of
    # the template and not one per collection.
    narrow = _narrow_rulings(template, tmpl)

    for name in sorted(set(tmpl) | set(livec)):
        # Order matters. Which collections exist is answerable even when one
        # body will not read, so presence is judged first; only a collection
        # declared on both sides with an unreadable body is genuinely
        # uncomparable, and that is never scored as agreement.
        if name not in livec:
            out["drift"].append(
                {"collection": name, "kind": "template_only",
                 "template_path": tmpl[name].get("path"), "live_path": None}
            )
        elif name not in tmpl:
            out["drift"].append(
                {"collection": name, "kind": "live_only",
                 "template_path": None, "live_path": livec[name].get("path")}
            )
        elif name in tmpl_bad or name in live_bad:
            # Declared on both sides, but one side's body is unknown, so no
            # comparison of it — path, pattern or ignore — means anything. Name
            # it rather than reporting either "no drift" or a change that was
            # never made, and emit that one row only: a pattern row underneath
            # would be an invented value for a side that has none.
            out["drift"].append(
                {"collection": name, "kind": "uncomparable_body",
                 "template_path": tmpl[name].get("path"),
                 "live_path": livec[name].get("path")}
            )
        else:
            rows = _field_drift_rows(name, tmpl[name], livec[name],
                                     "template", "live")
            # Only `pattern` can be a narrowing ruling: a path that moved or an
            # `ignore` list that changed is not what a template comment rules on,
            # so those rows keep the re-sync (#2750).
            ruling = narrow.get(name)
            if ruling:
                for row in rows:
                    if row["kind"] == "pattern":
                        row["recommend"] = RECOMMEND_NARROW
                        row["ruling_item"] = ruling["ruling_item"]
                        row["replaced_glob"] = ruling["replaced_glob"]
            out["drift"].extend(rows)

    # The eval pin's copy of the live config, judged field-for-field the same way
    # (#3158). This file was in nobody's compared set: `subliminal` sat at the
    # pre-#2180 vault-wide pattern in it from 2026-09-25 to 2026-10-22 while this
    # check published `in_sync: true`, because "the two files agree" was a claim
    # about the template and the live file only. It is not cosmetic — qmd rebuilds
    # the PIN's `store_collections` from this file on every
    # `serve --index evalpin` whose parsed config hash differs, so a drifted copy
    # serves the pin a corpus production no longer has, and every automod
    # regression verdict is scored against that corpus.
    pinc, pin_note, pin_bad = _qmd_collections(pin_path)
    if pin_note:
        # Nothing to compare is a note, exactly as an absent template is: the
        # absence of a pin's config is not drift, and a row per collection would
        # report the file's non-existence as a hundred differences.
        out["pin_note"] = pin_note
    else:
        out["pin_comparable"] = True
        if pin_bad:
            out.setdefault("malformed", {})["pin"] = pin_bad
        for name in sorted(set(livec) | set(pinc)):
            # Presence is judged first for the same reason it is above, and the
            # row's `recommend` is named here rather than left to the tail
            # `setdefault`: a pin copy is never reconciled by copying the
            # TEMPLATE anywhere.
            if name not in pinc:
                # The #1485 shape — a pin declaring no collection at all — now
                # named collection by collection instead of as a count.
                out["drift"].append(
                    {"collection": name, "kind": "pin_missing", "pair": "pin/live",
                     "recommend": RECOMMEND_RETAKE_PIN,
                     "pin_path": None, "live_path": livec[name].get("path")}
                )
            elif name not in livec:
                out["drift"].append(
                    {"collection": name, "kind": "pin_only", "pair": "pin/live",
                     "recommend": RECOMMEND_RETAKE_PIN,
                     "pin_path": pinc[name].get("path"), "live_path": None}
                )
            elif name in live_bad or name in pin_bad:
                out["drift"].append(
                    {"collection": name, "kind": "uncomparable_body",
                     "pair": "pin/live", "recommend": RECOMMEND_RETAKE_PIN,
                     "pin_path": pinc[name].get("path"),
                     "live_path": livec[name].get("path")}
                )
            else:
                for row in _field_drift_rows(name, pinc[name], livec[name],
                                             "pin", "live"):
                    row["pair"] = "pin/live"
                    row["recommend"] = RECOMMEND_RETAKE_PIN
                    out["drift"].append(row)

    # Every row says which way to reconcile it, including the rows whose answer
    # is the documented re-sync (#2750 clause 5): the printed advice is gone by
    # the time anybody reads the dated report, and the absence of a field must not
    # be the only evidence that a row was unexplained. `setdefault`, so the one
    # row that already carries `template_to_live` keeps it.
    for row in out["drift"]:
        row.setdefault("recommend", RECOMMEND_RESYNC)

    out["drift_count"] = len(out["drift"])
    out["in_sync"] = out["drift_count"] == 0
    return out


#: The per-field value a drift row names. A row carries exactly one of these
#: pairs — `template_<field>`/`live_<field>` — and which one follows its `kind`.
DRIFT_FIELDS = ("path", "pattern", "ignore")


def _drift_pair(row: dict) -> tuple:
    """The two values a drift row carries, whichever field its `kind` names.

    `main()`'s printer prints one line per drift row, and since #2543 the row's
    field is not always `path`: reading `template_path` off a `pattern` row
    printed None twice and named, on the one screen an operator reads, a
    difference they could not see. Whichever pair the row does carry is the
    answer; a row that carries none (`template_only` for a collection the daemon
    dropped, `uncomparable_body` for an unreadable body) prints None twice, which
    is what it means.

    Which of the two files is the non-live side follows the row's own `pair`
    (#3158 adds the pin/live pair), so a pin row's `pin_pattern` is read rather
    than reported as the None its row genuinely does not carry. A row with no
    `pair` is a template row, which is every row this function saw before then.
    """
    left = "pin" if row.get("pair") == "pin/live" else "template"
    for field in DRIFT_FIELDS:
        tk, lk = f"{left}_{field}", f"live_{field}"
        if tk in row or lk in row:
            return row.get(tk), row.get(lk)
    return None, None


def _narrow_remedy_lines(row: dict) -> list[str]:
    """What to tell an operator about a pattern drift the template ruled (#2750).

    No command is printed, deliberately. The form an operator already knows for
    closing drift is `cp`, and in either direction it is wrong on this row:
    live -> template reverts the ruling and deletes the template's comment lines
    with it, and template -> live would overwrite the live file's whole content to
    change one field. So the remedy is a hand edit of that field, and the lines
    have to carry what a command would have carried by construction: the file to
    edit, the value to put in it, the direction, and the item to read first.
    """
    item = row.get("ruling_item") or "an undated ruling"
    tv, _lv = _drift_pair(row)
    return [
        f"    {row['collection']} [{row['kind']}]  narrow ruling {item}: "
        f"template -> live, do NOT re-sync this row live -> template",
        f"      apply the template's pattern {tv!r} to {NARROW_REMEDY_TARGET} "
        f"(it replaced {row.get('replaced_glob')!r}); the re-sync would undo {item}",
    ]


# ---- #2180: one collection's root swallowing another collection's root -------
#
# `config_drift` answers "do the two files agree?", and on the live box they do —
# while one of the collections they both agree on, `subliminal`, is rooted at the
# vault itself (`path: /home/alansrobotlab/obsidian`, `pattern: "**/*.md"`,
# `ignore:` two entries) and every other vault collection is a subdirectory of it.
# So each of those files is indexed twice, once per collection, and the nightly has
# printed "template and live collections agree" over 6,423 redundant `documents`
# rows — 13,328 active rows over 6,905 distinct hashes, measured read-only on
# 2026-10-04. Containment *within* one config is a different property from
# agreement *between* two configs, and nothing read it: `git grep -n containment`
# over this file returns nothing before #2180.
#
# What the duplication costs is the `documents` table and `documents_fts` (the
# `documents_ai` trigger inserts one FTS row per active document row), the 934 MB
# of index around them, and the duplicate candidates the merge step then folds —
# not the vector store: `content_vectors` is keyed `(hash, seq)` and `vectors_vec`
# `hash_seq`, so a file's embeddings exist once however many collections index it.


def _root_of(spec: dict) -> str | None:
    """A collection's root as containment judges it, or None when it has none.

    `None` is the shape `_qmd_collections` already hands back for a collection whose
    body is not a mapping (`vault: qmd`, one mistyped line), so a broken definition
    costs that collection its pairs instead of taking the run down with a KeyError.
    Expanding `~` and normalising means `/a/b/`, `~me/a/b` and `/a/./a/b` all compare
    as the root they name.
    """
    raw = spec.get("path")
    if not raw:
        return None
    return os.path.normpath(os.path.expanduser(str(raw)))


def _contains(outer: str, inner: str) -> bool:
    """True when `outer` is a strict directory prefix of `inner`.

    Prefix-matched on normalised paths with the separator required: `/a/obsidian`
    contains `/a/obsidian/memory`, but not `/a/obsidianary`, and never itself — two
    collections pointed at one directory is a name-level question, not containment,
    and reporting it as containment would bury the real pairs under every alias of
    the same root.
    """
    return inner.startswith(outer + os.sep)


def collection_overlap(index: Path | None = None,
                       live: Path = LIVE_CONFIG) -> dict:
    """Measure collections whose roots contain other collections' roots (#2180).

    Every pair of *configured* collections where one root is a strict path prefix of
    the other is listed in `pairs` naming `containing` and `contained`, and carrying
    `shared_documents`: how many of the containing collection's active `documents`
    rows have a hash that also appears in the contained one. On the live config that
    is eleven pairs, all `subliminal` over one of the eleven vault subdirectories,
    and their counts sum to the 6,390 that `subliminal` measures on 2026-10-04 —
    2,824 knowledge, 2,138 backlog, 682 memory, 273 skills, 196 projects, 80 lloyd,
    57 work, 42 autonomy, 36 architecture, 31 personal, 31 people. The same figure
    per containing collection is in `by_containing`, which counts each document once
    however many collections nested inside it hold it.

    `documents`, `distinct_hashes`, `redundant_rows` and `duplication_ratio` measure
    the whole index the way the item's verification command does — `select count(*),
    count(distinct hash), count(*) - count(distinct hash) from documents where
    active = 1` — so this block alone shows a fix working: 13,328 rows / 6,905 hashes
    / 6,423 redundant at ratio 1.93 today, and 0 redundant at 1.0 once every file is
    indexed once.

    Two properties of the counts are stated rather than smoothed over: a pair counts
    *rows* of the containing side, so two documents holding one identical file under
    the containing root count twice — which is the duplication being reported, not an
    error in it — and in a chain (A contains B contains C) the (A,C) documents sit
    inside the (A,B) pair too, so pair counts sum to at least the `by_containing`
    aggregate rather than exactly to it.

    Read-only, and never an action: the index opens `mode=ro`, nothing here edits a
    config, narrows a collection or rebuilds an index, and the caller's exit code
    does not read this block. Narrowing or dropping a live collection changes what
    the serving daemon retrieves and costs a re-index of a 934 MB index, which is a
    person's decision and their command (#844:141-142 rules a deletion out on the
    same ground), and `config_drift` is the precedent for reporting a finding of this
    kind without acting on it.

    Nothing raises. An unreadable index reports `note` with the reason and keeps the
    pairs it could read off the config, with their counts `None` — a check that takes
    the nightly down when a file is missing is a check that stops being read, and a 0
    there would read as "nothing shared" on the one run that could not look. A config
    whose collections have no readable paths (every body malformed) yields
    `overlap_count: 0` with no note: that is the measured answer, and `config_drift`
    names those collections separately as `malformed`.
    """
    index = INDEX if index is None else index
    out: dict = {
        "live_config": str(live),
        "index": str(index),
        "pairs": [],
        "overlap_count": 0,
        "by_containing": {},
        "shared_documents": 0,
        "documents": None,
        "distinct_hashes": None,
        "redundant_rows": None,
        "duplication_ratio": None,
    }
    colls, note, _malformed = _qmd_collections(live)
    if note:
        out["note"] = note
        return out
    roots = {n: _root_of(spec) for n, spec in colls.items()}
    named = sorted(n for n, r in roots.items() if r)
    # The pairs are a fact about the CONFIG, so they are listed before the index is
    # opened and stay listed when that open fails: what this rung exists to catch is
    # a root that swallows its siblings, and a missing index does not make that true.
    out["pairs"] = [{"containing": c, "contained": o,
                     "containing_root": roots[c], "contained_root": roots[o],
                     "shared_documents": None}
                    for c, o in ((c, o) for c in named for o in named
                                 if c != o and _contains(roots[c], roots[o]))]
    out["overlap_count"] = len(out["pairs"])
    try:
        con = sqlite3.connect(f"file:{index}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error as e:
        out["note"] = (f"index unreadable at {index}: {e!r} — the containment pairs "
                       "above are read off the config, but no shared-hash or "
                       "duplication figure was measured")
        return out
    try:
        for p in out["pairs"]:
            p["shared_documents"] = _shared_docs(con, p["containing"],
                                                 [p["contained"]], out)
        for containing in sorted({p["containing"] for p in out["pairs"]}):
            nested = sorted({p["contained"] for p in out["pairs"]
                             if p["containing"] == containing})
            out["by_containing"][containing] = _shared_docs(con, containing, nested,
                                                            out)
        out["shared_documents"] = sum(out["by_containing"].values())
        try:
            rows, hashes = con.execute(
                "select count(*), count(distinct hash) from documents"
                " where active = 1").fetchone()
            out["documents"] = int(rows)
            out["distinct_hashes"] = int(hashes)
            # `redundant_rows` is the rows above 1:1, so the ratio and it are the
            # same finding in two units: 1.0 exactly when no two collections hold the
            # same content, and then 0 rows. A zero-row index has no hash to divide
            # by and reports 1.0 — the no-duplication answer, not a ZeroDivisionError.
            out["redundant_rows"] = int(rows) - int(hashes)
            out["duplication_ratio"] = round(rows / hashes, 4) if hashes else 1.0
        except sqlite3.Error as e:
            out.setdefault("errors", []).append(f"duplicate-row count: {e!r}")
    finally:
        con.close()
    return out


def _shared_docs(con: sqlite3.Connection, containing: str,
                 contained: list[str], out: dict) -> int:
    """Active docs of `containing` whose hash also sits in one of `contained`.

    The item's own verification query, parameterised, and run once per pair (then
    once per containing collection across all of its contained ones) so every figure
    in the report is the figure that query prints by hand against the same file:

        select count(*) from documents s
         where s.active = 1 and s.collection = 'subliminal'
           and exists (select 1 from documents o
                        where o.active = 1 and o.hash = s.hash
                          and o.collection != 'subliminal')

    A sqlite error — an index with no `documents` table, say — lands in `errors` and
    reads as 0 for that figure rather than raising: a nightly that dies on a missing
    table reports nothing at all, which is the failure this rung exists to close.
    """
    sql = (
        "select count(*) from documents s"
        " where s.active = 1 and s.collection = ?"
        "   and exists (select 1 from documents o"
        "               where o.active = 1 and o.hash = s.hash"
        f"                 and o.collection in ({', '.join('?' * len(contained))}))"
    )
    try:
        n = con.execute(sql, [containing, *contained]).fetchone()[0]
    except sqlite3.Error as e:
        out.setdefault("errors", []).append(
            f"{containing} -> {'/'.join(contained)}: {e!r}")
        return 0
    return int(n)


# ---- #1992: the side-copy rebuild, as a route a person invokes ----------------
#
# VEC0_REBUILD_RULED_OUT rules the rebuild out as an action of the nightly job and
# says what it is instead: a side copy of the index, re-embedded in full, swapped
# in. Until #1992 that existed only as that sentence. Occupancy fell 0.44 -> 0.34
# over 09-27..09-30 with dead MiB already past the floor, so the verdict was days
# from firing with nothing to run when it did.
#
# The route is reachable only through `--rebuild-side-copy <name>` (and `--swap`
# beside it). `main()` hands off to it before any of the nightly logic and the
# nightly path never calls into this section, so `capacity_verdict()` and
# `_exit_code()` stay report-and-exit.
#
# How the side copy stays off the live index: every qmd command carries
# `--index <name>`, which the CLI resolves to `~/.cache/qmd/<name>.sqlite` and to
# the config `~/.config/qmd/<name>.yml` (so the live config is copied there
# first). The only opens of the live database are `inspect_index()`'s `mode=ro`.
#
# Two things a person running it should know, both measured from the CLI's code
# and not yet from a run:
#   * the embed lock is per DIRECTORY (`.qmd-embed.lock` beside the database), so
#     the side copy's embed and the watcher's embed of the live index exclude each
#     other. A skipped side embed is retried; while the side embed holds the lock
#     the watcher's embeds wait, and the live index's vectors lag until it ends.
#   * a swap leaves `index.sqlite.bak-<stamp>` in the series the stray retention
#     above bounds to its newest member, so the next acting nightly run plans the
#     older backups for deletion. Which backup is worth keeping is a person's call.

#: A side index name: a plain token, never a path, never the live name.
SIDE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")
WATCHER_SERVICE = "agent-qmd-watcher"
#: One query that any index of this vault answers. Hits, not their ranking, are
#: what the check reads: an index with no vector leg returns none.
SIDE_PROBE_QUERY = "how the vault retrieval index is maintained"
#: The side embed is retried while the watcher holds the directory's embed lock.
SIDE_EMBED_ATTEMPTS = 40
SIDE_EMBED_RETRY_SLEEP_S = 30
SIDE_STEP_TIMEOUT_S = 4 * 3600


class SideCopyRefused(RuntimeError):
    """The route declined before doing anything; the message is the reason."""


def side_index_path(name: str) -> Path:
    return INDEX.with_name(f"{name}.sqlite")


def side_config_path(name: str) -> Path:
    return LIVE_CONFIG.with_name(f"{name}.yml")


def side_marker_path(name: str) -> Path:
    """Written by this route when it creates a side copy. A database of that name
    without it was made by something else (the eval side-indexes share this
    directory) and is never built on or swapped in."""
    return INDEX.with_name(f"{name}.sqlite.rebuild.json")


def _check_side_name(name: str) -> None:
    if not SIDE_NAME_RE.match(name or ""):
        raise SideCopyRefused(
            f"side index name {name!r} must match {SIDE_NAME_RE.pattern} — a plain "
            "token, so it cannot be a path")
    if side_index_path(name) == INDEX or name == INDEX.stem:
        raise SideCopyRefused(f"{name!r} is the live index's own name")


def _qmd_side(name: str, *args: str) -> list[str]:
    return ["/usr/bin/node", str(QMD_CLI), "--index", name, *args]


def side_copy_exists(name: str) -> bool:
    """True when this route built the named side copy and its database is on disk.

    The swap half keys off this and nothing else: a copy that is there is verified and
    swapped, one that is not is built first. The marker is what makes it this route's
    copy — the eval side indexes share `~/.cache/qmd/` and are never built on or swapped
    in — and the floor the build recorded in it is what the swap verifies against.
    """
    return side_marker_path(name).exists() and side_index_path(name).exists()


def side_copy_plan(name: str, swap: bool) -> list[str]:
    """The commands the route runs, in order, as a person would type them.

    The plan tracks the split (#3314). A swap whose copy is already on disk is the
    seconds-scale hand step, so the build commands are not in it: the plan is a promise
    about what the invocation will do, and printing `update` and `embed` above a run that
    will run neither is the same falsehood the prose used to tell.
    """
    cli = f"node {QMD_CLI} --index {name}"
    if swap and side_copy_exists(name):
        plan = [
            f"verify the copy already at {side_index_path(name)}: its non-orphan vectors "
            f">= the floor {side_marker_path(name).name} recorded, pending 0, vsearch "
            "hits > 0, its orphans under the live prune's bar, and the live index not "
            "outgrown since that build — measured only: this step prunes nothing",
        ]
    else:
        plan = [
            f"cp {LIVE_CONFIG} {side_config_path(name)}",
            f"{cli} update",
            f"{cli} embed    # retried while the watcher holds the embed lock",
            f"{cli} status   # pending must read 0",
            f"{cli} cleanup  # prune the orphans this top-up wrote (#4006): nothing "
            "else in the system prunes a dated copy",
            f"{cli} vsearch --format json -n 5 {SIDE_PROBE_QUERY!r}",
            f"verify: side non-orphan vectors >= live index's non-orphan vectors, "
            f"pending 0, vsearch hits > 0, orphans under the live prune's bar",
        ]
    if swap:
        ctl = f"supervisorctl -c {SUPERVISOR_CONF}"
        plan += [
            "refuse unless the verification above passed in this invocation",
            "hold regression.lock",
            f"{ctl} stop {WATCHER_SERVICE}",
            f"{ctl} stop {SERVICE}",
            f"mv {INDEX} {INDEX}.bak-<stamp>   # with its -wal and -shm",
            f"mv {side_index_path(name)} {INDEX}",
            f"{ctl} start {SERVICE}",
            f"{ctl} start {WATCHER_SERVICE}",
            f"node {QMD_CLI} vsearch --format json -n 5 {SIDE_PROBE_QUERY!r}",
        ]
    return plan


#: The two ways a side copy's orphans are read, and the bar they are held to.
#:
#: A dated `rebuild-YYYYMMDD` copy has no cleaner anywhere else in the system:
#: `lloyd-qmd-cleanup.service` runs `qmd.js cleanup` with NO `--index` (its
#: `ExecStart`, line 14), so the nightly timer prunes only the live index and the copy's
#: own figure can only ever move up while the live one moves down. #4006 measured one
#: 266-second top-up leave `rebuild-20261108` at 3,262 orphaned rows of 83,593 (ratio
#: 0.039) against the live index's 70 of 80,321 (0.0009) — every one of them written by
#: the top-up, since the fresh build two nights earlier ended at 0 — and the bar it is
#: held to here is not invented for the copy: it is the live prune's own `need_prune`
#: pair, imported and ANDed the same way.
def orphan_bar_exceeded(orphan_rows, orphan_ratio) -> bool:
    """True when a side copy's orphans pass the bar that makes the LIVE prune run.

    Both arms, ANDed, exactly as `main()` reads them — a small index does not trip the
    ratio on noise and a large one does not trip the floor on a healthy index. Read
    `>=` like the live check does, not `>`. A count that could not be measured is not a
    failure: an unreadable database is already named by the arm that could not read it.
    """
    return (orphan_rows is not None and orphan_ratio is not None
            and orphan_ratio >= ORPHAN_RATIO_TRIGGER
            and orphan_rows >= ORPHAN_ABS_TRIGGER)


def _orphan_note(v: dict) -> str:
    """The copy's dirt as one person-facing phrase, with the bar it was judged against.

    Printed beside the live/occupancy figures on the route's summary line so the ratio
    survives into the terminal output of the run whose report says `swapped: true` — the
    witness JSON holds `side_after`, but nothing a person reads did (#4006).
    """
    rows, ratio = v.get("side_orphan_rows"), v.get("side_orphan_ratio")
    if rows is None or ratio is None:
        return "orphans unmeasured"
    return (f"orphans {rows:,} = {ratio:.1%} (the live prune's bar: "
            f">= {ORPHAN_RATIO_TRIGGER:.0%} AND >= {ORPHAN_ABS_TRIGGER:,} rows)")


def _status_pending(out: str) -> int:
    for line in out.splitlines():
        t = line.strip()
        if t.startswith("Pending:"):
            digits = "".join(ch for ch in t if ch.isdigit())
            return int(digits) if digits else 0
    return 0


def _vsearch_hits(cmd: list[str]) -> int:
    """How many results one vector search returned; 0 when it failed or said nothing
    parseable. The query runs for real: that the vector leg answers is the claim."""
    rc, out = _sh(cmd, 600, env=QMD_ENV)
    if rc != 0:
        return 0
    start = out.find("[")
    if start < 0:
        return 0
    try:
        rows = json.loads(out[start:out.rindex("]") + 1])
    except ValueError:
        return 0
    return len(rows) if isinstance(rows, list) else 0


def rebuild_side_copy(name: str) -> dict:
    """Build and fully embed the named side index, then verify it. Never swaps.

    Returns the route's report; `report["verification"]["passed"]` is the only
    thing `swap_side_copy` accepts. Raises `SideCopyRefused` before touching
    anything when the name is bad, the live index cannot be read, a database of
    that name exists that this route did not create, or the disk has no room.
    """
    _check_side_name(name)
    side, cfg, marker = side_index_path(name), side_config_path(name), side_marker_path(name)
    report: dict = {"route": "rebuild-side-copy", "name": name, "side_index": str(side),
                    "actions": []}
    live = inspect_index()
    if live.get("error") or "vectors_live" not in live:
        raise SideCopyRefused(f"the live index could not be read: {live.get('error')}")
    report["live_before"] = live
    floor = int(live["vectors_live"])
    if side.exists() and not marker.exists():
        raise SideCopyRefused(
            f"{side} exists and this route did not create it (no {marker.name}); "
            "pick another name")
    free = shutil.disk_usage(INDEX.parent).free
    need = int(live.get("index_bytes") or 0)
    if free < need:
        raise SideCopyRefused(
            f"{free / 1e9:.2f} GB free beside the index, under the live footprint "
            f"of {need / 1e9:.2f} GB a side copy can reach")
    live_cfg = LIVE_CONFIG.read_bytes()
    if cfg.exists() and cfg.read_bytes() != live_cfg and not marker.exists():
        raise SideCopyRefused(f"{cfg} exists and differs from {LIVE_CONFIG}")

    marker.write_text(json.dumps({"name": name, "started": datetime.now().isoformat(),
                                  "floor_vectors_live": floor}))
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_bytes(live_cfg)
    report["actions"].append(f"config: {LIVE_CONFIG} -> {cfg}")

    t = time.time()
    rc, out = _sh(_qmd_side(name, "update"), SIDE_STEP_TIMEOUT_S, env=QMD_ENV)
    report["actions"].append(f"update rc={rc} in {time.time() - t:.0f}s :: {_last_line(out)}")
    update_ok = rc == 0

    pending, embed_ok = -1, False
    if update_ok:
        for attempt in range(1, SIDE_EMBED_ATTEMPTS + 1):
            t = time.time()
            rc, out = _sh(_qmd_side(name, "embed"), SIDE_STEP_TIMEOUT_S, env=QMD_ENV)
            report["actions"].append(
                f"embed #{attempt} rc={rc} in {time.time() - t:.0f}s :: {_last_line(out)}")
            src, sout = _sh(_qmd_side(name, "status"), 180, env=QMD_ENV)
            pending = _status_pending(sout) if src == 0 else -1
            if rc != 0:
                break
            if pending == 0:
                embed_ok = True
                break
            # rc 0 with work left: the lock was busy, or a pass ended early. Wait
            # for the watcher's cycle to release the lock and go again.
            time.sleep(SIDE_EMBED_RETRY_SLEEP_S)

    # Prune the copy before anything about it is measured (#4006). A top-up re-writes
    # the hash of every edited document, and an edited document orphans its whole chunk
    # series IN THE COPY: 289 re-embedded hashes on the 2026-11-09 top-up left 3,262
    # orphaned rows, ~11 per edited document, and the copy's ratio can only climb from
    # there — no timer reaches a dated copy, because the nightly unit's `cleanup` has no
    # `--index` on it. Same verb the live mutating section runs, aimed at the copy
    # through `_qmd_side`, with the live prune's own 5400 s. It runs only on a copy whose
    # embed finished: an unfinished one is already refused by the arm below, and pruning
    # a half-written index is not what that step is for.
    if embed_ok:
        t = time.time()
        rc, out = _sh(_qmd_side(name, "cleanup"), 5400, env=QMD_ENV)
        report["actions"].append(f"cleanup rc={rc} in {time.time() - t:.0f}s :: "
                                 f"{_last_line(out)}")

    after = inspect_index(side)
    report["side_after"] = after
    # The copy is counted on the ruler `floor` itself measures — non-orphan vectors — not
    # on `vec0.live_rows`, which still holds the rows of vectors the join does not count.
    # The old basis is why the copy could read 83,593 against a floor of 80,251 and pass:
    # 3,262 of those rows were orphans, so pruning took the copy to ~80,331 and left an
    # 80-row margin where the bar needed a count that means "vectors a query can return".
    side_rows = after.get("vectors_live") if not after.get("error") else None
    side_orphans = after.get("vectors_orphaned") if not after.get("error") else None
    side_ratio = after.get("orphan_ratio") if not after.get("error") else None
    hits = _vsearch_hits(_qmd_side(name, "vsearch", "--format", "json", "-n", "5",
                                   SIDE_PROBE_QUERY)) if embed_ok else 0
    failed = []
    if not update_ok:
        failed.append("`update` did not exit 0")
    if not embed_ok:
        failed.append(f"the embed did not finish (pending {pending})")
    if side_rows is None or side_rows < floor:
        failed.append(f"side live_rows {side_rows} is under the live index's "
                      f"{floor} non-orphan vectors")
    if hits <= 0:
        failed.append("the vsearch against the side index returned no hits")
    if orphan_bar_exceeded(side_orphans, side_ratio):
        failed.append(f"the side copy holds {side_orphans:,} orphaned vectors "
                      f"({side_ratio:.1%} of {after.get('vectors_total'):,}), past the "
                      f"live prune's own bar of {ORPHAN_RATIO_TRIGGER:.0%} ratio AND "
                      f"{ORPHAN_ABS_TRIGGER:,} rows")
    report["verification"] = {
        "passed": not failed,
        "name": name,
        # The copy's NON-ORPHAN vectors: the quantity `floor_vectors_live` is a count of.
        "side_live_rows": side_rows,
        "side_vec0_live_rows": (after.get("vec0") or {}).get("live_rows"),
        # The floor is the live index's NON-ORPHAN vectors, not its vec0 live_rows:
        # the live table still holds its orphans, a fresh copy never has them, so
        # the raw count is a bar a correct rebuild cannot reach.
        "floor_vectors_live": floor,
        "live_vec0_live_rows": (live.get("vec0") or {}).get("live_rows"),
        "pending_embeddings": pending,
        "vsearch_hits": hits,
        # The copy's own dirt, measured after the prune, on the same witness that says
        # whether it may be swapped in (#4006).
        "side_orphan_rows": side_orphans,
        "side_orphan_ratio": side_ratio,
        "orphan_bar": {"ratio": ORPHAN_RATIO_TRIGGER, "rows": ORPHAN_ABS_TRIGGER},
        "failed": failed,
    }
    report["side_bytes"] = after.get("index_bytes")
    report["side_occupancy"] = (after.get("vec0") or {}).get("occupancy")
    report["live_occupancy"] = (live.get("vec0") or {}).get("occupancy")
    return report


#: What a hand swap measures, and why the bar it reads is the copy's own recorded
#: floor rather than a fresh count off the live index.
#:
#: A fresh build's floor is the live index's non-orphan vectors AT THAT MOMENT
#: (`rebuild_side_copy`'s `floor_vectors_live`), and the copy that passes is therefore
#: always *below* the live index's `vec0.live_rows` by exactly that index's orphan count:
#: the two real reports show it, floor 42654 against `vec0.live_rows` 43941 on 2026-10-05
#: and 41536 against 43685 on 10-04, the gaps being the 1287 and 2149 orphaned vectors the
#: live table still holds and a fresh copy never has. So `vec0.live_rows` cannot be the
#: staleness bar — read that way, every correct copy is stale and the hand swap it exists
#: to protect could never be performed. Both checks below therefore use the same quantity
#: `rebuild_side_copy` uses: non-orphan vectors, counted off `content_vectors` joined to
#: `content`. It is the ruler the copy was built against, and unlike `vec0.live_rows` it
#: does not count rows the live index has already lost.
def verify_side_copy(name: str) -> dict:
    """Measure the side copy that is already there. Seconds, and it builds nothing.

    This is the half #3314 split off the ~36-minute rebuild so that `swap_side_copy`'s
    rule — verification must have passed in *this* invocation, "there is no flag, file or
    earlier run that stands in for it" — stays literally true for a copy built by an
    earlier one. Nothing durable is trusted for it: the returned dict is the same shape
    `rebuild_side_copy` returns, `"verified_without_build": true` aside, and
    `swap_side_copy` cannot tell the two apart.

    Three measurements are the same three a build ends with: the copy's own non-orphan
    vector count against the floor its build recorded in the marker, `qmd status` pending
    at 0, and one real `vsearch` against it. The fourth is new because a copy measured days
    after it was built needs something a fresh one never did: that the live index has not
    outgrown it since. That check is a count, not a set difference, so vectors deleted and
    added in balance do not move it — the floor says the copy is as full as its own build
    claimed, and this says nothing newer has arrived.

    A fifth figure rides here too — the copy's orphan rows and ratio (#4006) — and it is
    reported and gated, never acted on. This half runs NO `cleanup`: it is the
    seconds-scale step a person invokes from a terminal, and silently pruning a copy they
    are about to promote is not what `--swap` promises them. The prune belongs to the
    build/top-up half, which is the unattended one and the one that writes the orphans;
    what this half owes instead is that a person reading `swapped: true` can see the ratio
    they just installed, and that a copy past the live prune's own bar is refused rather
    than swapped.

    Raises `SideCopyRefused` only for a name that is not this route's copy at all. A copy
    that is there and measures wrong is reported, not raised: `failed` says how.
    """
    _check_side_name(name)
    side, marker = side_index_path(name), side_marker_path(name)
    if not marker.exists() or not side.exists():
        raise SideCopyRefused(
            f"{side} is not a side copy this route built (no {marker.name}); run "
            f"`--rebuild-side-copy {name}` to build one")
    try:
        built = json.loads(marker.read_text())
        floor = int(built["floor_vectors_live"])
    except (ValueError, KeyError, TypeError) as e:
        raise SideCopyRefused(
            f"{marker.name} does not record the floor the build was held to ({e!r}), so "
            f"there is nothing to verify {name} against") from e
    live = inspect_index()
    if live.get("error") or "vectors_live" not in live:
        raise SideCopyRefused(f"the live index could not be read: {live.get('error')}")

    report: dict = {"route": "verify-side-copy", "name": name, "side_index": str(side),
                    "actions": [], "live_before": live}
    after = inspect_index(side)
    report["side_after"] = after
    side_rows = after.get("vectors_live") if not after.get("error") else None
    side_orphans = after.get("vectors_orphaned") if not after.get("error") else None
    side_ratio = after.get("orphan_ratio") if not after.get("error") else None
    src, sout = _sh(_qmd_side(name, "status"), 180, env=QMD_ENV)
    pending = _status_pending(sout) if src == 0 else -1
    hits = _vsearch_hits(_qmd_side(name, "vsearch", "--format", "json", "-n", "5",
                                   SIDE_PROBE_QUERY))

    live_now = int(live["vectors_live"])
    failed = []
    if side_rows is None:
        failed.append(f"the side copy's own vec0 rows could not be read "
                      f"({after.get('error') or 'no vec0 table'})")
    elif side_rows < floor:
        failed.append(f"side live_rows {side_rows} is under the {floor} vectors its own "
                      f"build was held to (recorded in {marker.name})")
    if pending != 0:
        failed.append(f"the side copy has embeddings pending ({pending})")
    if hits <= 0:
        failed.append("the vsearch against the side index returned no hits")
    if floor < live_now:
        failed.append(f"{name} is stale: it was built against {floor} live vectors and "
                      f"the live index now holds {live_now} non-orphan ones, so the "
                      f"{live_now - floor} vectors ingested since that build are not in it")
    if orphan_bar_exceeded(side_orphans, side_ratio):
        failed.append(f"the side copy holds {side_orphans:,} orphaned vectors "
                      f"({side_ratio:.1%} of {after.get('vectors_total'):,}), past the "
                      f"live prune's own bar of {ORPHAN_RATIO_TRIGGER:.0%} ratio AND "
                      f"{ORPHAN_ABS_TRIGGER:,} rows")
    report["verification"] = {
        "passed": not failed,
        "name": name,
        "verified_without_build": True,
        # The copy's NON-ORPHAN vectors — the quantity `floor` is a count of, and the one
        # `side_vec0_live_rows` above the orphans that inflates it are not (#4006).
        "side_live_rows": side_rows,
        "side_vec0_live_rows": (after.get("vec0") or {}).get("live_rows"),
        # The floor the build recorded, not a fresh count: see the note above.
        "floor_vectors_live": floor,
        "live_vec0_live_rows": (live.get("vec0") or {}).get("live_rows"),
        "live_vectors_live": live_now,
        "stale": floor < live_now,
        "pending_embeddings": pending,
        "vsearch_hits": hits,
        "side_orphan_rows": side_orphans,
        "side_orphan_ratio": side_ratio,
        "orphan_bar": {"ratio": ORPHAN_RATIO_TRIGGER, "rows": ORPHAN_ABS_TRIGGER},
        "failed": failed,
    }
    report["side_bytes"] = after.get("index_bytes")
    report["side_occupancy"] = (after.get("vec0") or {}).get("occupancy")
    report["live_occupancy"] = (live.get("vec0") or {}).get("occupancy")
    return report


def _regression_lock():
    """`regression.lock`, held across the daemon restart: a promotion's regression
    check times the same daemon, and a restart under it reads as a regression."""
    from scripts.automod import state as S
    return S.Lock(S.STATE_DIR / "regression.lock", owner=f"qmd side-copy swap {os.getpid()}")


#: The one wording of "how to undo a swap", shared by the recipe a hand swap prints when
#: its post-check fails, the line a successful swap always prints, and the
#: `side_copy_swap` block of a nightly report. A revert instruction that exists in two
#: spellings is one that drifts, and after #3978 the unattended path prints it on a night
#: nobody watched.
SWAP_REVERT_COMMAND = (
    "stop {watcher} and {daemon}, then mv {index} aside and mv {bak} {index} "
    "(with its -wal and -shm), then start them again")


def drop_older_backups(keep: Path) -> dict:
    """Unlink every older `index.sqlite.bak-*` in the series, keeping `keep` and its sidecars.

    #3978 clause 4. The swap makes one backup per run and the live index is 1.4 GB, so a
    swap every ~3 weeks with nothing dropped is a pile that grows without bound — and the
    general stray sweep cannot be counted on to clear it. Its rule 2 holds an older copy
    whose `-shm`/`-wal` mtime still reads as a current read-write open, and that is exactly
    the state the real 2026-10-30 `.bak` is in: its sidecars are stamped the same morning
    as a run that never opened them (#2119's measured false-hold, which held 1.19 GB for
    six runs). The swap is therefore its own retention event, gated on the one thing the
    sweep has no access to: this swap's post-check passed, so the copy it replaced is the
    only revert target still worth having.

    Deliberately unconditional about mtime and about `code_reference_hits`, and safe for a
    reason the sweep is not: `swap_side_copy` calls this with both services stopped or
    freshly restarted on the NEW database, and an older `.bak` is a name nothing in this
    sequence can be holding open. `failed` names anything that would not unlink, so a
    partial drop is reported rather than a clean count.
    """
    dropped: list[str] = []
    failed: dict[str, str] = {}
    for p in sorted(INDEX.parent.glob(f"{INDEX.name}{BACKUP_INFIX}-*")):
        if p.name == keep.name or p.name.startswith(keep.name + "-"):
            continue                       # this swap's own backup and its -wal/-shm
        if not p.is_file():
            continue
        try:
            p.unlink()
        except OSError as e:               # reported, never swallowed
            failed[p.name] = f"{type(e).__name__}: {e}"
            continue
        dropped.append(p.name)
    return {"kept": keep.name, "dropped": dropped, "failed": failed}


def restore_swap_backup(bak: Path, side: Path) -> dict:
    """Put a swap back: the backup returns over the live index, the copy back to its own name.

    #3978 clause 3, and the half that makes an unattended swap survivable. The inverse of
    `swap_side_copy`'s renames in the same order it used (stop both services, move, start
    them), called while `regression.lock` is still held. Nothing opens either database:
    the failed copy is the thing currently answering to `INDEX`, and the live trio is where
    the swap renamed it under `bak`.

    The copy that failed is restored under its own side-copy name rather than deleted. Its
    marker is still there — a restoring swap does not undo the build's work — so the disk
    reads as a held side copy again and the next night's top-up can fix what this one could
    not, instead of paying a 36-minute re-embed to discover the same failure.
    """
    out: dict = {"restored": False, "restore_actions": []}
    try:
        for svc in (WATCHER_SERVICE, SERVICE):
            rc, _ = supervisor("stop", service=svc)
            out["restore_actions"].append(f"stop {svc} rc={rc}")
        for suffix in ("",) + LIVE_SIDECARS:
            src = INDEX.with_name(INDEX.name + suffix)
            if src.exists():
                dst = side.with_name(side.name + suffix)
                os.rename(src, dst)
                out["restore_actions"].append(f"{src.name} -> {dst.name}")
        for suffix in ("",) + LIVE_SIDECARS:
            src = bak.with_name(bak.name + suffix)
            if src.exists():
                dst = INDEX.with_name(INDEX.name + suffix)
                os.rename(src, dst)
                out["restore_actions"].append(f"{src.name} -> {dst.name}")
        out["restored"] = True
    except Exception as e:  # noqa: BLE001 — a half-moved trio must be reported, not raised
        out["restore_failed"] = f"{type(e).__name__}: {e}"
    finally:
        for svc in (SERVICE, WATCHER_SERVICE):
            rc, _ = supervisor("start", service=svc)
            out["restore_actions"].append(f"start {svc} rc={rc}")
        out["restored_daemon_healthy"] = daemon_healthy()
    return out


def swap_side_copy(name: str, verification: dict | None,
                   *, auto_restore: bool = False) -> dict:
    """Move the verified side copy into the live index's place.

    Refuses outright unless `verification` is the passed result `rebuild_side_copy` or
    `verify_side_copy` returned for this name in this process: there is no flag, file or
    earlier run that stands in for it. The live database is renamed, never opened.

    `auto_restore` is the unattended half (#3978, Alan's ruling on #3119): when the
    post-swap health/retrieval check fails, this function moves the backup back over the
    live index itself, restarts both services and records `restored`, instead of leaving a
    `to_undo` recipe for a reader who is by definition not there. The hand route leaves the
    default False and prints the recipe, because there the person holding the terminal is
    the one who decides whether a bad-looking copy is worth a second look. Either way
    `retrieval_ok` stays False, and that is what moves the caller's exit code.
    """
    _check_side_name(name)
    if not verification or verification.get("passed") is not True \
            or verification.get("name") != name:
        raise SideCopyRefused(
            "swap refused: the side copy's verification did not pass in this "
            "invocation (" + "; ".join((verification or {}).get("failed") or
                                       ["no verification was run"]) + ")")
    side, marker = side_index_path(name), side_marker_path(name)
    if not marker.exists() or not side.exists():
        raise SideCopyRefused(f"swap refused: {side} is not a side copy this route built")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    bak = INDEX.with_name(f"{INDEX.name}{BACKUP_INFIX}-{stamp}")
    out: dict = {"backup": str(bak), "actions": [], "swapped": False}
    try:
        lock = _regression_lock().acquire()
    except Exception as e:  # noqa: BLE001 — LockHeld, or the state dir unreadable
        raise SideCopyRefused(f"swap refused: regression.lock is not free ({e})") from e
    try:
        # The side copy's own WAL is folded into its main file first, so one rename
        # carries the whole database. This is the side copy, not the live index.
        con = sqlite3.connect(side, timeout=60)
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
        for svc in (WATCHER_SERVICE, SERVICE):
            rc, _ = supervisor("stop", service=svc)
            out["actions"].append(f"stop {svc} rc={rc}")
        try:
            moved = []
            for suffix in ("",) + LIVE_SIDECARS:
                src = INDEX.with_name(INDEX.name + suffix)
                if src.exists():
                    dst = bak.with_name(bak.name + suffix)
                    os.rename(src, dst)
                    moved.append((src, dst))
            try:
                os.rename(side, INDEX)
            except OSError:
                for src, dst in reversed(moved):          # put the live index back
                    os.rename(dst, src)
                raise
            out["swapped"] = True
            out["actions"].append(f"{INDEX.name} -> {bak.name}; {side.name} -> {INDEX.name}")
        finally:
            for svc in (SERVICE, WATCHER_SERVICE):
                rc, _ = supervisor("start", service=svc)
                out["actions"].append(f"start {svc} rc={rc}")
        out["daemon_healthy"] = daemon_healthy()
        out["retrieval_hits"] = _vsearch_hits(
            ["/usr/bin/node", str(QMD_CLI), "vsearch", "--format", "json", "-n", "5",
             SIDE_PROBE_QUERY])
        out["retrieval_ok"] = out["daemon_healthy"] and out["retrieval_hits"] > 0
        revert = SWAP_REVERT_COMMAND.format(watcher=WATCHER_SERVICE, daemon=SERVICE,
                                            index=INDEX, bak=bak)
        out["revert"] = revert
        if out["retrieval_ok"]:
            marker.unlink(missing_ok=True)                # ours: written by the rebuild
            # Retention is gated on this check and on nothing else: see the function.
            out["backup_retention"] = drop_older_backups(bak)
        else:
            out["to_undo"] = revert
            if auto_restore:
                out.update(restore_swap_backup(bak, side))
                if out.get("restored"):
                    # Nothing is left to undo — the pre-swap index is serving again. What
                    # stays owed is the capacity itself, which is why the caller's exit
                    # code still goes red off `retrieval_ok`.
                    out.pop("to_undo", None)
            # A copy whose swap was restored keeps its marker deliberately: the database
            # is back under its own name, so it is a held side copy again and tonight's
            # failure is tomorrow's 11-second top-up rather than a fresh 36-minute build.
    finally:
        lock.release()
    return out


#: Why the swap asks for a terminal, in the words the refusing run prints (#2458).
#: Narrowed by #3314 to the swap alone: since the build split off it, this refusal is not
#: a refusal to build, and the message has to send the reader to the flag that needs no
#: terminal rather than implying the whole route does.
SWAP_NEEDS_TERMINAL = (
    "--swap is the hand step: it stops agent-qmd-watcher and the serving qmd daemon, so "
    "it is accepted only from an interactive terminal and stdin here is not one (#1992: "
    "by hand from a command line — #3978's nightly run is the only scheduled swap, and it "
    "is reached in-process, never by this flag). It is the only half that needs one. The BUILD — "
    "`--rebuild-side-copy <name>` with no --swap — re-embeds and verifies a copy without "
    "touching the serving path and may run unattended; the swap then takes that copy in "
    "seconds, or builds one first if none is there. Drop --swap to build and verify the "
    "side copy, or re-run the same command from a terminal.")


def _stdin_is_interactive() -> bool:
    """True only when this process is attached to a terminal on stdin.

    Read from `sys.stdin` at call time rather than from an environment variable, so the
    answer is the kernel's verdict on the file descriptor and not a caller's claim about
    who it is: a cron job, a worker or an autonomy task inherits a pipe or /dev/null and
    is refused by what it *is*, not by a name it could set. A missing stdin (a detached
    process started without one) is not a terminal either, and a stream the OS refuses
    to answer for is treated the same way — the burden of proof is on the interactive
    invocation.
    """
    stream = getattr(sys, "stdin", None)
    if stream is None:
        return False
    try:
        return bool(stream.isatty())
    except (ValueError, OSError):                   # closed or unusable: not a terminal
        return False


def run_side_copy_route(name: str, *, swap: bool, dry_run: bool, as_json: bool) -> int:
    """`--rebuild-side-copy <name>` [`--swap`] [`--dry-run`]. Exit 0 only when the
    side copy verified and, if a swap was asked for, retrieval answers afterwards.

    Two halves since #3314. `--swap` with the copy already on disk is the hand step
    alone: `verify_side_copy` measures it in this invocation and it swaps, in seconds,
    without a rebuild. `--swap` with no copy present falls back to build-then-swap
    (~36 minutes), because there is nothing to swap; a failure of that route is a report
    and exit 1, since the run did build something. `--swap` refused for having no
    terminal, or refused because the copy that is there failed verification or is stale,
    is exit 2 with the reason on stderr and no report at all — nothing was touched.
    Without `--swap` the route always builds, a copy that exists included: that is the
    unattended half, and it stops no service."""
    try:
        _check_side_name(name)
    except SideCopyRefused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    if dry_run:
        # Printed and returned before anything opens a database: a read-only open of
        # a WAL database can still create its -shm, and the promise here is that
        # `ls -l` on the index directory reads the same afterwards.
        for line in side_copy_plan(name, swap):
            print(line)
        print("dry-run: nothing was run")
        return 0
    # Behind that early return on purpose: the plan is a thing a scheduled run may
    # legitimately print, and only the act of swapping needs a person holding a
    # terminal. Everything below is the acting path — `rebuild_side_copy` and
    # `verify_side_copy` open the databases and `swap_side_copy` is the sole caller of
    # `supervisorctl stop` — so refusing here means a refused swap neither touches a
    # service nor writes a report, whether or not a verified copy is sitting there.
    if swap and not _stdin_is_interactive():
        print(f"refused: {SWAP_NEEDS_TERMINAL}", file=sys.stderr)
        return 2
    started = run_started()
    # The swap half no longer implies the build half (#3314). With the copy already on
    # disk the run verifies that copy and swaps it — seconds, which is the whole point —
    # and with none present it builds first, because there is nothing to swap. Without
    # `--swap` it always builds: that is the half that may run unattended, and a
    # scheduled build is meant to refresh a copy that is already there.
    hand_swap = bool(swap) and side_copy_exists(name)
    try:
        report = verify_side_copy(name) if hand_swap else rebuild_side_copy(name)
    except SideCopyRefused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    if hand_swap and not report["verification"]["passed"]:
        # A copy that is there and measures wrong is a refusal, not a swap with a note
        # in the report: nothing was built and nothing moved, so nothing is written
        # either. The run reports the way the terminal rail above does — exit 2 and the
        # reason on stderr — and `swap_side_copy` is never reached, so not one
        # `supervisorctl` command runs and the index directory reads untouched. A failed
        # build-then-swap still exits 1 with its report: that run did build something.
        print(f"refused: {name} cannot be swapped: "
              + "; ".join(report["verification"]["failed"]), file=sys.stderr)
        return 2
    rc = 0 if report["verification"]["passed"] else 1
    if swap:
        try:
            report["swap"] = swap_side_copy(name, report["verification"])
            if not report["swap"]["retrieval_ok"]:
                rc = 1
        except SideCopyRefused as e:
            report["swap"] = {"refused": str(e), "swapped": False}
            rc = 1
    # One clock expression on both sides of the minus: `datetime.now()` here against an
    # offset-bearing `started` is a TypeError on every acting run (#3665).
    report["elapsed_s"] = round((run_started() - started).total_seconds(), 1)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORT_DIR / f"qmd-side-copy-{name}-{started:%Y-%m-%dT%H%M%S}.json"
    out.write_text(json.dumps(report, indent=2))
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        v = report["verification"]
        if hand_swap:
            print(f"swapping the side copy {name} that is already there: verified in this "
                  f"invocation, no rebuild run")
        print(f"side copy {name}: verification {'passed' if v['passed'] else 'NOT passed'} "
              f"(live_rows {v['side_live_rows']} vs floor {v['floor_vectors_live']}, "
              f"pending {v['pending_embeddings']}, vsearch hits {v['vsearch_hits']}, "
              f"{_orphan_note(v)}); "
              f"{(report.get('side_bytes') or 0) / 1e6:.0f} MB at occupancy "
              f"{report.get('side_occupancy')} against live {report.get('live_occupancy')}")
        for why in v["failed"]:
            print(f"  - {why}")
        if swap:
            sw = report["swap"]
            print("swap: " + (sw.get("refused") or
                              f"swapped={sw['swapped']} retrieval_ok={sw.get('retrieval_ok')} "
                              f"backup {sw.get('backup')}"))
            if sw.get("revert") and sw.get("retrieval_ok"):
                # Only on a swap that stuck: on one that did not, `to_undo` below IS this
                # line, and printing the same mv twice reads as two different repairs.
                print(f"  to revert: {sw['revert']}")
            if sw.get("to_undo"):
                print(f"  to undo: {sw['to_undo']}")
        print(f"report: {out}")
    return rc


#: How long the scheduled build is allowed to run before its end instant is refused.
#: The two real hand builds measured `elapsed_s` 2149.8 s and 2197.0 s, so this is the
#: observed ~36 minutes plus ~4 of slack — and it is the quantity the window guard adds
#: to the start instant (#3460) WHEN NOTHING BETTER IS KNOWN. It is not a timeout: nothing
#: kills a build that overruns it, the guard only decides whether the run may begin. Since
#: #4540 it is a SECOND thing as well: the budget a FRESH build's projected cost is
#: compared against before the route is called, which is the first time this number has
#: ever been checked against a measured cost rather than only against the clock.
#:
#: Since #4654 those two uses are formally separated. `scheduled_build_window(at)` with no
#: duration still prices a build's END at start + this budget, which is the right figure
#: for a TOP-UP (the eight recent ones measured 123.6-347.2 s, so the budget only ever
#: over-prices one) and the only figure available when no vector count was measured; a
#: FRESH build's END is now priced at `projection["projected_s"]`, the run's own estimate,
#: because for a corpus this size the real build is nearer 5,100 s and the budget's "would
#: end HH:MM" was fiction for exactly the copy this route starts. The bound itself is
#: unchanged: it is still the line a fresh build's price is compared against, and what
#: fires past it is a DETACHED launch rather than a note to a person.
SCHEDULED_BUILD_BUDGET_S = 2400

#: The two dated measurements of a build over N PENDING HASHES, each naming its own date,
#: its own count and its own elapsed seconds, which is what `fresh_build_projection` prices
#: a fresh build from (#4957). Pending hashes are the driver because the build's `embed` legs
#: cost per hash, not per live vector: the 2026-11-08 build printed
#: `update rc=0 in 40s (10313 unique hashes need vectors)` and finished at 4,272.0 s with
#: 10,349 documents on the copy (`side_after.documents`, so the printed count and the finished
#: copy agree to 99.6%), and the 2026-11-28 build-route invocation printed
#: `update rc=0 in 4s (7474 unique hashes need vectors)` over `embed #1 ... in 1803s` /
#: `embed #2 ... in 164s` / `cleanup rc=0 in 18s` and reported `elapsed_s: 2026.2`.
#:
#: Labelled by route, because only one of them is a fresh build: the 2026-11-08 one is the
#: fresh `rebuild-20261108` witness committed at
#: `backlog/data/qmd-side-copy-rebuild-20261108-2026-11-08T050033.json` (a `wc -l -c` on those
#: bytes answers `69 1830`), and the 2026-11-28 one is an invocation over a copy minted the
#: previous evening, so it is a build-route invocation over N pending hashes and must never be
#: quoted as a fresh build. The runtime file is under the retention sweep, so the figures live
#: here rather than in a fixture, the way the two committed 2026-10 hand builds (2149.8 s,
#: 2197.0 s) live in `tests/fixtures/`.
#:
#: The rate a projection uses is the MEAN of these two, computed from the pairs below and
#: never transcribed as a constant: they disagree by 1.53x (0.2711 vs 0.4142 s/hash) and no
#: third large witness exists to choose between them, so the figure that prices a bound is
#: shown as the mid-point of what has actually been measured, with both endpoints printed
#: beside it. The band is regime-specific and this rate must never be applied to a small
#: count: sub-500-hash top-ups measured 0.599-1.189 s/hash (33 hashes cost 1.076 each, 3
#: hashes 3.833), which is fixed overhead dominating, and the projection is priced on the
#: FRESH branch only, where the pending count is always ~the whole corpus.
SIDE_COPY_BUILD_HASH_WITNESSES = (
    {"date": "2026-11-28", "hashes_pending": 7_474, "elapsed_s": 2026.2,
     "route": "a build-route invocation over a copy minted the previous evening"},
    {"date": "2026-11-08", "hashes_pending": 10_313, "elapsed_s": 4272.0,
     "route": "the fresh rebuild-20261108 build"},
)

#: The two legs of a build whose cost does not scale with the hash count, carried as measured
#: ranges with their dates and NOT added to a projection: the elapsed seconds above are whole
#: build durations that already contain them (the 2026-11-28 witness's own action lines sum to
#: 1,989 s inside its 2,026.2 s, and the 2026-11-08 one leaves 69 s between its action lines
#: and its `elapsed_s`). They are here so a reader can see how much of a small projection is
#: floor: across the 23 route reports that printed a pending count, `update` spans 2-47 s (47 s
#: is the 2026-10-05 build) and `cleanup` spans 8-26 s, though neither of the two witnesses
#: above is a clean pair — the 2026-11-08 build printed no `cleanup rc=` line at all.
SIDE_COPY_BUILD_OVERHEAD_S = {
    "update": {"min_s": 2, "max_s": 47, "measured": "23 route reports, 2026-10-05 to 2026-11-28"},
    "cleanup": {"min_s": 8, "max_s": 26, "measured": "the same 23 reports"},
}

#: Which regime the witnesses above were measured in, and the figures that are deliberately
#: NOT in the band. Re-derived 2026-12-07 over all 23 route reports under
#: `~/lloyd-data/_pipeline/reflection/` that printed a pending count: the five LARGE ones
#: (6,933 / 7,040 / 7,474 / 9,694 / 10,313 hashes) span 0.2711-0.4142 s/hash, while top-ups
#: under 500 hashes span 0.599-1.189 s/hash. A fresh build's pending count is always ~the whole
#: corpus, so the large-build band is the one that prices one; this record is here so the
#: small-count end of that 4x spread is never applied to a fresh projection.
SIDE_COPY_BUILD_HASH_REGIME_S = {
    "large_min_hashes": 6_933,
    "large_min_hash_rate": 0.2711,
    "large_max_hash_rate": 0.4142,
    "small_max_hashes": 500,
    "small_min_hash_rate": 0.599,
    "small_max_hash_rate": 1.189,
}

#: The FALLBACK price, used only when this run measured no pending-hash count at all: the one
#: committed measurement of a whole fresh build divided by the LIVE VECTORS it sat on —
#: 4,272.0 s at 78,980 live vectors = 0.054089642947581666 s per vector, transcribed on
#: 2026-11-24 from the same 2026-11-08 artifact (`elapsed_s`, `side_after.vectors_live`).
#: It is labelled a fallback in every string the projection prints, because it is the
#: mispricer #4957 exists to demote: it prices the whole live corpus as if every stored vector
#: needed re-embedding, which over-priced the 2026-11-28 build at ~5,142 s against the
#: 2,026.2 s it took, and on the 2026-12-07 index (111,058 live vectors over 12,036 active
#: distinct hashes) it still projects 6,007.1 s where the two witnesses above price 3,263-4,986.
SIDE_COPY_BUILD_WITNESS_ELAPSED_S = 4272.0
SIDE_COPY_BUILD_WITNESS_VECTORS_LIVE = 78_980

#: The local hours a scheduled build must not still be running in: the nightly window
#: [22, 23, 0, 1, 2, 3, 4] the reflection chain owns (`app/autonomy.py`'s
#: `preferred_hours` example). The embed window is why the guard exists at all — a
#: re-embed holds the per-directory embed lock and lags the watcher's embeds of the live
#: index, so an overrunning build would take the GPU and the vector leg's freshness
#: during the hours the nightly reflection writes are landing.
SCHEDULED_BUILD_WINDOW_HOURS = frozenset({22, 23, 0, 1, 2, 3, 4})

#: The command a person runs for the half this job may not take, printed verbatim by a
#: scheduled run that finds a copy already waiting. It is the route's own usage form.
HAND_SWAP_COMMAND = ("python scripts/maintenance/qmd_index_maintenance.py"
                     " --rebuild-side-copy {name} --swap")

#: The BUILD half's usage form. #4540 printed this whenever a fresh rebuild was too big for
#: this job to start, which — with the corpus past 44,371 live vectors, a bound the corpus
#: crossed for good — meant once per capacity cycle forever, and it is the sentence #4654
#: exists to retire: an over-budget fresh build is now DETACHED (#4654 clause 1) and needs no
#: terminal. `HAND_SWAP_COMMAND` is build-and-swap for a copy that already exists; this is
#: the build alone, for the copy that does not. It is printed on ONE path now: the detached
#: spawn failing with an `OSError` (fork/exec limits, an un-writable log), which is the only
#: remaining night on which a person is told to start a build. Check for a build in flight
#: FIRST, and the check that can actually see one is `pgrep -f qmd_index_maintenance` — not
#: the sentinel #4654 added at `~/.cache/qmd/.rebuild-inflight.json` in this same directory:
#: `claim_rebuild_inflight` is called at three sites, every one of them inside this job's
#: scheduled FRESH branch, so the sentinel can name a nightly's build and never a hand build,
#: this command's own included. Neither is a copy on disk any help: `rebuild_side_copy` writes
#: the copy's `.rebuild.json` BEFORE its first `qmd` step, so a copy that is half-embedded is
#: exactly as visible to `side_copy_exists` as one that is finished. Two builds at once share
#: one per-directory embed lock, and `pgrep` is the only thing that finds the second one.
HAND_BUILD_COMMAND = ("python scripts/maintenance/qmd_index_maintenance.py"
                      " --rebuild-side-copy {name}")


def scheduled_side_copy_name(at: datetime) -> str:
    """The name the scheduled build gives its copy: `rebuild-YYYYMMDD` of the run.

    The date-stamped convention is the two hand builds' own (`rebuild-20261004`,
    `rebuild-20261005`), and deriving it from the run date is what keeps the scheduled
    name from ever colliding with a person's: `rebuild_side_copy` refuses a name whose
    database exists without this route's marker ("pick another name"), so one fixed
    name that somebody happened to use by hand would make every nightly refuse itself
    against that copy for good.
    """
    return f"rebuild-{at:%Y%m%d}"


#: The date-shaped half of the two names this route's copies answer to, captured so a
#: copy's date can be read off its FILENAME. The marker beside it is deliberately not
#: parsed: `rebuild_side_copy` writes `started` as a naive local stamp
#: (`datetime.now().isoformat()`, live today as `"started": "2026-11-08T05:00:33.563930"`),
#: while the marker the test helper and the older builds write carries `built_utc` and no
#: `started` at all — a selector reading marker contents would therefore take one branch
#: under test and another in production, which is the class of naive-stamp bug `1c34bb38`
#: already had to close once for #2119.
#:
#: What stays true after #4827 is the SELECTION rule: which copy to top up is still read off
#: the NAME and nothing else. What changed is that a marker is now read for one purpose only —
#: `held_copy_in_progress` asks, about the copy that has already been picked, whether its last
#: stamp is recent enough to mean another process may still be writing it, and records a note
#: — and both stamp shapes are handled, the naive `started` and the `built_utc`-only fallback
#: to the file's mtime, so the split this comment warns about cannot reintroduce itself there.
#: The test helper plants production's shape as of that item.
HELD_SIDE_COPY_NAME_RE = re.compile(r"^rebuild-(\d{8})$")


def newest_held_side_copy(before_name: str | None = None) -> str | None:
    """The newest `rebuild-YYYYMMDD` copy this route owns, chosen by the date in its NAME.

    "Owns" is `side_copy_exists` and nothing more: a database with this route's marker
    beside it. A markerless database is somebody else's (the eval side indexes share
    `~/.cache/qmd/`), so it is skipped here exactly as `rebuild_side_copy` refuses it, and
    a name that is not date-shaped is skipped because its date cannot be read and the
    caller's question is a date.

    `before_name`, when given, is a name whose date a candidate must be STRICTLY EARLIER
    than. The scheduled caller passes its own run-date name, which keeps the copy that
    name already holds the "skip, build nothing" case it is today and offers only an
    EARLIER-dated copy for a top-up — the two together being the only reading of "one
    rebuild per capacity cycle" that leaves the same-date skip standing.

    Returns the name, or None when the disk holds no candidate. Globs the index directory
    and opens nothing, so asking costs no WAL sidecar and writes no byte.
    """
    cutoff = None
    if before_name is not None:
        before_m = HELD_SIDE_COPY_NAME_RE.match(before_name)
        cutoff = before_m.group(1) if before_m else None
    best_date: str | None = None
    best_name: str | None = None
    for p in sorted(INDEX.parent.glob("rebuild-*.sqlite")):
        mt = HELD_SIDE_COPY_NAME_RE.match(p.stem)
        if mt is None or not side_copy_exists(p.stem):
            continue
        date = mt.group(1)
        if cutoff is not None and date >= cutoff:
            continue
        if best_date is None or date > best_date:
            best_date, best_name = date, p.stem
    return best_name


def scheduled_build_window(at: datetime, build_s: float | None = None) -> dict:
    """Whether a build begun at `at` may start: one arithmetic check, on its END.

    `at + (build_s if build_s is not None else SCHEDULED_BUILD_BUDGET_S)` must fall outside
    `SCHEDULED_BUILD_WINDOW_HOURS`. The END is the measured quantity, not the start,
    because what the guard exists to avoid is a build *in progress* inside the nightly
    hours, and a start near the boundary is the only case where the two disagree.

    `build_s` is #4654's correction to what gets added to the start, and it is the second
    time this function has been asked to mean something other than what it was written for.
    The budget is a *policy* figure — 36 observed minutes plus slack — while a FRESH build's
    cost is a *measurement* this run makes anyway (`fresh_build_projection`), and on the
    2026-11-27 corpus the two disagree by a factor of more than two: 94,303 live vectors
    project to 5,100.8 s, so a 21:00:00 start priced at the budget prints "would end 21:40 →
    allowed" for a build whose real end is 22:25 — still holding the per-directory embed lock
    and the GPU an hour and a quarter into the window the guard exists to keep clear. #4540 made
    that fiction harmless only by refusing every over-budget fresh build, and #4654 removes
    that refusal, so the guard had to stop pricing the thing it guards by a number it
    borrowed. The caller that has a projection passes it; the top-up path and the
    unmeasured pass leave it None and keep the budget, which for a top-up is generous in
    the safe direction (recent top-ups measured 123.6-347.2 s).

    The nightly as scheduled passes it by an hour and a half on the budget's arithmetic,
    and by ~85 minutes on tonight's: task #81's own `preferred_hours: [5]` puts the start at
    05:00:51 / 05:01:10 / 05:01:20 on the three reports before this was filed, and 05:01 +
    2400 s = 05:41, hour 5, outside the window — as does 05:01 + 5,100.8 s = 06:26. The
    guard is a guard, not the reason it works at 05:00.
    """
    priced_s = SCHEDULED_BUILD_BUDGET_S if build_s is None else float(build_s)
    end = at + timedelta(seconds=priced_s)
    inside = end.hour in SCHEDULED_BUILD_WINDOW_HOURS
    window = sorted(SCHEDULED_BUILD_WINDOW_HOURS)
    return {
        "start_hour": at.hour, "end_hour": end.hour,
        "budget_s": SCHEDULED_BUILD_BUDGET_S, "priced_with_s": priced_s,
        "window_hours": window,
        "allowed": not inside,
        "reason": (f"a build started {at:%H:%M} would end {end:%H:%M}, inside the "
                   f"nightly hours {window}: refusing to start it" if inside else
                   f"a build started {at:%H:%M} ends {end:%H:%M}, outside the nightly "
                   f"hours {window}"),
    }


def pending_hash_count(index: Path | None = None) -> int | None:
    """The hashes a FRESH copy would still need vectors for, measured BEFORE the build.

    `select count(distinct hash) from documents where active = 1` over `index` (the live
    `INDEX` by default), opened `mode=ro` like every other read here. For a copy that does not
    exist yet that IS the whole active corpus, and it is the same quantity the build's own
    `update` leg prints once the copy exists — the 2026-11-08 fresh build printed 10,313 and
    the copy finished at 10,349 documents, so a pre-build count and the in-build print agree
    to 99.6% and the pre-build number is the only one available in time to price the decision.

    Returns None on any failure to read it — no index, no `documents` table, an index held by
    another writer, an unparseable answer. That is the honest answer, and
    `fresh_build_projection` treats it as "no count", which routes the price to the labelled
    fallback rather than inventing a count.
    """
    index = INDEX if index is None else index
    try:
        con = sqlite3.connect(f"file:{index}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return None
    try:
        return int(con.execute(
            "select count(distinct hash) from documents where active = 1").fetchone()[0])
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        con.close()


def fresh_build_projection(vectors_live, hashes_pending=None) -> dict | None:
    """What a FRESH rebuild would cost, priced off pending hashes where they are measurable.

    **The driver (#4957).** A build's cost is its `embed` legs, and those run over the hashes
    that still need vectors, not over the vectors already stored: `hashes_pending x
    SIDE_COPY_BUILD_HASH_WITNESSES`' mean rate, where `hashes_pending` is the count this run
    measured BEFORE the build (`pending_hash_count`, the same number the copy's `update` leg
    later prints) and each witness names its own date, count and elapsed seconds. Priced on
    today's index (12,036 active distinct hashes) that is 4,124.3 s; on the 2026-11-28
    witness's own inputs (7,474) it is 2,561.1 s, inside the 2,026.2-3,096.0 s the two
    witnesses bracket, where the old per-vector figure priced the same night at ~5,142 s
    against the 2,026.2 s it took.

    **The fallback, and only here.** When `hashes_pending` is None, 0 or unparseable the price
    falls back to `rate_s_per_vector x vectors_live` — the labelled
    `SIDE_COPY_BUILD_WITNESS_ELAPSED_S / SIDE_COPY_BUILD_WITNESS_VECTORS_LIVE` figure — and
    says so in every string, because that figure prices the whole live corpus rather than the
    work to be done. `basis` is the key a test pins, and no line prints an s/vector rate while
    a hash count was available.

    Returns None only when NEITHER count is measurable. An unmeasured index is not a cheap one
    — but the bound's whole claim is a build it can PROVE will not fit, and a measurement gap
    proves nothing, so the caller builds as it does today and says the projection was
    unavailable rather than inventing a second silent skip.

    Both rates are regime-specific: the hash witnesses are large builds (7,474 and 10,313
    pending) and sub-500-hash top-ups run 0.599-1.189 s/hash, so this function belongs on the
    FRESH branch, where the count is ~the whole corpus, and never on a top-up.
    """
    try:
        live = int(vectors_live)
    except (TypeError, ValueError):
        live = None
    if live is not None and live <= 0:
        live = None
    try:
        pending = int(hashes_pending)
    except (TypeError, ValueError):
        pending = None
    if pending is not None and pending <= 0:
        pending = None

    if pending is not None:
        rates = [w["elapsed_s"] / w["hashes_pending"]
                 for w in SIDE_COPY_BUILD_HASH_WITNESSES]
        rate = sum(rates) / len(rates)
        band = sorted(r * pending for r in rates)
        witnesses = " and ".join(
            f"the {w['date']} witness, {w['elapsed_s']:,.1f} s at {w['hashes_pending']:,} "
            f"hashes" for w in SIDE_COPY_BUILD_HASH_WITNESSES)
        return {
            "basis": "hashes_pending", "rate_s_per_hash": rate,
            "hashes_pending": pending, "projected_s": rate * pending,
            "budget_s": SCHEDULED_BUILD_BUDGET_S,
            "witness_band_s": band,
            "vectors_live": live,
            "basis_print": (f"{rate:.6f} s/hash over {pending:,} hashes pending "
                            f"(the mid-point of {witnesses}; those endpoints alone price "
                            f"this build at {band[0]:,.0f}-{band[-1]:,.0f} s)"),
            "overhead_s": SIDE_COPY_BUILD_OVERHEAD_S,
        }
    if live is None:
        return None
    rate = (SIDE_COPY_BUILD_WITNESS_ELAPSED_S
            / SIDE_COPY_BUILD_WITNESS_VECTORS_LIVE)
    return {
        "basis": "live_vector_fallback", "rate_s_per_vector": rate,
        "vectors_live": live, "projected_s": rate * live,
        "budget_s": SCHEDULED_BUILD_BUDGET_S,
        "hashes_pending": None,
        "basis_print": (f"the labelled live-vector fallback rate of {rate:.6f} s/vector over "
                        f"{live:,} live vectors, used ONLY because no pending-hash count was "
                        f"measurable — this prices every stored vector as if it still needed "
                        f"re-embedding, so it over-prices a build"),
        "overhead_s": SIDE_COPY_BUILD_OVERHEAD_S,
    }


#: The in-flight sentinel for the two FRESH-build paths (#4654): one small JSON file,
#: `{pid, name, started_iso}`, in the index directory. Its whole job is to answer a
#: question the disk cannot otherwise answer — is a rebuild running RIGHT NOW, in a shape no
#: other process would pick up as reusable? The marker beside a copy is NOT that answer, and
#: #4827 took out the opposite claim this block used to make: `rebuild_side_copy` writes its
#: `.rebuild.json` BEFORE its first `qmd` step (marker at :2879, first `qmd update` at :2886;
#: the 2026-11-27 build's marker was born 0.104 s before its own database), so an in-progress
#: copy IS visible to `side_copy_exists` and IS offered to a nightly by
#: `newest_held_side_copy`. What the selector cannot hand back is a build whose copy is not a
#: candidate yet at all — no database, or a name that is not date-shaped — and a second
#: nightly beside THAT would mint a second copy sharing one per-directory embed lock
#: (`~/.cache/qmd/.qmd-embed.lock`). Before this the only fence for that was a person typing
#: `pgrep -f qmd_index_maintenance` before starting a build, which #4540's owed text spells out
#: in those words — and once the nightly starts a build by itself there is no person at that
#: terminal to type it. Two things this sentinel therefore does NOT cover, both measured: the
#: exposure the marker guarantees, a nightly topping up a copy another process is still writing
#: (`held_copy_in_progress`, reported and deliberately not stopped), and any HAND build at
#: all — `claim_rebuild_inflight` is called only on the two fresh paths below, so this file
#: can name a scheduled build and never a person's, and `pgrep` stays the only check that can
#: see one.
REBUILD_INFLIGHT_NAME = ".rebuild-inflight.json"

#: A live sentinel older than this many budgets is REPORTED as stale, and nothing further
#: happens to it (#4654 clause 2). 2 x 2,400 s = 4,800 s, which the 2026-11-27 corpus's own
#: projection (5,100.8 s) already exceeds: an honestly-running build passes this age as a
#: matter of course, so the threshold marks "a reader should look" and is emphatically not
#: a licence to reap. Nothing is ever signalled at any age — `os.kill` appears in this file
#: exactly once, with signal 0, as the liveness probe — and `tests/test_qmd_index_maintenance.py`
#: asserts that no non-zero signal is sent while a sentinel is held. This is the same
#: "reporting threshold only, the only thing that happens at N days is that it is still
#: counted" shape #1644 settled for an unreachable `automod/*` branch tip.
REBUILD_INFLIGHT_STALE_BUDGETS = 2

#: What a detached build's log is called, under `REPORT_DIR`
#: (`~/lloyd-data/_pipeline/reflection/`) beside the route's own dated witnesses:
#: `rebuild-20261128-detached-build.log`. The nightly's stdout dies with the run that made
#: it, so this file is the only place the detached build's own `qmd` output survives.
DETACHED_BUILD_LOG_SUFFIX = "-detached-build.log"


def rebuild_inflight_path() -> Path:
    """The sentinel's path, derived from `INDEX` at call time like every other path here.

    A module-level constant would be a fourth path to keep in agreement with `INDEX`, and
    this suite redirects `INDEX` per node — a frozen parent would have every test below
    reading and writing one real `~/.cache/qmd/.rebuild-inflight.json` next to the live
    index the daemon is serving.
    """
    return INDEX.with_name(REBUILD_INFLIGHT_NAME)


def _pid_is_live(pid) -> bool:
    """Whether `pid` names a process right now: `os.kill(pid, 0)`, the classic probe.

    Signal 0 asks the kernel to run the permission/existence check and deliver nothing, so
    it cannot disturb a build that is merely slow. `ProcessLookupError` (ESRCH) is the dead
    case. `PermissionError` (EPERM) means the process EXISTS under a different uid, which is
    alive for our purposes — treating it as dead would let this route start a second build
    beside one it cannot see. Anything else (a non-integer pid, an EPERM-shaped OSError) is
    not a build we can wait for, and `check_rebuild_inflight` treats an unreadable pid the
    way it treats an unreadable file: reclaimed, not honoured.
    """
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False
    return True


def rebuild_inflight_age_s(started_iso, now: datetime) -> float | None:
    """How old a sentinel's `started_iso` is, or None when it cannot be read as an instant.

    Both clocks are offset-bearing: `claim_rebuild_inflight` writes `datetime.now()
    .astimezone().isoformat()`, and a stamp from an older writer with no offset is anchored
    to THIS zone by `.astimezone()` on the naive value rather than being compared as a
    TypeError — the failure class `run_started()` (#3665) exists to keep out of, and the
    reason the age is taken off the wall clock here instead of off `run_started()`: a
    sentinel outlives the run that wrote it, so ageing it on one run's pinned start instant
    would be wrong the moment that run is a test or a replay.
    """
    try:
        started = datetime.fromisoformat(str(started_iso)).astimezone()
    except (TypeError, ValueError):
        return None
    return (now - started).total_seconds()


#: The fallback bar for the one liveness question #4827 added to the top-up path: a copy whose
#: database was written less than this many seconds ago counts as still being written, but ONLY
#: when its marker cannot answer the question at all (no `started`, or one that will not parse).
#: 900 s is a measured margin, not a guess — the three most recent top-ups ran 123.6 s
#: (2026-12-01), 229.0 s (2026-12-03, `embed #1 rc=0 in 229s`) and 347.2 s (2026-11-28), so
#: fifteen minutes is between two and seven times the longest write this route is known to make
#: to a copy it already holds. The other arm's bar is no constant at all: it is
#: `fresh_build_projection`, the same price the window guard pays, because the question is
#: "could the build that made this copy still be running", and that is answered in the units a
#: build is measured in rather than in a policy figure borrowed for the arithmetic.
HELD_COPY_IN_PROGRESS_MTIME_S = 900


def held_copy_in_progress(name: str, vectors_live=None, hashes_pending=None,
                          now: datetime | None = None) -> dict | None:
    """Whether the copy a TOP-UP is about to take may still be being written, and what says so.

    Why this function exists is the invariant #4654 wrote into the sentinel's comment block the
    wrong way round. `rebuild_side_copy` stamps the copy's `.rebuild.json` BEFORE its first
    `qmd` step (`marker.write_text` at :2879, the first `qmd update` at :2886), so
    `side_copy_exists` — marker exists AND database exists — is true from the build's first
    second, and `newest_held_side_copy` offers an in-progress copy exactly as readily as a
    finished one. Disk agrees: the 2026-11-27 build's marker was born 0.104 s before its own
    database, with no route report beside it because that build died mid-embed. The nightly's
    exposure beside such a copy is therefore NOT a second copy minted next to it, which is the
    shape the sentinel fences, but a CONCURRENT TOP-UP OF THE SAME FILE, and that one is
    unfenced by design: `out["reused"]` is set above the call to `check_rebuild_inflight`,
    which lives in the fresh branch alone. The 2026-11-28 report is the live witness —
    `update rc=0 in 4s :: ... (7474 unique hashes need vectors)` and then `embed #1 rc=0 in
    1803s` on the copy born 21:09:18 the previous evening — recorded as a plain `reused`.

    Two readings, and only the fallback fires when the first cannot answer:

      * the marker's `started`, which `rebuild_side_copy` writes NAIVE LOCAL
        (`datetime.now().isoformat()`, live today as `"started": "2026-12-03T05:01:10.754007"`)
        and re-writes at the START of every leg it runs — including a top-up's. It is anchored
        by `rebuild_inflight_age_s`, the same `.astimezone()` shape that already reads the
        sentinel's stamp, and read against this run's fresh-build projection: a stamp younger
        than a build of this index would take is a build that may still be running.
      * the copy's mtime, under `HELD_COPY_IN_PROGRESS_MTIME_S`, for the markers that carry
        `built_utc` and no `started` at all — the older builds' shape, and this file's own test
        helper's until #4827 planted the real one.

    The bar the stamp is aged against is the SAME `fresh_build_projection` the build decision
    pays at the FRESH branch, priced off `hashes_pending` when the caller has it (#5159).
    Without it this reader always fell to the labelled live-vector fallback — the mispricer
    #4957 exists to demote — so on the 2026-12-12 index the note aged a stamp against
    105,979 live vectors x 4,272.0/78,980 = 5,732.4 s while the same run's 12,451 hashes
    pending price a build at 4,266.5 s (band 3,375.5-5,157.6 s): the note over-reported the
    collision window by ~1,466 s. The carried count is THIS run's, not the in-progress
    build's, which is the accepted approximation in the note's own wording — "a build of this
    index" — and the only alternative is no bound at all. With no measurable count (None, 0 or
    unparseable) the fallback still prices it, exactly as before this change.

    A readable `started` that says the build is over ENDS the question, and the mtime is not
    consulted: falling through there would let a `cp`, a `touch` or any later read of the file
    outrank the direct proof, and would report an ordinary held copy from an earlier night of a
    dwell as though it were being worked. Which of the two decided is in `basis`.

    The returned dict is a NOTE and nothing else. This function signals nothing — `os.kill`
    stays the single signal-0 probe in this file — deletes nothing, claims no sentinel, and is
    consulted by no decision: #4654 clause 2's no-kill rule stands, and the top-up still runs.
    """
    now = now or datetime.now().astimezone()
    try:
        marker_body = json.loads(side_marker_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        marker_body = {}
    started_iso = marker_body.get("started") if isinstance(marker_body, dict) else None
    started_age_s = rebuild_inflight_age_s(started_iso, now=now)

    mtime_age_s = None
    mtime_iso = None
    try:
        stamp = datetime.fromtimestamp(side_index_path(name).stat().st_mtime).astimezone()
    except OSError:
        stamp = None
    if stamp is not None:
        mtime_age_s = (now - stamp).total_seconds()
        mtime_iso = stamp.isoformat()

    # #5159: the count goes in, so this reader and the build decision are priced by one
    # measurement; a bare-arity call here silently took the live-vector fallback every night
    # a count was readable, which is the mispricer, not the exception.
    projection = fresh_build_projection(vectors_live, hashes_pending)
    projected_s = None if projection is None else projection["projected_s"]
    if started_age_s is not None:
        # The stamp answers when it can, and its answer stands. An unparseable or absent one is
        # what the mtime arm is for, so a readable stamp that says "finished" is never second-
        # guessed by a timestamp somebody else could have moved.
        if projected_s is None or started_age_s >= projected_s:
            return None
        basis, limit_s, age_s = "marker_started", projected_s, started_age_s
    elif mtime_age_s is not None and mtime_age_s < HELD_COPY_IN_PROGRESS_MTIME_S:
        basis, limit_s, age_s = ("copy_mtime", float(HELD_COPY_IN_PROGRESS_MTIME_S),
                                 mtime_age_s)
    else:
        return None
    whose_bar = ("the projection for a fresh build of this index" if basis == "marker_started"
                 else "the fallback bar for a copy whose marker has no readable `started`")
    return {"name": name, "basis": basis, "started": started_iso,
            "age_s": round(age_s, 1), "copy_mtime": mtime_iso,
            "copy_mtime_age_s": (None if mtime_age_s is None else round(mtime_age_s, 1)),
            "limit_s": round(limit_s, 1),
            "what_it_means": (
                f"a copy last worked on {age_s:,.1f} s ago is inside the {limit_s:,.1f} s that "
                f"{whose_bar} allows, so this top-up may be writing a database another process "
                "is still embedding into. That is the shape the marker guarantees, not an "
                "exception: `rebuild_side_copy` stamps it BEFORE its first `qmd` step, so a "
                "half-built copy is exactly as visible to `newest_held_side_copy` as a finished "
                "one, and no sentinel stands in the way — the sentinel is written only by the "
                "nightly's two fresh paths, so it cannot name a build whose copy already looks "
                "reusable, and it can never name a hand build at all. The two runs' `update` "
                "legs meet at SQLite's file lock and their `embed` legs at the shared per-"
                "directory `.qmd-embed.lock`. Nothing here stops either and nothing is "
                "signalled: reported, not prevented.")}


def check_rebuild_inflight(now: datetime | None = None) -> dict:
    """Whether a FRESH build may start, and everything the sentinel said (#4654 clauses 2-3).

    One call, one verdict, four states:

      * `none` — no sentinel file. `may_start` True.
      * `held` — the sentinel's pid is alive. `may_start` False, and the result carries
        `pid`, `name`, `started_iso`, `age_s` and `stale`. NOTHING is signalled, at this or
        any greater age: `stale` (older than `REBUILD_INFLIGHT_STALE_BUDGETS` budgets) is a
        word in a report, never an action, because on this corpus 4,800 s is inside one
        honest build.
      * `reclaimed` — the pid is dead, so the sentinel is deleted HERE and `may_start` is
        True with the deleted payload under `reclaimed`. Deleting is safe for the reason
        clause 2 gives: a dead pid cannot come back and start writing, and leaving the file
        would fence a build that no longer exists — which is how a crashed hand build would
        otherwise become a permanent refusal, the same trap the date-derived name exists to
        avoid.
      * `unreadable` — the file is there but is not JSON, or carries no integer pid.
        `may_start` True, the text is recorded, and the file is LEFT for the claim to
        overwrite. A fence that cannot answer its own question must not become a second
        reason to build nothing: that is `fresh_build_projection` returning None and the
        build going ahead anyway, same direction, same reasoning.

    `now` exists for the staleness edge; production never passes it.
    """
    now = now if now is not None else datetime.now().astimezone()
    path = rebuild_inflight_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"state": "none", "may_start": True, "path": str(path)}
    except OSError as e:
        return {"state": "unreadable", "may_start": True, "path": str(path),
                "unreadable": f"the sentinel could not be read: {type(e).__name__}: {e}"}
    try:
        payload = json.loads(raw)
        pid = int(payload["pid"])
    except (ValueError, TypeError, KeyError, AttributeError):
        return {"state": "unreadable", "may_start": True, "path": str(path),
                "unreadable": f"the sentinel is not a JSON object with an integer `pid`: "
                              f"{raw[:200]!r}"}
    if not _pid_is_live(pid):
        try:
            path.unlink()
            removed = True
        except OSError as e:
            # Could not delete it — a read-only mount, or somebody replaced it a moment
            # ago. Either way the pid is dead, so the fence does not hold; say which.
            removed = False
            stale_unlinked = f"{type(e).__name__}: {e}"
        out = {"state": "reclaimed", "may_start": True, "path": str(path),
               "reclaimed": {"pid": pid, "name": payload.get("name"),
                             "started_iso": payload.get("started_iso"),
                             "age_s": rebuild_inflight_age_s(payload.get("started_iso"), now),
                             "deleted": removed}}
        if not removed:
            out["reclaimed"]["unlink_failed"] = stale_unlinked
        return out
    age = rebuild_inflight_age_s(payload.get("started_iso"), now)
    stale_limit = REBUILD_INFLIGHT_STALE_BUDGETS * SCHEDULED_BUILD_BUDGET_S
    return {"state": "held", "may_start": False, "path": str(path),
            "pid": pid, "name": payload.get("name"),
            "started_iso": payload.get("started_iso"), "age_s": age,
            "stale": (age is not None and age > stale_limit),
            "stale_limit_s": stale_limit,
            "what_it_means": (
                f"a rebuild of {payload.get('name')!r} is running as pid {pid} "
                f"({'age unknown' if age is None else f'{age:,.0f} s'}), so this start "
                f"path spawned nothing: two builds in one index directory share one "
                f"embed lock"
                + (" — it is older than twice the build budget and is REPORTED as stale "
                   "only: nothing here signals or reaps a build it did not start"
                   if age is not None and age > stale_limit else ""))}


def claim_rebuild_inflight(name: str, pid=None) -> dict:
    """Write the sentinel for a fresh build this run is about to start (#4654 clause 3).

    Written BEFORE the build is started, not after: a fence installed afterwards is a fence
    with a 36-minute hole in it. `pid` defaults to this process, which is the honest answer
    for the in-process build half and a placeholder for the detached one — that caller
    re-calls this with the child's pid, because a sentinel naming a nightly that exits
    ninety seconds later would be reclaimed by the next night while the build it fenced is
    still embedding.

    Written via a pid-named temporary and `os.replace`, so a reader never sees a half-file
    and two claimers cannot collide on one scratch name. Returns the payload it wrote, so
    the block in the report is the same four numbers the file holds.
    """
    payload = {"pid": int(os.getpid() if pid is None else pid), "name": name,
               "started_iso": datetime.now().astimezone().isoformat()}
    path = rebuild_inflight_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return dict(payload, path=str(path))


def release_rebuild_inflight(name: str, pid=None) -> dict:
    """Drop a sentinel this process itself claimed (the in-process build half).

    Only when it still names THIS process and this name: a detached build's sentinel names
    a child that outlives us, and a sentinel belonging to somebody else's build is not ours
    to delete. An in-process build that dies with the run instead leaves its sentinel, and
    the next night reclaims it on the dead pid — which is why the file's own correctness
    does not depend on this call running.
    """
    pid = os.getpid() if pid is None else int(pid)
    path = rebuild_inflight_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"released": False, "because": "no readable sentinel to release",
                "path": str(path)}
    if int(payload.get("pid", -1)) != pid or payload.get("name") != name:
        return {"released": False, "path": str(path),
                "because": f"the sentinel names pid {payload.get('pid')} "
                           f"{payload.get('name')!r}, not this process ({pid}) building "
                           f"{name!r}: not ours to delete"}
    try:
        path.unlink()
    except OSError as e:
        return {"released": False, "path": str(path),
                "because": f"unlink failed: {type(e).__name__}: {e}"}
    return {"released": True, "path": str(path), "pid": pid, "name": name}


def detached_build_log_path(name: str) -> Path:
    """Where a detached build's own output goes: `REPORT_DIR/<name>-detached-build.log`."""
    return REPORT_DIR / f"{name}{DETACHED_BUILD_LOG_SUFFIX}"


def spawn_detached_side_copy_build(name: str, log_path: Path | None = None) -> dict:
    """Start the BUILD half in its OWN session and return at once — never waits (#4654 c1).

    This is the half #4540 wrote a command line for and left to a person. It is viable
    here because of what the nightly actually is: `workers/sources/scheduled_task.py`
    delegates to `autonomy.run_task()` IN PROCESS and `workers/pool.py` bounds the item
    with `asyncio.wait_for(source.execute(item), timeout=max_duration)`; neither
    `workers/pool.py` nor `app/autonomy.py` contains a `killpg`, and `--die-with-parent`
    belongs to the MCP Bash bwrap sandbox (`agent_mcp/_path_sandbox.py`), not to this
    scheduled path. So a plain `Popen` child would be a child of a process the pool is
    willing to abandon mid-call, while `start_new_session=True` (`setsid`, a new session
    with the child as leader) puts the build outside every process group the pool signals
    and lets it finish its ~85 minutes after this run has returned. That is the whole
    reason the argument is on the call and not merely a `nohup` in a shell string.

    `env=dict(QMD_ENV)`, not an inherited environment: `subprocess` REPLACES the child's
    environment wholesale, and `QMD_ENV` is the dict that pins `CUDA_VISIBLE_DEVICES` to
    the card qmd actually lives on (#4572, after #4571 and #4473 were both about runners
    left on card 0 by exactly this omission). A detached build that embedded on the retired
    card would be invisible to the sweeps, which read `conf.d` and `systemd` and never a
    spawn site.

    stdout and stderr are the same log file, opened append and closed here — the child
    keeps the descriptor. stdin is `/dev/null`, so the child is on a non-terminal exactly
    as the nightly is, and never inherits a controlling terminal to write to. Returns
    `{pid, name, argv, log_path}`; the caller turns that into the report's `detached` block.
    An `OSError` from `fork`/`exec` propagates to the caller, which still has the sentinel
    in hand and falls back to the printed hand command.
    """
    log_path = detached_build_log_path(name) if log_path is None else log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, str(Path(__file__).resolve()), "--rebuild-side-copy", name]
    with log_path.open("ab") as log:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, cwd=str(REPO_ROOT),
                                env=dict(QMD_ENV), start_new_session=True)
    return {"pid": proc.pid, "name": name, "argv": argv, "log_path": str(log_path)}


def scheduled_side_copy_build(started: datetime, vectors_live=None,
                              hashes_pending=None) -> dict:
    """Launch the BUILD half of the side-copy route from the nightly run (#3460).

    #3071's 2026-10-25 ruling accepts a ~2-3-week rebuild only if it stops being a
    37-minute sitting: "the build becomes schedulable, the swap stays by hand". #3314
    landed the split and no caller ever arrived for the build half, so the copy nobody
    built meant the sitting was still in front of a person. This is that caller: the job
    that already computes `capacity_approaching` builds the copy when none is there.

    Three rails keep it inside the ruling, and each is pinned by a node in
    `tests/test_qmd_index_maintenance.py`:

      * it never swaps. `run_side_copy_route` is called with `swap=False`, so
        `swap_side_copy` — which, with the `restore_swap_backup` it calls on a failed
        check, is where every `supervisorctl stop` in this file happens — is not reached
        from here, and #2458's terminal rail is untouched. What changed in #3978 is
        ONE FUNCTION FURTHER OUT: `scheduled_side_copy_swap` is a second caller of
        `swap_side_copy`, called by `main()` immediately after this one returns, and it
        takes only the copy this block records as `built` or `reused`.
      * it never starts a build whose end lands in `SCHEDULED_BUILD_WINDOW_HOURS`, and
        the refusal is both printed and recorded in the block it returns.
      * it never moves the exit code. The route's own rc is recorded as `route_rc` and
        dropped; a refused or failed build is recorded and swallowed, because on a night
        `need_capacity` is false the run's own verdict is still healthy, and a red
        nightly for a bonus build would be the boy-who-cried-wolf that #1897's red
        verdict exists to be and this one must not.
      * it never starts a FRESH build in-process that it can price past its own budget
        (#4540, superseded on the START half by #4654). What #4540 established is still
        true and still why the bound exists: an in-process build has exactly the lifetime of
        the run that asked for it, and task #81's job has an effective ceiling
        of 3,570 s however large its declared `timeout_seconds` is (`app/autonomy.py`'s
        clamp: `min(declared, max_duration - 30)` against the 3,600 s scheduled-task
        source). A killed build is not a red run: `_write_report` is reached only after
        the build block in `main()`, so the night loses its prune record, its verdict and
        its dated report too, and the next in-band night mints the same copy and dies at
        the same place. So the fresh branch prices the copy first
        (`fresh_build_projection`) and, past the budget, refuses with the numbers and the
        command a person runs where no timer applies. A held copy is still topped up on
        the same night: recent top-ups measured 123.6-347.2 s, minutes, nowhere near the
        bound, which is why the bound sits in the fresh branch and not above it.

    A copy this route already built under THIS NIGHT's name is not rebuilt: the run prints
    the exact `--swap` command instead and does nothing else, which is the payoff the split
    was for — the hand step then takes seconds, not 36 minutes.

    One full rebuild per capacity cycle, not per in-band night (#3954). A dwell in the
    `capacity_approaching` band is measured at nine consecutive nights (2026-10-21 →
    10-29), and it ends when a person swaps, not when occupancy climbs back out of the
    band, so minting a fresh `rebuild-<date>` every in-band night would pay the whole
    re-embed about nine times and leave about nine copies behind — the 2026-11-08 witness
    is one night's `elapsed_s: 4272.0`. So after the same-date skip, the run looks for the
    newest marker-bearing `rebuild-YYYYMMDD` copy dated EARLIER than tonight
    (`newest_held_side_copy`) and, finding one, re-runs the route under THAT name with
    `swap=False`: the route's own unattended half, which tops an existing copy up over the
    hashes it is missing — 35.5 s and 11.5 s against 4272.0 s for a fresh one, with its
    floor rewritten — and is the same call a person makes by hand. The block records which
    of the two happened as `reused` or `built`. An untouched held copy is not an option:
    `verify_side_copy` refuses one as stale the next morning, so a bound that merely
    declined while a copy stood would print a `--swap` command its own verify step
    rejects.
    """
    name = scheduled_side_copy_name(started)
    out: dict = {"name": name, "build_launched": False}
    if _stdin_is_interactive():
        # The route has its own flag for a terminal, and a person typing the plain
        # script did not ask to sit through a re-embed. This is the same measured
        # property #2458 refuses a swap on — what the kernel says about stdin.
        out["skipped"] = ("stdin is an interactive terminal: the hand route's "
                          "`--rebuild-side-copy NAME` is the invocation for a person")
        print(f"  side copy BUILD     skipped — {out['skipped']}")
        return out
    if side_copy_exists(name):
        out["skipped"] = "a copy this route built is already on disk: no build run"
        out["hand_step"] = HAND_SWAP_COMMAND.format(name=name)
        print(f"  side copy {name} is already built: no build run. The swap is the hand "
              f"step: {out['hand_step']}")
        return out
    window = scheduled_build_window(run_started())
    out["window"] = window
    if not window["allowed"]:
        # Decides before either half (#3460 clause 2, unchanged by #3954): a top-up holds
        # the same per-directory embed lock and loads the same model on the same GPU as a
        # fresh build, so it is refused on the same arithmetic.
        out["refused"] = window["reason"]
        print(f"  side copy build REFUSED  {window['reason']}")
        return out
    # The sentinel this process claimed for an IN-PROCESS build, or None. The detached path
    # never sets it (its claim must survive this run — see `REBUILD_INFLIGHT_NAME`), and the
    # top-up path never claims one at all, so `claimed is None` is exactly "this run has no
    # fence of its own to release".
    claimed: dict | None = None
    # The cycle bound (#3954): tonight's own name is excluded, so a copy found here is one
    # an earlier in-band night built and a person has not swapped yet.
    held = newest_held_side_copy(before_name=name)
    if held:
        name = held
        out["name"] = name
        out["reused"] = name
        # This branch is never priced (#3460 clause 2 stands): a top-up of a copy that exists
        # is not a fresh build, and pricing it at a fresh build's cost would refuse the cheap
        # half of this route on the strength of the expensive one. Recorded so a reader of the
        # report cannot mistake the absence of a projection for a projection that came out
        # under budget — and so the large-build s/hash band is never applied to a small count.
        out["hashes_measurable"] = False
        # #4827: `reused` alone is honest only when the copy is finished, and this line cannot
        # tell that on its own — `newest_held_side_copy` selected it on `side_copy_exists`,
        # which the build's own first-second marker satisfies. So the stamp is read here and
        # carried beside the reuse: the 2026-11-28 night recorded a plain `reused` over a
        # 1,803 s embed into a copy born 21:09:18 the previous evening with no route report.
        # The count crosses into the NOTE's age bar only (#5159): the bar asks "could the
        # build that made this copy still be running", and that question is priced the way
        # every other build question here is priced. It does not make this branch priced:
        # `hashes_measurable` above stays False and no `projection` key is recorded beside
        # `reused`, because a top-up is still not a fresh build.
        in_progress = held_copy_in_progress(name, vectors_live, hashes_pending)
        if in_progress:
            out["resumed_in_progress"] = in_progress
        print(f"  side copy TOP-UP    {name}: a copy this route built earlier in this "
              f"capacity cycle is on disk, so that name is topped up under the route "
              f"rather than a fresh rebuild minted ({window['reason']})")
        if in_progress:
            print(f"  side copy RESUMED     {name}: {in_progress['what_it_means']}")
    else:
        # #4540's bound, in the FRESH branch only and after the held-copy lookup, so a
        # top-up of a copy that already exists is never held up by the price of a build it
        # is not making. Recorded before the decision either way: an under-budget night
        # gets the same four numbers in its report, which is what lets a reader see that
        # the bound ran and did not fire, rather than distinguishing it from a version of
        # this script that had none.
        projection = fresh_build_projection(vectors_live, hashes_pending)
        out["projection"] = projection
        out["hashes_measurable"] = hashes_pending is not None
        # #4654 clause 4: from here the guard prices the END with this run's own projection,
        # because the projection is the build's real duration and the 2,400 s budget is a
        # policy figure borrowed for the arithmetic. The top-level check above stays on the
        # budget — it decides before either half, and a TOP-UP has no projection to offer,
        # since pricing a top-up at the price of a fresh build would refuse the cheap half
        # of this route on the strength of the expensive one.
        window = scheduled_build_window(run_started(),
                                        build_s=(None if projection is None
                                                 else projection["projected_s"]))
        out["window"] = window
        if not window["allowed"]:
            out["refused"] = window["reason"]
            print(f"  side copy build REFUSED  fresh {name}: {window['reason']}")
            return out
        # #4654 clauses 2-3: the fence, on BOTH fresh-start paths and on nothing else. It
        # sits here — after the projection and the window, before either kind of start — so
        # a night that was never going to build does not touch it, and a night that is about
        # to build cannot get past it without a verdict in hand. The held top-up path above
        # never reaches this line, and #4827 retired the reason this comment gave for that
        # being safe: a marker-bearing copy is NOT proof that nothing is being written to it,
        # since the marker is the first thing the build writes — the 2026-11-27 build stamped
        # its 0.104 s before its own database existed. The top-up stays unfenced for a
        # narrower and true reason: it cannot mint a SECOND copy beside anything, which is the
        # disaster this fence is sized for. What it can do is write the SAME file another
        # process is still embedding into — the shape the 2026-11-28 report shows — and that is
        # reported by `held_copy_in_progress` above rather than stopped here. Reporting rather
        # than refusing is deliberate: the copy is this route's own property and the only
        # candidate the swap below has, and #4827's clause 3 is the same judgment made
        # observable instead of enforced.
        fence = check_rebuild_inflight()
        if not fence["may_start"]:
            out["build_in_flight"] = fence
            print(f"  side copy build HELD     fresh {name}: {fence['what_it_means']}")
            return out
        if fence["state"] == "reclaimed":
            out["sentinel_reclaimed"] = fence["reclaimed"]
            print(f"  side copy sentinel     reclaimed a dead pid "
                  f"{fence['reclaimed']['pid']} ({fence['reclaimed']['name']!r}) left by an "
                  f"earlier build")
        elif fence["state"] == "unreadable":
            out["sentinel_unreadable"] = fence["unreadable"]
            print(f"  side copy sentinel     {fence['unreadable']}")
        over_budget = (projection is not None
                       and projection["projected_s"] > SCHEDULED_BUILD_BUDGET_S)
        if over_budget:
            # #4654 clause 1: the half #4540 handed to a person. The build cannot fit this
            # run's timer, so it is started in its own session and this run gets on with the
            # night — the prune, the checkpoint, the verdict and the dated report all still
            # happen, which is the thing a killed in-process build used to lose. No `refused`
            # and no `hand_build` on this path: the command a person types is what the
            # `spawn_detached_side_copy_build` FALLBACK below prints, and only there.
            out["sentinel"] = claim_rebuild_inflight(name)
            try:
                spawn = spawn_detached_side_copy_build(name)
            except OSError as e:
                out["failed"] = (f"the detached build could not be started: "
                                 f"{type(e).__name__}: {e}")
                out["sentinel_released"] = release_rebuild_inflight(name)
                out["hand_build"] = HAND_BUILD_COMMAND.format(name=name)
                print(f"  side copy build FAILED   fresh {name}: {out['failed']} — a person "
                      f"starts it where no timer applies (after `pgrep -f "
                      f"qmd_index_maintenance` says none is in flight): "
                      f"{out['hand_build']}")
                return out
            # The claim names THIS process, which exits within the minute; re-write it with
            # the child's pid, or the next nightly would find a dead pid, reclaim the fence,
            # and mint a second copy beside a build that is still embedding — the exact
            # two-builds-one-embed-lock collision the file exists to prevent.
            out["sentinel"] = claim_rebuild_inflight(name, pid=spawn["pid"])
            out["build_launched"] = True
            out["detached"] = dict(
                spawn,
                projected_s=projection["projected_s"],
                budget_s=SCHEDULED_BUILD_BUDGET_S,
                end_hour=window["end_hour"],
                reason=(f"a fresh copy of this index projects to "
                        f"{projection['projected_s']:,.0f} s from "
                        f"{projection['basis_print']}, over this "
                        f"route's {SCHEDULED_BUILD_BUDGET_S} s build budget, so the build is "
                        f"started in its own session instead of being left for a terminal "
                        f"(#4654, replacing #4540's refusal on this path)"),
                concurrency=(
                    "this night's `wal_checkpoint`, and its prune/embed legs if the work "
                    "gate opens them, now run beside the build started here. Recorded "
                    "rather than engineered away: #2709 requires this block to sit ABOVE "
                    "the work gate — the nights that need a build are the nights that need "
                    "no prune — so moving the launch below them would stop it firing at "
                    "all — and both legs reach the live index only through SQLite's own "
                    "file lock, with the embed leg additionally behind the per-directory "
                    "lock the build holds, so the exposure is contention, not corruption."),
            )
            print(f"  side copy BUILD DETACHED  {name}: this build projects to "
                  f"{projection['projected_s']:,.0f} s from {projection['basis_print']}, over "
                  f"this route's {SCHEDULED_BUILD_BUDGET_S} s budget, so the build is "
                  f"started in its own session as pid {spawn['pid']} (log "
                  f"{spawn['log_path']}) and this run goes on with the night: no service "
                  f"stopped, exit code unmoved, no person needed")
            return out
        if projection is None:
            out["projection_unmeasured"] = (
                "no live-vector count was measured, so the fresh build could not be "
                "priced; it was started as before")
        # Under budget: the in-process build, unchanged in behaviour and still fenced — the
        # claim names this process and is released below whatever the route answers.
        claimed = claim_rebuild_inflight(name)
        out["sentinel"] = claimed
        print(f"  side copy BUILD     {window['reason']}; building {name} (about 36 "
              f"minutes, no service stopped, exit code unmoved)")
    # `build_launched` means "this run asked the route to build", so it is set before
    # the call. `route_rc` is the route's own exit code, recorded and dropped: the route
    # turns a `SideCopyRefused` into its own `refused:` line on stderr and exit 2, so the
    # code is how a refusal reaches here — and clause 3 is why none of it may move this
    # run's exit code.
    out["build_launched"] = True
    try:
        rc = run_side_copy_route(name, swap=False, dry_run=False, as_json=False)
    except Exception as e:  # noqa: BLE001 — a bonus build must not red the nightly
        out["failed"] = f"{type(e).__name__}: {e}"
        print(f"  side copy build FAILED   {out['failed']}")
        return out
    finally:
        # Only an IN-PROCESS build has a claim to drop, and it drops it whatever the route
        # answered: the fence means "a build is running in this index directory", and a
        # build that finished, refused, or raised has stopped being one. `claimed is None`
        # is the top-up path and the detached path — the first never wrote a fence, the
        # second's fence names a child that is still running.
        if claimed is not None:
            released = release_rebuild_inflight(name)
            out["sentinel_released"] = released
            print("  side copy sentinel     "
                  + ("dropped" if released["released"]
                     else f"NOT dropped for {name}: {released['because']}"))
    out["route_rc"] = rc
    if rc == 2:
        out["refused"] = ("the side-copy route refused this name (route exit 2); its own "
                          "`refused:` line on stderr carries the reason")
        print(f"  side copy build REFUSED  route exit 2 for {name}: see that route's "
              f"`refused:` line for the reason")
    elif rc != 0:
        out["failed"] = f"the side-copy route exited {rc}"
        print(f"  side copy build FAILED   {out['failed']}")
    elif held:
        # The reused copy is the one now waiting on a terminal, so the hand step names it.
        # `built` is recorded only for a fresh build that actually verified: on a refused
        # or failed run the name it would carry is not on disk.
        out["hand_step"] = HAND_SWAP_COMMAND.format(name=name)
        print(f"  side copy {name} topped up: no new name was minted. The swap is the "
              f"hand step: {out['hand_step']}")
    else:
        out["built"] = name
    return out


def scheduled_side_copy_swap(build_block: dict, vec0: dict | None) -> dict:
    """Take the SWAP from the nightly run itself when the index is running out of room.

    #3978, Alan's 2026-11-08 ruling on #3119: the vec0 side-copy swap may run unattended
    from the scheduled maintenance path. This is that one caller, and it is the ONLY
    relaxation of #2458's terminal rail — an in-process function call, not a flag.
    `run_side_copy_route` still refuses a command-line `--swap` on a non-terminal stdin
    before it renames or stops anything, and there is no option, environment variable or
    marker file that reaches this function: the only way in is the nightly `main()` that
    measured the occupancy a few lines above and built the copy a few minutes earlier.

    Four conditions, and the block records which one it reached:

      * stdin is not a terminal. The hand invocation is `--rebuild-side-copy NAME --swap`,
        and a person at a keyboard must not get an unattended daemon restart from the
        plain script — the same property #3460's build skip keys on.
      * the run's own measured `vec0` occupancy is strictly below `SWAP_OCCUPANCY_CEILING`.
        An UNMEASURED vec0 is not a low one (#844's same reasoning), so a measurement gap
        swaps nothing.
      * this invocation built or topped up a copy — `built` or `reused` in `build_block`.
        That is #3954's cycle-bound pick: the EARLIER-dated held copy when the disk holds
        one, tonight's fresh name otherwise. The swap takes exactly that copy and never a
        name read off the directory, which is what keeps "the copy that same invocation
        made" true when a held copy and a fresh one are both present.
      * the copy re-verifies here, through the route's own `verify_side_copy` — the same
        measurement a hand swap makes, and a real one on this path: a 36-minute build's
        floor was measured before the live index grew by the ~900-1100 vectors a night the
        watcher writes while it runs.

    A failed post-check restores the backup (`auto_restore=True`), because on this path
    nobody is watching to carry out the recipe the hand path prints. `regression.lock` is
    held across the whole stop/rename/start sequence by `swap_side_copy` itself, which is
    what CLAUDE.md asks of anything that restarts the qmd daemon; the nightly inherits it,
    it does not reimplement it (#3978 clause 5). The block's `failed` is what turns the
    run red through `_exit_code`: a swap that had to be undone stopped the serving path for
    nothing and left the capacity still owed.
    """
    occ = (vec0 or {}).get("occupancy")
    out: dict = {"threshold": SWAP_OCCUPANCY_CEILING, "occupancy": occ,
                 "attempted": False, "swapped": False}
    if _stdin_is_interactive():
        out["skipped"] = ("stdin is an interactive terminal: a person gets the swap by "
                          "asking for it with `--swap`, not by running the plain script")
        print(f"  side copy SWAP      skipped — {out['skipped']}")
        return out
    if occ is None:
        out["skipped"] = ("vec0 occupancy was not measured, and an unmeasured index is "
                          "not a low one")
        print(f"  side copy SWAP      skipped — {out['skipped']}")
        return out
    if occ >= SWAP_OCCUPANCY_CEILING:
        out["skipped"] = (f"occupancy {occ} is at or above the "
                          f"{SWAP_OCCUPANCY_CEILING} swap ceiling: the index has room, "
                          f"so the serving path is not stopped")
        print(f"  side copy SWAP      skipped — {out['skipped']}")
        return out
    name = build_block.get("built") or build_block.get("reused")
    if not name:
        out["skipped"] = ("this run built or topped up no side copy, so it holds no "
                          "verification made in this process to swap on")
        print(f"  side copy SWAP      skipped — {out['skipped']}")
        return out
    out["name"] = name
    out["attempted"] = True
    print(f"  side copy SWAP      {name}: occupancy {occ} is below the "
          f"{SWAP_OCCUPANCY_CEILING} ceiling, so this run takes the swap itself — "
          f"re-verifies the copy, then stops {WATCHER_SERVICE} and {SERVICE} for seconds "
          f"under regression.lock, and puts the backup back if the check after it fails")
    try:
        measured = verify_side_copy(name)
    except SideCopyRefused as e:
        out["failed"] = f"the copy this run made could not be verified: {e}"
        print(f"  side copy SWAP      REFUSED  {out['failed']}")
        return out
    if not measured["verification"]["passed"]:
        out["failed"] = ("the copy this run made failed re-verification: "
                         + "; ".join(measured["verification"]["failed"]))
        print(f"  side copy SWAP      REFUSED  {out['failed']}")
        return out
    try:
        swap = swap_side_copy(name, measured["verification"], auto_restore=True)
    except SideCopyRefused as e:
        out["failed"] = str(e)
        print(f"  side copy SWAP      REFUSED  {out['failed']}")
        return out
    except Exception as e:  # noqa: BLE001 — a night's swap must not take the report with it
        out["failed"] = f"{type(e).__name__}: {e}"
        print(f"  side copy SWAP      FAILED  {out['failed']}")
        return out
    out["restored"] = bool(swap.get("restored"))
    out["swapped"] = bool(swap.get("swapped")) and not out["restored"]
    out["retrieval_ok"] = bool(swap.get("retrieval_ok"))
    out["retrieval_hits"] = swap.get("retrieval_hits")
    out["backup"] = swap.get("backup")
    out["backup_retention"] = swap.get("backup_retention")
    out["actions"] = list(swap.get("actions") or []) + list(swap.get("restore_actions") or [])
    if out["retrieval_ok"]:
        print(f"  side copy SWAP      swapped {name} in: daemon healthy and retrieval "
              f"answers ({swap.get('retrieval_hits')} hits); the index it replaced is at "
              f"{swap.get('backup')}")
        print(f"                    to revert: {swap.get('revert')}")
        dropped = (out.get("backup_retention") or {}).get("dropped") or []
        if dropped:
            print(f"                    older backups dropped: {', '.join(dropped)}")
    else:
        out["failed"] = (
            f"the check after the swap failed (daemon_healthy "
            f"{swap.get('daemon_healthy')}, retrieval hits "
            f"{swap.get('retrieval_hits')})"
            + ("; the backup was restored, so the pre-swap index is serving again"
               if out["restored"] else
               "; the backup was NOT restored"
               + (f" ({swap['restore_failed']})" if swap.get("restore_failed") else "")
               + f": {swap.get('to_undo')}"))
        print(f"  side copy SWAP      FAILED  {out['failed']}")
    return out


def _write_report(report: dict, started: datetime) -> Path:
    """Land the dated JSON report, on every run that did something or nothing.

    It used to be written only when a prune or an embed actually ran, which is a
    handful of nights a month — enough that a reader looking for the nightly
    drift verdict mostly found no file at all. The config comparison is only
    worth running nightly if its answer is on disk nightly.
    """
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORT_DIR / f"{REPORT_PREFIX}{started:%Y-%m-%d}.json"
    out.write_text(json.dumps(report, indent=2))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="qmd index maintenance (#380)")
    ap.add_argument("--dry-run", action="store_true", help="report only, change nothing")
    ap.add_argument("--force", action="store_true", help="prune regardless of triggers")
    ap.add_argument("--json", action="store_true", help="emit JSON only")
    ap.add_argument("--rebuild-side-copy", metavar="NAME",
                    help="by hand only: build and fully embed a side index NAME, verify "
                         "it, and stop (see the #1992 section); never touches the live index")
    ap.add_argument("--swap", action="store_true",
                    help="with --rebuild-side-copy: swap the side copy in once its "
                         "verification passed in this same invocation")
    args = ap.parse_args()
    if args.swap and args.rebuild_side_copy is None:
        ap.error("--swap needs --rebuild-side-copy NAME: a swap is only allowed after "
                 "that side copy verified in the same invocation")
    if args.rebuild_side_copy is not None:      # an empty name is refused, not ignored
        # A separate route, handed off before any nightly logic runs and before the
        # dry-run early exit below, which would print the nightly dry-run line.
        return run_side_copy_route(args.rebuild_side_copy, swap=args.swap,
                                   dry_run=args.dry_run, as_json=args.json)

    started = run_started()
    report: dict = {"ran_at": started.isoformat(), "actions": []}

    before = inspect_index()
    report["before"] = before
    # #1598: the pile beside the live index, measured on every run that reports. The
    # 4,863,918,080 B of 2026-09-27 was invisible to this job's verdict because
    # `index_bytes` is main+wal+shm of the live index and no key existed for the
    # rest, so every run re-derived nobody's number and #844 could close with #855's
    # retention clause unexecuted. An empty pile records a 0 rather than omitting
    # the key: "measured nothing" has to be distinguishable from "did not look".
    stray = stray_files()
    report["stray"] = stray["files"]
    report["stray_bytes"] = stray["bytes"]
    retention = plan_stray_retention()
    retention["dry_run"] = bool(args.dry_run)
    # Acting, not dry-run: `--dry-run` shares the early-exit branch below precisely
    # because it changes nothing, and here that promise has teeth.
    #
    # The leg is entered for a released CONFIG as well as for a planned file (#2723). The
    # gate used to be `retention["planned"]` alone, which is every path the sweep can reach
    # in the index directory — and `rebuild-20261005`'s ruling covers only
    # `~/.config/qmd/rebuild-20261005.yml`, because the swap renamed that name's database
    # into the live index. Gated on `planned`, a release with nothing but a config left
    # would have been reported in `release.configs` every night and executed by no run,
    # which is the exact failure this item exists to end, re-created inside its own fix.
    if not args.dry_run and (retention["planned"]
                             or retention.get("release", {}).get("configs")):
        apply_stray_retention(retention)
    if stray["files"]:
        # Four different reasons a file survives, counted apart: a reader this run
        # measured on a series candidate (`held`), a person's keep-list (#2420), a
        # non-series file a live process has open right now (#2481), and a stray that
        # was never in the series and has no measured reader. Summing them into one
        # "held" figure is how a ruling and a measurement become indistinguishable in
        # the morning's report — and how running infrastructure reads as an abandoned
        # backup, which is the specific conflation #2481 took out of the last one.
        # The keep-list files come off the fourth count only: they are series members
        # held in `held_for_person` by name, and the live bucket holds none of them.
        kl_files = len(retention.get("keep_list", {}).get("files", []))
        live_files = len(retention.get("live_side_indexes", []))
        report["actions"].append(
            f"stray files: {len(stray['files'])} file(s), "
            f"{stray['bytes'] / 1e9:.2f} GB beside the live index; kept newest "
            f"{', '.join(retention['kept']) or '—'}; deleted "
            f"{len(retention['deleted'])} ({retention['deleted_bytes'] / 1e9:.2f} GB), "
            f"{len(retention['planned'])} planned on an acting run, "
            f"{len(retention['held'])} .bak held on measured evidence + "
            f"{len(retention.get('keep_list', {}).get('held', []))} .bak held by the "
            f"keep-list + {live_files} live side-index file(s) with a measured open "
            f"handle + {len(retention['held_for_person']) - kl_files} outside the "
            f"series")
    report["stray_retention"] = retention
    pend = pending_embeddings()
    report["pending_embeddings"] = pend
    # Read the two collection definitions fresh, from the module-level paths, so
    # a caller (or a test) that moves those moves this check with them.
    report["config_drift"] = config_drift(TEMPLATE_CONFIG, LIVE_CONFIG)
    # #2180, read the same way and for the reason right above: drift compares the
    # two files with each other, so it prints "template and live collections agree"
    # about a config in which one collection's root contains every other vault
    # collection's. Containment within one file is a separate measurement, and
    # report-only for the same reason drift is — narrowing a live collection changes
    # what the daemon retrieves and costs a re-index, which is a person's decision
    # and not this job's (#844:141-142).
    report["collection_overlap"] = collection_overlap(INDEX, LIVE_CONFIG)

    need_prune = args.force or (
        before.get("orphan_ratio", 0) >= ORPHAN_RATIO_TRIGGER
        and before.get("vectors_orphaned", 0) >= ORPHAN_ABS_TRIGGER
    )
    # A dead env var is worse than no env var: QMD_VEC_BACKEND is set in
    # QMD_ENV and qmd 2.8.3 reads it nowhere (it appears in no dist/*.js).
    # Left in place deliberately — removing it is a separate change — but do
    # not add tuning here expecting it to take effect.
    need_embed = pend > 0
    # The pending number is per configured model, so it is not a count of new
    # documents — see EMBED_PENDING_MAX_RATIO. Read fresh, from the same module
    # global the drift check reads, so a caller that moves LIVE_CONFIG moves this.
    guard = embed_backfill_guard(pend, before.get("documents"),
                                 configured_embed_model(LIVE_CONFIG))
    report["embed_guard"] = guard
    if need_embed and guard["tripped"]:
        need_embed = False
        report["model_change_suspected"] = {
            "pending_embeddings": guard["pending_embeddings"],
            "denominator": guard["denominator"],
            "denominator_value": guard["denominator_value"],
            "ratio": guard["ratio"],
            "threshold_fraction": guard["threshold_fraction"],
            "max_pending": guard["max_pending"],
            "configured_embed_model": guard["configured_embed_model"],
            "why": ("pending is counted per configured model, so a number this "
                    "large means `models: embed` names a model the index's "
                    "existing vectors were not built with — not that new "
                    "documents are waiting. An interrupted same-dimension "
                    "re-embed leaves two models' vectors in one `vectors_vec` "
                    "table, which has no model column and only catches a "
                    "dimension change."),
            "what_to_do": ("confirm the model switch was deliberate, then run "
                           "`qmd embed` by hand against ~/.cache/qmd/index.sqlite "
                           "(or rebuild a side copy and swap, as the 2026-09-21 "
                           "switch did); this job will not do it unattended."),
        }
        report["actions"].append(
            f"embed SKIPPED — model_change_suspected: pending "
            f"{guard['pending_embeddings']:,} exceeds "
            f"{guard['threshold_fraction']:.0%} of "
            f"{guard['denominator']}: {guard['denominator_value']:,} "
            f"(max {guard['max_pending']:,}); configured embed model "
            f"{guard['configured_embed_model']}")
    report["need_prune"], report["need_embed"] = need_prune, need_embed
    # Reported, never acted on: see VEC0_REBUILD_RULED_OUT. #1897 added the second
    # half of "reported": a fired verdict now also carries what is owed, to whom,
    # and on what numbers, and it moves the exit code through `_exit_code`.
    report["need_capacity"] = capacity_verdict(before.get("vec0"))
    # The green half of the same measurement (#3072): reported, never acted on, and
    # never read by `_exit_code` — the point is notice, not a second red night. It is
    # set on every run like `need_capacity` (#1598's rule: a key that appears only when
    # it fires is indistinguishable from a check that did not run), and the one summary
    # line below is driven off this key, so the dated JSON and the printed line cannot
    # disagree with each other.
    report["capacity_approaching"] = capacity_approaching(before.get("vec0"))
    report["vec0_rebuild"] = VEC0_REBUILD_RULED_OUT
    if report["need_capacity"]:
        report["capacity_owed_to_a_person"] = capacity_owed(
            before.get("vec0"), before.get("footprint"))

    # #3460: the scheduled BUILD, ABOVE the work gate for #2709's exact reason. On the
    # nights this was filed `need_prune` and `need_embed` were both False, so a build
    # placed in the mutating section below would have skipped precisely the nightly it
    # was meant to serve. It is keyed off the same key that drives the `capacity
    # APPROACHING` line, so the dated JSON and the printed line cannot disagree about
    # which nights are build nights; and like `capacity_owed_to_a_person` beside it, the
    # block is present on the runs whose decision is live rather than on every run — a
    # dry run records no decision because it makes none.
    if report["capacity_approaching"] and not args.dry_run:
        # #4540: the bound prices a fresh build off the vector count THIS run measured —
        # the same figure that lands in its report as `before.vectors_live` — so the
        # projection in the block and the report's own measurement cannot disagree.
        # #4654: on an over-budget fresh night this is where a build leaves the process and
        # goes into its own session, so what runs AFTER this line — the WAL reset below, and
        # the prune/embed legs if the work gate opens them — can now overlap a build reading
        # and copying the same live index. That placement is a decision, not an accident of
        # line order, and the reason is #2709's own: this block sits above the work gate
        # precisely because the nights that need a build are the nights the gate keeps shut,
        # so moving the launch below the mutating legs would make it never fire. The rest of
        # the sentence is why the overlap is contention rather than corruption, and it is
        # repeated verbatim into the block's `detached.concurrency` so the dated report
        # carries the reasoning and not only the pid.
        # `hashes_pending` is read HERE, before the build is decided, because it is the driver
        # of what a fresh build costs (#4957) and the build's own `update` leg only prints it
        # once the copy exists — too late to price the decision that precedes it. It is read
        # from the same live index this run already read for `vectors_live`, and a None here is
        # what routes the price to the labelled live-vector fallback.
        report["side_copy_build"] = scheduled_side_copy_build(
            started, before.get("vectors_live"),
            hashes_pending=pending_hash_count())
        # #3978 (Alan's ruling on #3119): the same run then takes the SWAP for the copy it
        # just made, when its own measured occupancy is below the ceiling. ABOVE the work
        # gate for #2709's reason — the nights that need a swap are exactly the nights that
        # need no prune and no embed — and BELOW the build block because it swaps the copy
        # that block says it built or topped up, never one it found on its own. Present
        # beside the build block on every such night, decision or no decision, so a reader
        # never has to tell "skipped" from "this version had no swap".
        report["side_copy_swap"] = scheduled_side_copy_swap(
            report["side_copy_build"], before.get("vec0"))

    # #2709: the WAL reset, ABOVE the work gate rather than inside it. On the 2026-10-14
    # run `need_prune` and `need_embed` were both False, so a checkpoint placed in the
    # mutating section below would have skipped precisely the night this was filed about.
    # The daemon is not stopped and no TTY is needed, which is the whole point: `--swap`
    # already had a checkpoint and was reachable by neither.
    #
    # It deliberately adds no `actions` line. That list is the record of the subprocess
    # commands run against the index (`cleanup rc=...`, `embed rc=...`) and is asserted
    # element-for-element by the stray-retention nodes; the reset's evidence is the
    # structured `wal_checkpoint` block, which is what clause 3 asks for and what stays
    # auditable after the window closes.
    if not args.dry_run:
        report["wal_checkpoint"] = checkpoint_live_wal()

    if args.dry_run or not (need_prune or need_embed):
        if args.dry_run:
            report["actions"].append("dry-run")
        elif not guard["tripped"] and not report["need_capacity"] \
                and not report["actions"]:
            # A refused guard already recorded its own reason; "nothing to do"
            # would contradict the line above it in the same report. Same reasoning
            # now covers #1598: a run that freed a 1.25 GB stale backup from the
            # index directory did something, whatever the index itself needed.
            # And #1897: a fired capacity verdict is work owed, even though the
            # action is a person's — the job's own list of commands stays empty,
            # it is not a run with nothing to do.
            report["actions"].append("none — nothing to do")
        # Doing nothing is not evidence that retrieval is up, so this branch
        # measured it too: it used to `return 0` without ever calling
        # `daemon_healthy()`, whose only call sat in the mutating section's
        # `finally`, and the exit line's `True` default turned that absence into a
        # pass. A daemon that died on a quiet night was a green nightly run (#958).
        # One curl, NOOP_HEALTH_RETRIES tries, no lock, no stop, no restart: a
        # daemon found unhealthy on a no-work day is reported and exited on, and
        # the decision to restart it stays with the branch that touched the index.
        #
        # A reset that fired on a no-work night still gets its after-reading: the
        # before/after pair is the evidence, and #2709 was filed because the two
        # footprints in the report were the same bytes with no action between them.
        if report.get("wal_checkpoint", {}).get("attempted"):
            report["after"] = inspect_index()
        report["daemon_healthy"] = daemon_healthy(retries=NOOP_HEALTH_RETRIES)
        # --dry-run promises to change nothing, so it only prints. Everything
        # else that runs leaves a report, drift included, whether or not it
        # needed the index. A probe changes nothing either, which is why `--dry-run`
        # shares this branch instead of getting its own health semantics.
        if not args.dry_run:
            _write_report(report, started)
        _emit(report, args.json)
        return _exit_code(report)

    # ---- Mutating section. The daemon stays up throughout (see the contract). ----
    try:
        if need_prune:
            t = time.time()
            rc, out = _sh(["/usr/bin/node", str(QMD_CLI), "cleanup"], 5400, env=QMD_ENV)
            report["actions"].append(
                f"cleanup rc={rc} in {time.time()-t:.0f}s :: {out.strip().splitlines()[-1] if out.strip() else ''}"
            )
            report["cleanup_ok"] = rc == 0
        if need_embed:
            t = time.time()
            rc, out = _sh(["/usr/bin/node", str(QMD_CLI), "embed"], 5400, env=QMD_ENV)
            # Its own sentence rides in the report, the way the cleanup line beside
            # it already carries one (#1545). That sentence — "Another embed process
            # is already running. Skipping." — is the only thing that ever says the
            # rc 0 was not an embed, and throwing it away is what let the 2026-09-26
            # run write `embed_ok: true` for a subprocess that embedded nothing.
            report["actions"].append(
                f"embed rc={rc} in {time.time()-t:.0f}s :: {_last_line(out)}"
            )
            report["embed_ok"] = embed_did_work(rc, out)
    finally:
        healthy = daemon_healthy()
        if not healthy:
            # Not something this run did to it -- but leaving retrieval down is
            # the one outcome worse than a bloated index, whoever caused it.
            rc, _ = supervisor("restart")
            report["actions"].append(f"daemon unhealthy -> restart rc={rc}")
            healthy = daemon_healthy()
        report["daemon_healthy"] = healthy

    # Measured after the actions, and in a unit this report could not carry
    # before (#1545): `inspect_index()` has no pending key, so `after` could not
    # show the number the run was launched to move.
    report["after"] = inspect_index()
    report["after"]["pending_embeddings"] = pending_after_action()
    if need_embed:
        identical = snapshots_identical(before, report["after"])
        # Indexed, not defaulted: `need_embed` is what put the branch above in
        # this run, so a missing key is a bug to crash on, not a False to report.
        embed_ok = report["embed_ok"]
        residual = report["after"]["pending_embeddings"]
        # An identical pair on an embed run is the unfalsifiable reading — it is
        # indistinguishable from "there was nothing to do" — so it never gets to
        # stand without a verdict beside it, whoever caused it.
        if identical or not embed_ok:
            reasons = []
            if identical:
                reasons.append("the after snapshot is the same measurement as the "
                               "before snapshot")
            if not embed_ok:
                reasons.append("the embed subprocess did not report work done (its "
                               "own sentence is in `actions`)")
            report["embed_did_not_land"] = {
                "after_equals_before": identical,
                "embed_ok": embed_ok,
                "residual_pending_embeddings": residual,
                "because": reasons,
                "what_it_means": ("an embed was asked for and nothing this run "
                                  "measured moved. The usual cause is the embed "
                                  "lock: the qmd watcher holds "
                                  "~/.cache/qmd/.qmd-embed.lock most of the day "
                                  "and embeds the pending documents on its own "
                                  "cycle, so the subprocess this run spawned "
                                  "skipped. That is a no-work skip, not an "
                                  "embedding the report may claim."),
            }
    # One clock expression on both sides of the minus: `datetime.now()` here against an
    # offset-bearing `started` is a TypeError on every acting run (#3665).
    report["elapsed_s"] = round((run_started() - started).total_seconds(), 1)

    _write_report(report, started)

    _emit(report, args.json)
    # Indexed, not `.get(..., True)`: the `finally` above always sets the key, and
    # both exits now read a measured boolean, so a missing measurement crashes
    # instead of passing. `_exit_code` adds #1897's second condition — a run that
    # pruned or embedded and still finds vec0 mostly dead slots owes the rebuild
    # too, and must not report health while it does.
    return _exit_code(report)


def _emit(r: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(r, indent=2))
        return
    b, a = r.get("before", {}), r.get("after")
    mb = lambda n: f"{(n or 0)/1e6:.0f} MB"  # noqa: E731
    print("qmd index maintenance")
    print(f"  index size        {mb(b.get('index_bytes'))}"
          + (f"  →  {mb(a.get('index_bytes'))}" if a else ""))
    print(f"  vectors total     {b.get('vectors_total', 0):,}"
          + (f"  →  {a.get('vectors_total', 0):,}" if a else ""))
    print(f"  orphaned          {b.get('vectors_orphaned', 0):,} "
          f"({100*b.get('orphan_ratio', 0):.1f}%)"
          + (f"  →  {a.get('vectors_orphaned', 0):,}" if a else ""))
    fp = b.get("footprint")
    if fp:
        print(f"                    main {mb(fp['main'])} + wal {mb(fp['wal'])}"
              f" + shm {mb(fp['shm'])}")
    # Printed even at zero (#1598): the pile was invisible precisely because the
    # only size this run said out loud was the live index's, and a field that
    # appears only when something is wrong is indistinguishable from a check that
    # did not run.
    sr = r.get("stray_retention") or {}
    if sr:
        # The released names go out on this line, not only in the JSON (#2723): a
        # `--dry-run` is read by the person who decides whether to run it for real, and
        # "N planned" does not tell them that one of the N is a 506 MB database a ruling
        # named. `blocked` is said too, because the state that needs a second look is a
        # delete that was decided and could not be carried out.
        rel = sr.get("release") or {}
        said = ""
        if rel.get("released"):
            said += (f"; released {', '.join(x['name'] for x in rel['released'])} "
                     f"(of {rel.get('entries', 0)} rulings from "
                     + ", ".join(sorted({x["source"] for x in rel["released"]})) + ")")
        if rel.get("blocked"):
            said += (f"; {len(rel['blocked'])} of them held by #2481 ["
                     + ", ".join(x["name"] for x in rel["blocked"]) + "]")
        print(f"  stray files       {len(r.get('stray', []))} file(s), "
              f"{mb(r.get('stray_bytes'))} beside the live index; "
              f"kept {', '.join(sr.get('kept', [])) or '—'}; deleted "
              f"{len(sr.get('deleted', []))}, {len(sr.get('planned', []))} planned, "
              f"{len(sr.get('held', []))} held"
              + (f", {len(sr['keep_list'].get('held', []))} by keep-list"
                 f" of {sr['keep_list'].get('entries', 0)} entries"
                 if sr.get("keep_list") else "")
              + said
              + (f"; {sr['skipped']}" if sr.get("skipped") else ""))
    v = b.get("vec0") or {}
    if v.get("occupancy") is not None:
        print(f"  vec0 occupancy    {100*v['occupancy']:.1f} %  "
              f"({v['live_rows']:,} live of {v['allocated_slots']:,} slots, "
              f"{v['dead_mib']:,.0f} MiB dead)"
              f"   capacity verdict {r.get('need_capacity')}")
    elif v.get("error"):
        print(f"  vec0 occupancy    not measured: {v['error']}")
    if r.get("capacity_approaching"):
        # The lead-time line (#3072). The measurement line above says what the index
        # looks like and `capacity OWED` below says what is already overdue; this is the
        # state in front of both, green and exit 0, named early enough that the hand
        # rebuild can be scheduled rather than discovered by a red exit. Read off the
        # report key, so it prints exactly when the dated JSON says it should. Wording is
        # load-bearing: it carries neither the `capacity OWED` literal nor the uppercase
        # `BY HAND` of the fired run's instruction, because those two lines are counted
        # by name and this is a different state.
        print(f"  capacity APPROACHING  {100*v['occupancy']:.1f} % occupancy, "
              f"{v['dead_mib']:,.0f} MiB dead — a side-copy rebuild is due "
              f"before the red trigger at "
              f"{100*CAPACITY_OCCUPANCY_TRIGGER:.0f}% occupancy fires. This run builds "
              f"the copy itself (about 36 minutes, stops no service), and since #3978 it "
              f"swaps it in too when occupancy is below "
              f"{100*SWAP_OCCUPANCY_CEILING:.0f}% — the `side_copy_swap` block says what it "
              f"decided, and a night it did not swap is still owed by hand from a terminal: "
              f"build with `--rebuild-side-copy <name>`, then swap that copy in with `--swap`")
    owed = r.get("capacity_owed_to_a_person")
    if owed:
        # Its own line, and the run's exit status (#1897). The `capacity verdict
        # True` suffix above is a measurement; this is the part a person can act
        # on — who owes the fix, on what numbers, and the fact that it is theirs
        # and BY HAND. A fired verdict that only printed the suffix is how the
        # condition rode six green nightly runs to 2026-09-30 without an owner.
        print(f"  capacity OWED     {owed['owed_to']}: "
              f"{100*owed['occupancy']:.1f} % occupancy, "
              f"{owed['dead_mib']:,.0f} MiB dead, footprint "
              + (f"{owed['footprint_bytes']:,} B"
                 if owed.get("footprint_bytes") is not None else "not measured"))
        print(f"                    {owed['what_to_do']}")
    # Both figures, on one line (#1545): the pre-run count alone is the number
    # the job decided on, and a reader comparing two nightly reports cannot tell
    # a cleared backlog from a skipped embed without what it became.
    pend_after = (a or {}).get("pending_embeddings")
    print(f"  pending embeds    {r.get('pending_embeddings')}"
          + (f"  →  {pend_after}" if pend_after is not None else ""))
    g = r.get("embed_guard")
    if g:
        # The denominator has to be printed with the number: pending counts
        # distinct hashes and `documents` counts rows, and a ratio whose base is
        # unnamed cannot be audited afterwards from the run's own output.
        print(f"  embed cap         {g['threshold_fraction']:.0%} of "
              f"{g['denominator']}: {g['denominator_value']:,} "
              f"= max {g['max_pending']:,}"
              + (f"  → REFUSED (model_change_suspected); configured embed model "
                 f"{g['configured_embed_model']}" if g["tripped"] else ""))
    print(f"  prune needed      {r.get('need_prune')}   embed needed {r.get('need_embed')}")
    ndl = r.get("embed_did_not_land")
    if ndl:
        # The pair of index reads above can look identical and mean two opposite
        # things; this line is which one it means, with the count still owed (#1545).
        print(f"  embed             did not land — {ndl['residual_pending_embeddings']} "
              f"embeds still pending"
              + (" after the run, and after equals before"
                 if ndl["after_equals_before"] else "")
              + ("" if ndl["embed_ok"] else "; the embed subprocess reported no work done"))
    cd = r.get("config_drift")
    if cd:
        if cd.get("note"):
            print(f"  qmd config        not compared: {cd['note']}")
        elif cd.get("drift_count"):
            print(f"  qmd config drift  {cd['drift_count']} collection difference(s)")
            resync_rows: list[dict] = []
            narrow_rows: list[dict] = []
            pin_rows: list[dict] = []
            for d in cd["drift"]:
                # Read the row's own field: a `pattern` row carries
                # template_pattern/live_pattern, and printing `template_path`
                # for it would print None twice for a difference the operator
                # can now actually fix.
                tv, lv = _drift_pair(d)
                # Name the pair, because since #3158 two pairs are reported here
                # and a row reading `subliminal [pattern] template=... live=...`
                # would accuse the TRACKED template of a difference that is in
                # the eval pin's copy — the remedy for which is the opposite one.
                other = "pin" if d.get("pair") == "pin/live" else "template"
                print(f"    · {d['collection']} [{d['kind']}] "
                      f"{other}={tv} live={lv}")
                if d.get("recommend") == RECOMMEND_RETAKE_PIN:
                    pin_rows.append(d)
                elif d.get("recommend") == RECOMMEND_NARROW:
                    narrow_rows.append(d)
                else:
                    resync_rows.append(d)
            if resync_rows:
                # The documented re-sync, under the rows whose truth really is the
                # daemon's file. It used to print for ANY nonzero drift, which for
                # a row the template narrowed on purpose printed the command that
                # reverts the ruling (#2750) — so it now prints only when some row
                # asks for it, and a run whose only drift is a ruled pattern shows
                # no `cp` to run at all.
                print(f"    re-sync ({cd.get('resync_direction')}):")
                print(f"      {cd.get('resync_command')}")
            for d in narrow_rows:
                for line in _narrow_remedy_lines(d):
                    print(line)
            if pin_rows:
                # Deliberately NOT the re-sync above: copying the template onto
                # anything cannot fix a pin copy, and the file that has to change
                # is generated from the live one (#3158). Naming the command that
                # WOULD reconcile it is the difference between a row an operator
                # closes and a row they leave because the advice was wrong.
                print(f"    pin config ({cd.get('retake_pin_direction')}):")
                print(f"      {cd.get('retake_pin_command')}")
        else:
            print("  qmd config        template and live collections agree")
            # The third file, named even when it agrees: a check that shows its
            # face only when it is red cannot be told apart from one that never
            # ran, the reasoning #1598 and #2180 already applied twice in this
            # report — and this is the file whose absence from the compared set
            # let 27 days of drift read as `in_sync: true` (#3158).
            if cd.get("pin_comparable"):
                print(f"  qmd pin config     agrees with live ({cd.get('pin')})")
            elif cd.get("pin_note"):
                print(f"  qmd pin config     not compared: {cd['pin_note']}")
    # Printed on every run that measured it, agreement or no agreement (#2180): the
    # sentence above is what the finding hid behind, so the two belong on one screen.
    # A run with nothing to report still prints the row — a line that appears only
    # when something is wrong cannot be told apart from a check that never ran, the
    # reasoning #1598 already applied to strays.
    co = r.get("collection_overlap")
    if co:
        if co.get("note"):
            print(f"  collection overlap  not measured: {co['note']}")
        if co["pairs"]:
            by_cont: dict[str, list[str]] = {}
            for p in co["pairs"]:
                by_cont.setdefault(p["containing"], []).append(p["contained"])
            print(f"  collection overlap  {co['overlap_count']} containment pair(s):")
            for name in sorted(by_cont):
                print(f"                    {name} contains {', '.join(by_cont[name])}")
            for name, shared in co["by_containing"].items():
                print(f"                    {name}: {shared:,} of its active docs"
                      f" shared with a collection nested inside it")
        else:
            print("  collection overlap  0 containment pairs — no collection root"
                  " holds another")
        if co.get("documents") is not None:
            print(f"  duplicate rows      {co['documents']:,} active docs / "
                  f"{co['distinct_hashes']:,} hashes = {co['redundant_rows']:,}"
                  f" redundant (ratio {co['duplication_ratio']})")
        for err in co.get("errors", []):
            print(f"                    not measured: {err}")
    for act in r["actions"]:
        print(f"    · {act}")
    if "daemon_healthy" in r:
        print(f"  daemon healthy    {r['daemon_healthy']}")
    if "elapsed_s" in r:
        print(f"  elapsed           {r['elapsed_s']}s")


if __name__ == "__main__":
    raise SystemExit(main())
