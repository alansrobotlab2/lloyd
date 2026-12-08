#!/usr/bin/env python3
"""Groundskeeper Retention Sweep

Bounds the unbounded-growth stores — the two from the 2026-06-11
architecture review (Tier 3.1), the autonomy stores added in June, and
the transcript scratch home from backlog #566:

1. ~/lloyd-data/_pipeline/tasks/ — background-bash task logs, never evicted
   by the harness. DELETE entries older than TASK_LOG_MAX_AGE_DAYS.
2. ~/lloyd-data/sessions/*.json — session transcripts. GZIP (never delete —
   nightly trajectory extraction has long since processed them, and the
   .gz keeps them recoverable) sessions whose `last_active` is older than
   SESSION_ARCHIVE_AGE_DAYS. Live consumers all glob *.json, so archived
   sessions intentionally drop out of session lists and session_recall.
3. ~/lloyd-data/_pipeline/tmp/ — raw YouTube transcript scratch, the one
   directory skills/youtube-transcript and skills/youtube-content name as
   TRANSCRIPT_DIR (backlog #566). DELETE files older than
   TRANSCRIPT_MAX_AGE_DAYS. Deleting is safe here specifically because
   every video note records transcript_path + transcript_md5: the note is
   the durable artifact, the scratch file only has to survive long enough
   to be re-read, and a missing input stays detectable. Before this store
   existed nothing bounded it — and the sessions that skipped the named
   directory wrote into /tmp, where systemd-tmpfiles-clean.timer reaps
   them on a clock nobody in Lloyd controls.

7. ~/lloyd-data/sessions/*.tool-results/ — the tool-result spill dirs the harness
   writes BESIDE the transcripts (app/harness/tool_result_spill.py names them
   `<session_id>.tool-results`, and rung 2's `*.json` glob cannot see them).
   DELETE a directory whose NEWEST inner file is older than
   SPILL_MAX_AGE_DAYS, unless the session that owns it is still inside its own
   archive window — the point of spilling is that the model re-reads the file
   via Read, so a still-open session's spill is not garbage.

8. ~/lloyd-data/workers.db table `runs` — the queue's own run history, appended by
   `WorkQueue.record_run` and pruned by nothing until now: `DELETE FROM runs` appeared
   in no commit in this repository's history (#1018). DELETE rows whose `completed_at`
   is older than WORKER_RUN_MAX_AGE_DAYS. The db is reached through `WORKERS_DB`, which
   is `workers.queue.configured_db_path()` — the queue's own resolution, imported rather
   than restated, because a second rule here would prune a file the queue never writes to
   and report success. No VACUUM: a DELETE frees pages for the next INSERT to reuse, which
   bounds the file, and VACUUM takes an exclusive lock on a WAL database the live pool is
   writing. A database the pool will not release inside the bounded busy wait is reported
   `SKIPPED (database locked …)` and exits 0, never a traceback: a weekly sweep that
   fails because the queue was busy reads as "the store is fine" to everything downstream.

9. ~/lloyd-data/workers.db table `queue` — the queue's items themselves (#1466, the
   horizon #1018 left open). DELETE rows in a TERMINAL state (`completed`, `poisoned`,
   `quarantined`) whose `completed_at` (or `enqueued_at`, for a terminal row that
   carries none) is older than QUEUE_MAX_AGE_DAYS — 30, the same horizon as `runs`,
   so an item and the run rows that name it (`runs.queue_id`) leave together. A live
   state (`queued`, `claimed`, `running`) is never touched, whatever its age: those are
   work in flight or waiting, and the pool and the maintenance sweep own them. Same
   database, same busy wait, same `SKIPPED` form, no VACUUM.

10. ~/lloyd-data/_pipeline/groundskeeper-queue.json + groundskeeper-writes.jsonl — the
    groundskeeper survey's queue and its write ledger. Both were written only through
    `scripts/groundskeeper/queue_io.py`, which `201901b4` (#1012) deleted together with
    the survey and the weekly summary, and task #36 is archived — so nothing in the tree
    opens either file to write it and nothing reads them either. Measured on 2026-09-27,
    when this store was added: the queue was 3,128,444 bytes of 8,000 items whose
    `generated_at` is 2026-09-23T02:41:48, the last record in
    the ledger names a writer that no longer exists, and `scripts/backup/backup-graph.sh`
    copies `_pipeline` wholesale, so the pair rides into every backup. DELETE each file
    past GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS — 30, the same mtime window the other file
    stores use, so a survey revived later cannot have a queue it just built pruned under
    it. Aged by mtime, like task logs and transcript scratch: mtime is the only age a
    file with no writer left can have, and the window is uniform so the pair leaves on the
    same clock as the stores around it.

11. ~/lloyd-work/<round_id>/ — the self-mod loop's round worktree homes, the store
    outside the data root (#1644, from #1037's ruling). `worktree.remove()` rmtree's a
    round's directory at close, but a round the gate refused or a human aborted keeps it,
    and `worktree.prune_orphans` runs `git worktree prune` plus a listing — it never
    removes a directory. Reclaim a round's directory WORKTREE_DIR_MAX_AGE_DAYS (7) after
    that round's NEWEST event in `promotions.jsonl`, and never while `git worktree list`
    names a path under it or while `current.json` names the round: an in-flight round is
    never a candidate whatever its age. A directory with no ledger row at all is never
    deleted either — its age is unknowable, and a test scratch dir (`SM_TEST`, `SM_T`) is
    indistinguishable from a round whose row was lost — and its count is reported as its
    own named number, never folded into the reclaimed count or hidden behind a `0`.

11b. The same directory's NON-round entries (#2099) — the gate's candidate copies and a
    session's ad-hoc `cp -a` of the tree, which is what was actually consuming the store:
    18,287 of the 18,320 MiB at triage, the three 6 GiB ones with no `.git` entry at all so
    `git worktree prune` cannot reach them either, against 33 MiB under `SM_*/`. The round
    rule above reached none of it: any name not starting `SM_` was counted `not a round id`
    and kept with NO window, which is translucent rather than bounded. Reclaim one
    SCRATCH_DIR_MAX_AGE_DAYS (7) after the entry's own mtime — the only age an entry with no
    ledger row has — and never while `git worktree list` names a path at or under it or
    while `current.json` names it: both rails are now asked of EVERY name, which they were
    not before, because the prefix test short-circuited ahead of them and the live box's one
    registered worktree, `base1961`, was itself being reported as `0 registered`. A scratch
    window keyed on names (`cand-*`, `review-*`, `check-*`) was rejected: no code creates the
    three measured dirs, so no list enumerates the next spelling. The kept count is its own
    bucket (`N scratch <7d`), the reclaimed total says on the line which window sent each
    directory, and an `SM_`-prefixed dir with no ledger row stays under clause 3 forever —
    including `rehearse.py:133`'s `<round_id>-drill` homes, whose fate is a ruling, not this
    window.

12. refs/heads/automod/<round_id> — the round branches, 226 of them at triage against
    82 at filing. DELETE a branch BRANCH_MAX_AGE_DAYS (30) after the round settled, and
    only when `git merge-base --is-ancestor <tip> main` holds: that is the state that
    says the work is in the tree, and it is what makes an irreversible delete
    forensic-safe. A tip that is not reachable from main is a refused or aborted round
    whose branch is the ONLY record of what it attempted, so it is held and NEVER
    deleted: that is settled, not an open question, and no age makes a sole record
    deletable. BRANCH_UNREACHABLE_HOLD_DAYS (90) is a reporting threshold, not a
    deletion horizon — past it the tip is counted and printed, nothing more. The delete
    question reopens only on a measurement: more than 1000 unreachable tips, or a
    `.git` above 500 MB that an unreachable-branch pin is holding open. The held count
    on the report line is the series to watch for the first of those.

13. ~/.local/state/lloyd-automod/promotions.jsonl — the promotion ledger: the loop's own
    append-only audit trail, 33,113,707 bytes / 28,678 rows in the copy the vault committed
    at vault commit `4bc93177` (`git show 4bc93177:backlog/data/promotions.jsonl`), and
    growing 1,992,001 bytes a day on the 7-day mean of that copy's own rows — both figures
    re-derived from those committed bytes by `tests/test_retention_sweep.py` rather than
    typed. The commit and not a file, because #2050 owed 5 retired the rolling working-tree
    copy at `backlog/data/promotions.jsonl`: refreshing it re-commits the whole 33,113,707-byte
    ledger into the vault's history every time, on a repository with no LFS and no remote to
    put it on, and this store's own window rewrites the ledger that copy was cut from — so the
    copy could not stay true even while it was being paid for. #2054 re-aimed every reader at
    the commit, which is the dated extract: history is the thing that cannot be rewritten
    under a reader's feet. `board_health` and the two rungs above
    read it whole on every pass, and nothing had taken a row out of it until #1975 gave it a
    window and #2043 set its value. ARCHIVE OUT — never fold in place, never delete: a row
    older than LEDGER_ARCHIVE_AGE_DAYS (14 days: 14 x 1,992,001 = 27,888,014 bytes of live
    file, 41.6% of the `state.py` decode-cache ceiling, and inside the ±20% band the cold
    cycle's ledger budget is calibrated on) leaves the live file for
    `promotions-archive-<YYYYMM>.jsonl.gz` beside it, bucketed by the month of the row's OWN
    age and copied byte-for-byte, so the archive holds the rows and not a summary of them.
    Two rules are what keep the two rungs above intact while the file shrinks: each round's
    NEWEST row is never archived, because `_settle_times` takes a max and a round with no
    live row is a round both rungs count `no ledger row` and therefore never delete —
    bounding this store would otherwise unbound stores 11 and 12. #2043's 14 is what makes
    that first rule load-bearing rather than a courtesy: a round's rows go archivable a
    fortnight before the 30-day branch horizon asks this ledger when the round settled, so
    the keep, and not the window, is what keeps stores 11 and 12 bounded. And the rewrite
    happens only on a PROOF, `board_health()` run over the live file
    and over the new file as a copy beside it, refusing to write if any key of the two
    payloads differs — except the two `draft` arm counts named by
    `LEDGER_NEUTRALITY_TOLERATED_KEYS`, the #3650 ruling: `triaged_ids` reads only the file
    it is handed, so an open `draft` item whose only `backlog_triage` row ages past the
    window moves `draft.triaged` → `draft.pool` while the board's contents are unchanged,
    and holding the whole store unbounded on that flip is what refused every fold from
    #3612 onward. Every other key, `.draft.total` included, still refuses.
    Rewrite is temp-file + `os.replace` with every line appended since
    the read grafted back verbatim and `st_size` re-checked before the rename, because
    `state.append_event` appends and fsyncs under no lock and an unconditional rename
    would rename a live audit row out of existence.

15. ~/lloyd-data/voice/turns.jsonl — the per-spoken-turn latency rows #2273 started
    keeping: one row per spoken reply, appended by the LiveKit worker through
    `app.voice_turns.append_turn`, read whole by `scripts/maintenance/voice_turn_trend.py`
    on every run. ARCHIVE OUT into `turns-archive-<YYYYMM>.jsonl.gz` past the row's own
    stamp (`epoch`, else `at` — never mtime, which on an append-only file is the age of
    the newest turn), byte-for-byte and by store 14's routine, at
    VOICE_TURNS_MAX_AGE_DAYS (90, NOT this file's uniform 30: the reader withholds a
    verdict below 30 rows per population and the store fills at ~0.6 rows a day, so a
    30-day window would bound it below the population it exists to measure). The path is
    imported from `app.voice_turns`, the writer's own module, so the bound cannot drift
    off the file. Undated lines (a write killed mid-append is exactly that) are kept and
    counted apart. The file itself is never removed and never created.

16. $TMPDIR/pytest-of-<user>/pytest-<N>/ — the basetemp roots the test suite leaves in
    /tmp, the only store here bounded on a COUNT and not on an age (#2418). /tmp on this
    box is a tmpfs with a FIXED inode budget (1,048,576) independent of its size, so it
    runs out of inodes while `df -h` reads healthy, and it has run out twice with the
    production tree as the casualty (2026-09-22, 2026-09-29 — the header of
    `agent-services/guardian/tmpwatch.py`, and `tests/conftest.py`'s refusal to run the
    suite in the live tree). #1010's closure measured 500,487 inodes across 27 stale runs
    at 100% inode use.
    `tmpwatch` is the alarm and says so in its own body ("never a deleter"), naming
    `/tmp/pytest-of-$USER/pytest-N` as the thing to look at — this rung is the actor that
    alarm has been pointing at with nothing behind it.

    Bounded on directory count because count is what the pressure is: measured
    2026-10-08T15:45Z the root held 65 dirs and 131,618 inodes (12.6% of /tmp's budget, in
    a filesystem reading 16% used), of which FOUR dirs held 129,314 inodes
    (98.2% of the store — 44,690 / 38,415 / 35,726 / 10,483, all of them low-numbered and
    therefore old — the four were numbered 356/783/844/895 while the newest dirs in the
    root at that minute were 1549/1550/1551, so not one of the fat ones was an in-flight
    run), while the newest three dirs held 1 inode each. An age window over a
    store whose every entry is younger than the previous sweep is no bound at all, and the
    item's own history is the same surface at 80%, 66%/367 dirs and 16%/49 dirs in three
    days. Keep the newest PYTEST_TMP_MAX_DIRS (16) and the tail
    that holds the fat dirs is what goes first, because pytest numbers these directories
    upward from the highest it finds, so the LOWEST number is the oldest run and the
    newest run's directory is never a candidate whatever the bound.

    16 is the count that keeps the worst case well clear of the budget, computed from the
    incident's own arithmetic: #1010 measured 500,487 inodes over 27 runs, 18,537 a run,
    and 16 x 18,537 = 296,592 = 28.3% of the 1,048,576-inode tmpfs — where 27 runs at
    that density is the 100% that deleted the tree. It is also far above the number of
    suites that can be in flight at once here (one per pytest session, xdist workers share
    their session's root), which is what makes "the newest is never collected" a live-run
    guarantee rather than a consolation.

    What is collected is a finished run's failure evidence, and nothing else:
    `pytest.ini:9` sets `tmp_path_retention_policy = failed`, so a passing run leaves its
    numbered dir essentially empty (the 1-inode dirs above) and only a run with failures
    keeps anything inside it. Deleting the oldest 16-plus dirs therefore throws away
    evidence from runs that have already been reported on, rebuildable by re-running the
    test, and touches no in-flight run. Nothing is archived: these are scratch inputs to
    a finished process, and the two tree-deleting incidents are the reason the box needs
    headroom more than a forty-suite-old tmp_path needs keeping.

    Only a direct child of the root named `pytest-<digits>` and actually a directory is
    ever a candidate: `pytest-current` is pytest's own symlink to the newest run, and
    anything else a stray name is not this store's. Those entries are counted apart on
    the report line, never folded into the collected count and never hidden behind a 0.
    The root's own name is built the way pytest builds it (`tempfile.gettempdir()` plus
    `getpass.getuser()`, `_pytest/tmpdir.py`'s `get_user()`), because a store bounded at a
    path the writer does not write is a bound that reports a number and changes nothing.

17. ~/lloyd-data/eval/tool-quality/ — the dated `YYYY-MM-DD.json` measurement files
    `app/tool_quality.py` writes, and the only entry here this sweep REPORTS and does not
    bound (#2472): the line carries its file count, its oldest dated file and its total
    bytes, and deletes nothing under that directory in either mode, `--apply` included.
    The reason is not caution about the data, it is that the delete transition already has
    an owner — `prune_store()` inside that module's own `sweep()`, under its own
    `RETENTION_DAYS`, unlinks only its own dated names. A second deleter would age the same
    rows under two rules, and when a row left early nothing would say which of the two did
    it. The directory is absent on a box whose writer has never run, and that prints
    `0 files` rather than raising: a store with no measurements is not a store that leaked.

18. ~/lloyd-data/_pipeline/vault-derived/facts-quarantine-<YYYYMMDD>T<HHMMSS>Z/ — the fact
    tree's quarantine siblings (#2443's owed entry 3, ruled 2026-10-11, built by #2559). Two
    writers MOVE a whole superseded `facts/` tree here and nothing bounded either of them:
    `scripts/memory/kg_rebuild.py:910-912` on a rebuild that swaps the tree (and drops a
    `kg-quarantine-<same tag>.sqlite` beside it), and
    `scripts/memory/quarantine_general_facts.py:87,:172-183` when its `--apply` relocates the
    #2303 `general` residue. The one directory the box had, `facts-quarantine-20260923T070837Z`,
    held 2,763,896 bytes across 2,683 files by `_bytes_under`'s own measure (`du` rounds it to
    7.5 MiB on this filesystem's 4 KiB blocks) and had been growing since 2026-09-22. DELETE a
    run directory past FACTS_QUARANTINE_MAX_AGE_DAYS (30, the same horizon every other
    delete/archive store here takes, and 3.3x the longest tail of the two writers' actual
    output, so it bounds accumulation and not either writer's useful history).

    AGE IS READ FROM THE RUN TAG IN THE NAME, not the mtime, with the directory's own mtime
    used only for a bare `facts-quarantine-` name — the one name that has no tag because it is
    not a run — and a name whose tag cannot be parsed HELD and counted apart rather than aged
    on a guess (`held, never deleted: <name> (…)`). The reason is store 4's rule with its
    argument reversed: there the mtime is the newest content because the directory only ever
    grows, here a quarantine is written once by a rename and then never opened again, so its
    mtime is only the age of the day somebody last touched the inode — a restore off a backup,
    or a `cp -a` out and back, rewrites it while the tag cannot move without renaming the
    quarantine. The rule therefore ages a quarantine only on an instant its own name states.
    The glob is `facts-quarantine-*`, which is what makes the live `facts/` tree it sits beside
    untouchable here rather than protected by a check, and what leaves the sqlite sibling and
    its `-wal`/`-shm` matched by no rule and left in place. Symlinks are skipped and never
    followed (store 7's rule). The root is the vault-derived directory — the PARENT of the
    facts root the two movers write into, the same `app.paths` value — so this sweep and the
    movers name one directory; it is NOT derived by a `.parent` of a constant, because the
    mover's root is overridable by `$LLOYD_FACTS_ROOT` and a `.parent` of the default would be
    a directory that exists only in this file. An absent root prints `no vault-derived root`
    rather than being created: 'nothing has ever been quarantined' and 'a quarantine exists
    and the window holds it' are different facts, and a `mkdir` would collapse them.

19. `~/lloyd-data/workers.db` table `pause_journal` — every take and lift of the
    persisted operator hold, two append-only rows per hold (#2615). The current-state
    watermark row cannot carry this history: its PRIMARY KEY is (source, key), so a
    flip can only overwrite the last one, and three fleet holds on 2026-10-11..12 left
    no count, no actor and no per-hold duration anywhere on disk — the only surviving
    evidence was a 95.6-minute hole in the hourly claim histogram (02Z 25 claims, 03Z
    none, 04Z 16), which is how a halt that long was ever learned about at all.
    DELETE rows past PAUSE_JOURNAL_MAX_AGE_DAYS (30, the horizon every other delete
    store here takes) on the row's own ISO `at` stamp, and NEVER on the file mtime:
    `workers.db` is one live database whose mtime is the newest write by any of its
    seven tables, so an mtime window would keep every row forever while printing a
    reassuring count — store 12's rule, one layer down. Printed ELEVENTH, directly
    under the other two `workers.db` lines it shares a file and a horizon with, and
    numbered nineteenth here because this list's numbers are its own order, not the
    print order. The horizon can cut a hold in half, because a take is always older
    than its own lift: past day 31 the take goes first and leaves the lift joined to
    nothing, which is a hold this window no longer counts and is what a horizon means.
    The pairing is not repaired — inventing a take row to balance a count is the
    fabrication this store was added to make impossible.

20. `~/lloyd-data/logs/services/flash-next-canary-toolcalls-<arm>.jsonl` — the per-arm
    tool-call captures the canary fold's decision leg writes (#3188). One file per arm
    LABEL, so the store's file count grows with the number of distinct labels an operator
    has ever typed as much as with the number of arms: `capture` appends a row per prompt,
    `report` appends one row per comparison, and nothing in the fold ever removes either.
    DELETE a capture file past CANARY_TOOLCALLS_MAX_AGE_DAYS (14) on its own mtime — the
    instant that arm's last row landed, which is the only age a whole-file delete has here,
    because the delete removes an arm's recording and not a row of it. Fourteen, not the
    30 the other delete stores take and not the ceiling store's 90: a capture is only ever
    read by the `report` of an arm inside the SAME window (pairing across windows is
    refused by `same_prompt_pairs`, the #2683 law applied to windows), so its useful life
    is a window plus the operator's read of it, and 14 is the shortest window in this file
    — the promotions ledger's (#2043). The glob is `flash-next-canary-toolcalls-*`, which
    is what makes the prose canary's own `flash-next-canary.jsonl` beside it matched by no
    rule here; symlinks are skipped and never followed, store 7's rule; an absent directory
    is reported and NEVER created (#2354: the probe's `append_rows` owns the mkdir).

21. ~/lloyd-data/session-cwd/<session_id>/ — the per-session Bash start directories
    `app/session_cwd.py` mints (#3209), numbered twenty-first here because this list's
    numbers are its own order and this one PRINTS LAST (the 23rd store line). Every session
    mint in the tree lays one through `stamp_new_session`, and it is the directory
    `agent_mcp/builtin_bash.py::_start_cwd` starts a call in when the call names no `cwd`,
    so it is written by the majority of tool calls in the system. Measured 2026-10-23:
    11,004 directories, 233–724 minted a day, the oldest still standing from 2026-09-30,
    holding EIGHT files between them. The harm is the COUNT and not the bytes: the
    guardian's `vaultwatch.measure()` (agent-services/guardian/vaultwatch.py:186-215, run
    by `DataWatch.tick()` from `guardian.py:1984` every `TICK_SECONDS = 5.0`) walks this
    tree recursively and `session-cwd` is in neither `skip_top` nor `CACHE_DIRS`, so the
    guardian already pays 0.141 s (measured over the 11,004) every 5 seconds for a tree
    holding 16 KiB, and that walk grows linearly forever. DELETE an entry when the
    session's live transcript `sessions/<name>.json` does NOT exist and the directory's OWN
    mtime is older than SESSION_CWD_MAX_AGE_DAYS (7d — store 11b/18's scratch window,
    because this is the same object: a per-run scratch outside the archive's reach whose
    count is the pressure. A grace, not an archive window: the window that decides a
    session is over is the session archive's own 90/30/7, and this one only has to cover a
    transcript that is momentarily absent — a mint that laid its scratch and died before
    stamping, or a rotation in flight). A directory whose `sessions/<name>.json` still
    exists is NEVER reclaimed, however old the directory is: the transcript is what makes
    the directory resolvable, and `session_cwd._usable` re-lays a missing one on the next
    Bash call anyway, so reclaiming under a live session buys no bound and costs that
    session a `mkdir`. A session whose transcript has been GZIPPED is ALREADY
    unresolvable: `session_cwd.read` opens only `(sessions_dir / f"{safe_name(id)}.json")`
    (app/session_cwd.py:204 and :260) and never a `.json.gz`, so `resolved_for` returns
    None for it today and its Bash inherits the server's cwd — ageing a scratch dir once
    its `.json` is gone is therefore behaviour-preserving, which is the answer #2099's
    non-round-scratch rule had to give once already. THE ROOT IS NEVER REMOVED, only
    entries: `_usable` recreates one session's scratch only while `SCRATCH_ROOT` itself
    still stands (app/session_cwd.py:119-138, whose docstring names this very case — "a
    retention sweep that pruned one session's scratch (recover it)"), so an entry-only
    prune recovers and a root delete would leave every later Bash call inheriting the
    server's cwd with nothing on disk to say why. Symlinks are held and never followed
    (store 7's rule), a non-directory entry is held and counted apart because this store
    is directories, and an absent root is reported and NEVER created (#2354).

22. `tempfile.gettempdir()/<name>/` — the scratch an action turn names in Bash (#3379),
    numbered twenty-second here because this list's numbers are its own order and this one
    PRINTS LAST (the 24th store line). Store 16 bounds one family of names in `/tmp` —
    pytest's numbered basetemps under `pytest-of-<user>/`. A top-level directory created by
    someone typing `mkdir -p /tmp/repro-3153` belongs to no writer in this repository, so no
    age rule anywhere reached it, and five items (#3107, #3237, #3348, #3361, #3373) each
    closed `done` having deleted nothing: each ended on an owed line reading `human-only:
    /tmp/<one name>`. Measured at triage 2026-10-26: 220,043 inodes in `repro-3153`, 122,753
    in `pin3363`, 4,202 in `lloyd-ceiling-planted-tree` — 80% of the 428,454 inodes the tmpfs
    was holding, in three directories nobody owns. DELETE a top-level ENTRY whose mtime is
    older than TMP_SCRATCH_MAX_AGE_DAYS (3d) and which is not among the newest
    TMP_SCRATCH_KEEP_DIRS (16) entries, provided it is a real directory owned by the uid
    running the sweep, is not another store's root and contains none, and no live process
    names it: the liveness check walks `/proc/[0-9]*/cwd` and `/proc/[0-9]*/fd` with
    `os.readlink`, which reads the LINK and never the target, so nothing is followed and
    nothing is opened. THREE rails are load-bearing and each answers a hazard the others
    cannot. THE CLOCK IS mtime ALONE: `/tmp` is mounted with neither `noatime` nor `relatime`,
    and the inode total this line reports is produced by `_count_inodes`, which lists every
    directory it walks and so refreshes their atime — an atime condition would be refuted by
    the reporting wrapped around it, which is also why `systemd-tmpfiles`' 10d rule took none
    of the three orphans when it ran 2026-10-25T18:09 (the item's clause 6: `/tmp` residue is
    never closable by OS cleanup). THE WINDOW IS 3d AND NOT 7d: a tmpfs corpus is bounded by
    uptime (`tmpwatch.py:227-230`, "a reboot clears it to zero") and this box's measured
    uptime was 6 d 11 h, so a 7-day window could never have fired. NO NAME LIST ANYWHERE: the
    corpus is an open set — anything a turn may type after `mkdir -p ` — and a hand-kept
    allowlist cannot close an open set, which is the ruling
    `tests/test_guardian_tmpwatch.py:289` enforces against this tree growing a `KNOWN_GOOD`.
    DIRECTORIES ONLY, and that is a protection rather than a limitation: `/proc` reports an
    open SOCKET as `socket:[NNN]`, which resolves under no directory, so the supervisor's
    held `/tmp/agent-supervisor.sock` and `/tmp/agent-supervisord.pid`
    (`agent-services/supervisor/supervisord.conf:2,6`) are safe because they are not
    directories, not because anything watched them. THE ROOT IS NEVER A CANDIDATE, only its
    entries; entries owned by another uid are not counted and not touched; a symlink is held
    and never followed (store 7's rule); and an entry that IS another store's root — store
    16's `pytest-of-<user>` is the one today — is held by PATH IDENTITY, because deleting the
    parent of a count-bounded store unbounds it (store 13's reason for keeping a round's
    newest ledger row). A dry run prints the candidate count and the inode total and unlinks
    nothing; `--apply` is the only route to `shutil.rmtree` (#3379).

23. `~/lloyd-data/_pipeline/memory-graph/semantic-*-<YYYY-MM-DD>.jsonl` — the dated
    recording families the weekly semantic entity-resolution job writes (#3499), numbered
    twenty-third here because this list's numbers are its own order and this one PRINTS LAST
    (the 25th store line). Three families, each named with its date shape:
    `semantic-entity-candidates-`, `semantic-entity-judgments-` and `semantic-proposals-`.
    The candidates file is the growth: 7.2 MB on 2026-09-23, 13.5 MB by 2026-10-21 across the
    weekly runs, ~55-60 MB a month, in a directory nothing in `scripts/groundskeeper/` ever
    named before this store. DELETE a dated file past MEMORY_GRAPH_MAX_AGE_DAYS on its own
    mtime — the instant the job finished writing it, the only age a whole-file delete has —
    and leave one inside the horizon. Two things this store deliberately does NOT age. The
    five live names (MEMORY_GRAPH_HELD_NAMES): the cumulative record #1410 was filed over the
    loss of, the symlink standing on it, the seen ledger and the two verdict caches, each held
    by NAME however old its mtime and each named on the line. And the .bak rotation of
    `semantic-verdicts-pairs.jsonl`, which its own writer already caps at five
    (`compact_verdict_cache(..., keep=5)`); two owners for one rotation is a bug. THE FLOOR IS
    A COUNT, NOT THE WINDOW: stale `semantic-proposals-<date>.jsonl` files with a byte in them
    are deleted oldest-first down to MEMORY_GRAPH_PROPOSALS_KEEP (2), because
    `accumulated_record_lost` (`scripts/memory/semantic-entity-resolution.py:1114-1130`)
    globs those same files to prove the accumulated record is reproducible, and a bare 30-day
    window would leave that guard one witness the moment the weekly job skips two runs —
    silently disarming the check that exists because a wipe once went unnoticed. An absent
    directory prints `no memory-graph store yet` and is never created: the resolution job owns
    that mkdir, exactly as store 20's probe owns its capture directory (#3499).

Stores 11, 12 and 13 are the three the loop leaves behind, and 13 is the one the other two
read. None of the three is under `DATA_ROOT`, and store 12 is not even on the filesystem:
it is the live repo's refs. That is the hazard the production-checkout guard exists for —
a round's worktree shares those refs, so `git branch -D` run from inside a gate would
delete production branches. `automod_rung_refusal()` therefore refuses all three loop
rungs — the ledger included, which rewrites no ref but rewrites the loop's own audit file,
and a tree that is not the live checkout has no business deciding to compress it — unless
the tree this script was loaded from IS the production checkout (`app.data_root`'s own
two predicates for that, not a restatement), and `--apply` exits
NOT_PRODUCTION_EXIT (2) naming the tree it resolved, in the manner of the
`.lloyd-data-root` refusal above. A dry run still exits 0 from any tree, because it
deletes nothing and the root it reports is the point of running it (#1415).

Age signal: sessions are aged by the `last_active` field in the JSON
(mtime lies — any reprocessing touches the file); task logs and transcript
scratch by mtime (a transcript is written once and only ever read back); a
spill directory by the newest mtime inside it, because a spill dir is created
on the session's first oversized tool result and then only ever has files
added to it — its own mtime is the age of the OLDEST spill in it.

Which root: every store above sits under `DATA_ROOT`, resolved by the one copy
of `app.paths`' three rules (`app/data_root.py`, stdlib-only so this file can
import it with no venv): `$LLOYD_DATA`, else `<passwd home>/lloyd-data` for the
production checkout — and only while that root carries `.lloyd-data-root`, since
without the marker the sweep refuses and exits 2 rather than fall back — else
`<tree>/.lloyd-data` for any other checkout. So a sandbox's or a round's
`--apply` reaches only that tree's own data (#1415). The run prints the root it
resolved, in dry run and in `--apply` alike, above the numbers it describes. Two rungs
write outside the data root at a path a knob points at a copy: bounding the activity logs
in the vault's `autonomy/*.md`, which `LLOYD_VAULT_ROOT` points at a copy, and archiving
the promotion ledger, which `LLOYD_AUTOMOD_STATE` points at a copy — the same shape as
`scripts/automod/state.py`'s own resolution, so a round's or a sandbox's `--apply` can
only ever reach its own ledger. The bound is two rules,
not one — the last `ACTIVITY_LOG_MAX_ENTRIES` entry bullets are kept and every other
non-blank line under the heading is removed, because a line the entry cap does not
count is a line the cap could never remove (#845).

Deliberately NOT a store: ~/lloyd-data/_pipeline/trajectories — the mined trajectory
corpus, `scripts/memory/conversation_relations.py`'s TRAJECTORY_DIR. No rung here opens
it, and that exclusion is a ruling rather than an omission (#1674, recorded on the board
2026-09-28 and nowhere in the tree until this paragraph). It is the corpus the live
conversation-relations floors are measured against, and `tests/test_conversation_relations.py`
requires at least 5 day-files, at least 200 raw co-access pairs and at least 100 aggregate
pairs out of these very files. So an mtime window here would bound a store that a green
suite cannot see: `test_the_bare_invocation_deletes_the_pair_it_resolves` plants its
untouched-`_pipeline` decoy as a SIBLING of this directory, and nothing planted inside it,
so a store naming the corpus would sweep it and report a line every test still liked.
And unlike every store above, it cannot be rebuilt after the fact. Mining reads session
transcripts, and store 2 gzips those out of the `*.json` globs the extractors use — the
2026-09-22 deletion took `_pipeline/trajectories` and the 09-11..09-22 mining window with
it, which is why that test now calls an absent corpus "a fact about the machine".
Nor is there pressure to bound it: measured 2026-09-28 the corpus is 7 day-files, 31 MB,
about 4.4 MB a day, sitting at 2,374 raw and 225 aggregate pairs against the same floors.
When it does need bounding, the discipline is pair-preserving compaction inside the corpus
— merging day-files so the co-access pairs survive — and never an mtime archive: the corpus
is daily-grained, so any window short of its span breaks the 5-file volume gate in days,
long before the pair floors bind. `tests/test_retention_sweep.py` is what keeps this
paragraph from rotting into a comment: it runs the shipped script over a corpus planted
inside the data root, and it refuses any store path this module resolves that lands on or
under the directory.

Also deliberately NOT a store: ~/lloyd-data/eval/baselines/ — every baseline an eval run
produced since the runtime data root moved (`architecture/measurement.md`'s description
of it), the directory `app.paths.EVAL_BASELINES_DIR` names and the runners write into.
Two eval directories ARE bounded here — `eval/tool-quality/` (store 17) and
`eval/measurements/injection-canary/` — and that adjacency is the whole reason this
paragraph exists rather than a line in a board item: a widening pass that sees `eval/`
named twice concludes the third one is covered too, which is #3987's "easy to misread as
coverage". Nothing here matches a path under it, and that is a ruling rather than an
omission — #3908 declined an arm, #3917, #4023 and #4249 each re-asked, and owed-check
ruled prose on 2026-11-17. The basis is a measurement: 54 MB (55,315,971 bytes) / 216
entries, 213 files, measured 2026-11-17; the same two commands six days later read
59,441,308 bytes / 236 entries, 233 files — 4 MB and 20 files in six days, on a data
filesystem at 46% used with 54% free. And nobody else bounds it either:
`agent-services/guardian/datawatch.py:88` watches `eval/baselines` REPO-relative —
`RUNTIME_NAMES`, applied to the CHECKOUT tree, so the directory it means is that
tree's own `eval/baselines`: ten entries there, tracked only through `.gitignore`'s two
carve-outs, and nothing to do with this one. The only thing transferable from that watcher
is why it watches ("measurement records the harness reviews commit as evidence (#600)", its
own line at :312). So the readers of this one are
the analysis scripts that need the history present — `scripts/eval_trend_stats.py`'s
`load_window` globs `nightly-*.json` in it to draw the trend — and there is no second
owner to defer a delete to, which is the opposite of store 17's situation. The revisit
trigger is pressure, not age: a row becomes owed once the store passes 1 GB, or once the
data filesystem drops below 10% free; neither is close, and until one trips the route for
bytes worth keeping is a copy, not a delete — put them under `~/obsidian/backlog/data/`
and commit them there, which is what #3916's fixture-run witness and #4118's archived
k-sweep artifact did (vault `1d704b60d`, `b252cb515`, `631713718`). When the trigger does
fire, the first arm is a report-only row in store 17's shape — count it, print it, delete
nothing in either mode — and never a deleter, because a baseline is the evidence an
already-published trend was drawn from and an age window would drop the oldest nights
first, which are exactly the baseline a "did this regress?" comparison needs.
`tests/test_retention_sweep.py` keeps this paragraph honest the same way it keeps the one
above honest: it runs the shipped script over a planted `eval/baselines/` and refuses any
store path this module resolves that lands on or under it.

Also deliberately NOT a store, and REPORTED rather than held silently: $LLOYD_DATA/eval-out/
and the numeric $LLOYD_DATA/eval/<id>/ run dirs — the observation-compression corpora and
every trial the eval harness has run since. Unlike `eval/baselines/` above, this class was
never declined and then held: it was named by nothing. `git grep -n "eval-out" -- scripts/`
returns nothing at base 034799c7 and `git log -S'eval-out'` has exactly one commit,
`2efe09c8` (#4508, the note that published the corpus) — no row, no rail and no report-only
line ever covered it, so the table below read as a complete inventory of the data root while
over 4 GB of it went uncounted. Measured 2026-11-30 by this census over the production data
root, and re-read identically by `find -type f`: `eval-out/` 14 files / 1,261,709,474 bytes,
of which `observation-compression-corpus.yaml` is 1,245,716,690 and the 200-row corpus beside
it 11,646,966; and 22 numeric run dirs holding 161,253 files / 3,260,290,208 bytes, the
digits rule keeping `eval/1456-seeding/` (9 files / 458,019 bytes) out of that total, which is
the rule's first real work on this box. The largest run dir is `eval/3076/` at 49 files /
2,178,875,740 bytes, whose `idx/arm.sqlite` (1,091,276,800) and `idx/control.sqlite`
(1,080,836,096) are the side
indices `tests/test_eval_corpus_guard.py`'s `TRIAL_DIR` opens read-only in
`test_the_3076_side_index_ab_artifacts_record_what_the_note_claims`. The other reader is
`tests/test_observation_compression_eval.py`, whose
`test_the_note_header_names_every_row_id_with_its_corpus_path_and_size` publishes both
corpus sizes above from those paths — but builds its own corpus in a tmp dir, so what it
pins is the note's figures rather than the bytes on disk, which is weaker than "pins the
file" and is stated here as the weaker thing it is. Held at any age, and REPORT ONLY: the
census counts the class and deletes nothing in either mode, because these are eval evidence
a published note cites by size, an age window would drop the largest arm first, and there is
no rebuild path for a corpus the extractor that wrote it no longer runs. Pressure is not the
argument either — `df` puts this filesystem at 47% used with 2.0 T free, and the 1 GB revisit
trigger above belongs to `eval/baselines/`, which measures 73,318,485 bytes, 7% of that
bound — so this census is not a step toward a deleter, and the route for bytes worth dropping
stays the one above: a copy under `~/obsidian/backlog/data/`, never a delete here. `tests/`
holds both halves: a planted `eval-out/` file and a planted `eval/9999/idx/arm.sqlite` must
survive the shipped `--apply` byte-identical beside decoy stores the sweep DOES own, and no
module-level path this script resolves may land on or under either class — the same rail as
above, pinned to these two shapes rather than to all of `eval/` because `eval/baselines/`,
`eval/tool-quality/` (store 17) and `eval/measurements/` already have their own rulings. One
shape note, because it is a convention and not a taste: the census rides store 17's printed
line as a segment instead of becoming a 34th, because every indented line `main()` prints IS
a store to this file's report selector, and a 34th would force a recount of
`skills/retention-sweep/SKILL.md` and task #79's numbered enumeration for a class this sweep
cannot bound. And #4206's headline, quoted by the item that opened this one, was never a
largest-store claim: `~/lloyd-data/rssc/2026-11/video.mp4` measures 3,480,159,138 bytes,
larger than anything it named, so it was an inventory-completeness claim — which is what
this paragraph is finishing.

The rows below are the stores added after the numbered list above stopped being kept up to
date (4-6, 14 and 24 onwards have no entry there at all); the bounded ones state the constant
that bounds them, and the two report-only stores say so in as many words. `test_the_script_row_names_the_store_and_both_constants` pins the last one:

31. `$LLOYD_DATA/_pipeline/vault-derived/facts-snapshot-<YYYYMMDD>T<HHMMSS>Z/` — the `cp -al`
    undo tree `skills/retag-untagged-facts/SKILL.md` Step 1 takes before it rewrites fact front
    matter, in the SAME root store 18 walks. Deleted only when its run tag puts it past
    `FACTS_SNAPSHOT_MAX_AGE_DAYS = 30` days AND it is outside the newest
    `FACTS_SNAPSHOT_KEEP = 7` snapshots — the conjunction is the whole design, because the
    directory on the box at 2026-11-26 (229 MB on disk / 126 MB apparent over 41,375 `.md`
    files, 40 days old) is both past any horizon and the newest snapshot there is, so a
    horizon-only rule would have deleted a month of pre-existing undo content on the sweep that
    arrived to bound it. 31 is its position in the report, which is what the skill's table and
    task #79's enumeration count.
    `tests/test_retention_sweep.py` pins both halves of the rule, the unparseable-tag hold, and
    that the glob reaches neither `facts/` nor store 18's `facts-quarantine-*`.
32. `$LLOYD_DATA/tmp/` — its ENTRIES only, collected under `--apply` once their newest mtime is
    `DATA_ROOT_TMP_MAX_AGE_HOURS = 24` hours old; the data root and every top-level name in it
    are never candidates, a symlink is held, another uid's entry is not counted, the root is
    never emptied of files in one run (the guardian's emptied-folder trip), and an absent
    root is never created. The same line reports `DATA_ROOT_HELD_NAMES` (`_scratch`, `scratch`,
    `_tmp_reviewprobe`) — REPORT-ONLY by standing ruling, never collected (#4427).
33. `$LLOYD_DATA/_pipeline/run-logs/` — the Step 1 run logs of the data-pipeline skill,
    `PIPELINE_RUN_LOG_GLOB = data-pipeline-run-*`, deleted past
    `PIPELINE_RUN_LOG_MAX_AGE_DAYS = 30` on each file's OWN mtime AND outside the newest
    `PIPELINE_RUN_LOG_KEEP_NEWEST = 14`, which is the arm that bites at ~5 runs/day — the age
    window alone would reach ~150 files. One more path is held at any age: whatever
    `data_pipeline.last_log` names in `AUTONOMY_WATERMARKS_PATH` (`autonomy-watermarks.json`),
    the citation post-flight writes and the next reader follows. It is held BEFORE the keep, so
    it never costs a slot, and the line prints the pointer's state every run — `holds it`,
    `holds nothing`, `no watermark file`. A symlink is counted and never followed, a non-file
    is left alone, and an absent store is reported and never created: the skill's launch block
    owns that mkdir (#4674).
34. `$LLOYD_DATA/_pipeline/vault-derived/kg-quarantine-<YYYYMMDD>T<HHMMSS>Z.sqlite` and its
    `-wal`/`-shm` sidecars — the database `scripts/memory/kg_rebuild.py cmd_swap` renames aside
    to keep the pre-swap graph, in the SAME root stores 18 and 31 walk. Deleted only when its
    name tag puts it past `KG_QUARANTINE_MAX_AGE_DAYS = 30` days AND it is outside the newest
    `KG_QUARANTINE_KEEP = 1` tag-dated database. Age comes from the tag and never from mtime.
    A sidecar has no age of its own: it is unlinked in the SAME action as its database, so none
    outlives it, and a sidecar with no database beside it is HELD rather than aged on a name
    whose file is gone — the reason is on the box, where
    `kg-quarantine-20260923T070837Z.sqlite-shm` carries mtime 2026-11-16, 55 days newer than
    the database it belongs to. A tag shaped right but naming no calendar moment is HELD and
    counted apart, as is a name the glob matches and the name rules do not; symlinks are skipped
    and never followed. The prefix is why the LIVE `kg.sqlite` trio cannot be reached. The arm
    exists before it is needed: the writer is attended and unscheduled (no job or unit names
    `kg_rebuild`; `rebuild-state.json` froze 2026-09-23), the 2026-09-23 swap left 440 KB, and
    the live `kg.sqlite` measured 219,246,592 bytes at 2026-12-01 — so the next swap leaves
    roughly 220 MB in a name that had no pruner (#4767).
35. `$LLOYD_DATA/_pipeline/vault-derived/entity-vectors.prev-<YYYYMMDD>/` — the dated rename of
    the live entity-vector index, same root again. The SAME conjunction: past
    `ENTITY_VECTORS_PREV_MAX_AGE_DAYS = 30` by the `<YYYYMMDD>` name tag AND outside the newest
    `ENTITY_VECTORS_PREV_KEEP = 1`, age from the tag NEVER from mtime, a symlink skipped and
    never followed (a `.prev-` name pointed at the live `entity-vectors/` is the cheap way to
    delete what job #111 exists to rebuild), an untagged or unparseable name HELD and counted
    apart, and a matched name that is not a directory left alone. This glob has NO recurring
    writer: job #111 runs `scripts/memory/build_entity_vectors.py`, which `tmp.replace`s files
    inside `entity-vectors/` and never renames a directory aside, so on this box the keep holds
    the one member (`entity-vectors.prev-20260926/`, 48 MB at 2026-12-01) and the arm reclaims
    nothing — which is why whether it should instead age on the horizon alone is a ruling #4767
    left owed, not a clause this file decides.
36. `$LLOYD_DATA/_pipeline/reflection/*.md` and `$LLOYD_DATA/_pipeline/skills/*.md`, ROOT ONLY —
    the dated reports the reflection and skills passes mint and nothing bounded:
    `<stem>-<YYYY-MM-DD>[-HHMM].md`, `<YYYY-MM-DD>-<kind>.md` and the skills'
    `<name>-<YYYYMMDD>.md`. ARCHIVE-ONLY: past `PIPELINE_REPORT_MAX_AGE_DAYS = 30` days on the
    file's OWN mtime a candidate is written to `<name>.md.gz` beside it and the original is kept,
    so no reader can lose a file to this arm and the archive is a snapshot, never a move. A name
    with no date in it is HELD and counted apart, which is what keeps `INDEX.md` and the
    `lessons.md` scratch out of reach. A name whose stem reaches `-latest` once its trailing date
    (and optional clock) is stripped is HELD too — the pointer AND its §2e dated copies, because
    §2e reads those copies and 169 of the 516 names present are that shape. Every `.jsonl` is
    held as a NON-REPORT whatever its name: store 23 already owns `_pipeline/memory-graph/`'s
    `.jsonl` by DELETE, and the provenance and canary journals name the same way. The skills
    subtrees `candidates/ proposed/ authored/ reviews/ tools/` are not walked at all — the
    candidate rule at :751 and the patch queue own those, and `candidates/` alone holds 6,892 of
    the tree's 6,993 files. The 30-day horizon is the FLOOR the readers set
    (`REPORT_CYCLE_LOOKBACK_DAYS = 7`, `RETIRED_COPY_WINDOW_DAYS = 7`), never the ceiling — the
    ceiling is what §2e's probes still have to be re-run against after the first pruning sweep
    (#4843).
37. `$LLOYD_DATA/vllm-prefix-miss/vllm_prefix_miss_<YYYY-MM-DD>.json` — the daily prefix-cache
    extract `scripts/vllm_prefix_miss_window.py` writes and NOTHING pruned: 69 files / 11,865,078
    B spanning 2026-09-30 to 2026-12-07 with no missing day-name at filing, which is the
    arithmetic proof that no delete has ever run. Deleted only when the ISO date IN ITS NAME puts
    it past `VLLM_PREFIX_MISS_MAX_AGE_DAYS = 90` days AND it sits outside the newest
    `VLLM_PREFIX_MISS_KEEP = 7` extracts — the conjunction again, because a dated extract is the
    sole local copy of a day's reading and at filing every one of the 69 was past 30 days, so a
    horizon alone would have taken 62 on the first applying tick including two days with no
    fixture on main. Age is the name and never mtime (a re-derive that rewrote an old day would
    otherwise buy it immortality), a name the glob matches whose date will not read is HELD in
    its own column and never folded into the deleted count, a symlink is held and never
    followed, the root is never created, and the glob is joined to that one directory so
    `tests/fixtures/` and the data root's own siblings are out of reach by construction. The
    horizon is the window in which a round can still pin a day, not a size judgement: 31 of the
    39 extracts past 30 days had no fixture on main and that set grows by ~1 a day, which is
    why the bound could not be keyed to "fixture absent" (#5006).

Usage:
    retention-sweep.py            # dry run — report only
    retention-sweep.py --apply    # actually delete/gzip
"""

import argparse
import getpass
import gzip
import json
import os
import re
from datetime import datetime, timedelta, timezone
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

# Import `app.data_root` — the stdlib-only half of the resolver — not `app.paths`,
# which drags in the package and needs the project venv this script does not have
# when cron, the weekly autonomy task #79, or an `sh -c` child runs it.
_TREE = Path(__file__).resolve().parents[2]
for _p in (_TREE, _TREE / "app"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
del _p  # a module-level Path left by that loop is a name a test could delete from
try:
    from app.data_root import (DataRootMissing, kg_store_for_root,
                               resolve_data_root_for_tree, vault_root)
except ModuleNotFoundError:
    # `app` is a name a stray `app.py` on the path can shadow, and nothing else in
    # this file imports `app.*`. The second spelling is the same file, and
    # tests/test_retention_sweep.py pins both against the one resolver.
    from data_root import (DataRootMissing, kg_store_for_root,
                           resolve_data_root_for_tree, vault_root)
try:
    # The same module as an OBJECT, for the two predicates the automod rungs'
    # production guard reads. Through the module rather than by name, so a caller
    # that redirects `app.data_root.live_checkout` — as
    # `tests/test_retention_sweep.py::_load` already does for the data-root rules —
    # redirects this guard too. A name imported here would have been a frozen copy
    # of the pre-patch function, and the guard would have been untestable.
    from app import data_root as _DATA_ROOT_MODULE
except ModuleNotFoundError:  # pragma: no cover - same fallback as above
    import data_root as _DATA_ROOT_MODULE
try:
    # Store 15's layout, imported rather than restated: `app.voice_turns` is who owns
    # where the spoken-turn rows live (the worker writes through it), so the file this
    # rung prunes is the file the writer writes, by construction. Restating the path
    # here is how a bounded store turns into an unbounded one — the window would apply
    # to a file nothing opens, and the report line would still print a number.
    from app import voice_turns as _VOICE_TURNS_MODULE
except ModuleNotFoundError:  # pragma: no cover - same fallback as above
    import voice_turns as _VOICE_TURNS_MODULE
try:
    # Store 17's dated-name rule and its prune window, both read off the writer at
    # report time. The reason is store 15's, applied to a store this sweep only
    # COUNTS: the line it prints says how old that store's rows may get and which
    # names age at all, and both of those are `app/tool_quality.py`'s decisions —
    # `RETENTION_DAYS` and `_DAY_FILE_RE`. Restating either is how the report keeps
    # printing a confident number the afternoon the owner moves it, when the count
    # and the window are the whole content of the line. NOTHING HERE AGES OR UNLINKS
    # A FILE: this sweep has no delete transition on this directory at all, so what
    # it borrows is only what it PRINTS (#2472).
    from app import tool_quality as _TOOL_QUALITY_MODULE
except ModuleNotFoundError:  # pragma: no cover - same fallback as above
    import tool_quality as _TOOL_QUALITY_MODULE  # type: ignore
try:
    # Store 19's path AND its horizon, both read off the writer — store 15's reason
    # (`app.voice_turns` owns where the turn rows live, so the file this rung prunes is
    # the file the writer writes) and store 17's reason (`RETENTION_DAYS` is quoted at
    # print time) applied to the file `agent_mcp/_resource_ceiling.py` appends one row
    # per Bash call to. The sharing matters here more than in either precedent: this
    # store has TWO pruning owners — the writer's own `_prune_samples` at append time,
    # and this rung — and two owners of one horizon is exactly how a bounded store
    # starts disagreeing with its own report line. `samples_path()` is the writer's own
    # resolver, imported rather than restated for store 15's reason: restating the
    # layout here is how the bound comes to apply to a file nothing opens while the line
    # still prints a count. The module drags nothing in: `agent_mcp/__init__.py` is
    # empty and `_resource_ceiling`'s only imports are the standard library, which is
    # what makes this safe from cron and from task #79's shell, where `app.paths` is not.
    from agent_mcp import _resource_ceiling as _CEILING_MODULE
except ModuleNotFoundError:  # pragma: no cover - same fallback as above
    import _resource_ceiling as _CEILING_MODULE  # type: ignore
try:
    # Store 21's DIRECTORY NAME, taken from the writer rather than typed in here, and its
    # root derived from this run's `DATA_ROOT` — see the store's block below for why the
    # name is borrowed and the root is not. What the module is really imported for is the
    # other half of the pair: `app/session_cwd.py` is the only writer of this tree
    # (`stamp_new_session`, called by every session mint) and the only reader of it
    # (`resolved_for`, called by `agent_mcp/builtin_bash.py::_start_cwd`), so its
    # `.json`-only resolver is the reachability the pair rule above mirrors, and the node
    # that pins this store's root compares against `SCRATCH_ROOT.name` to notice if the
    # writer ever moves the directory out from under that arithmetic. The import is safe
    # from cron and from task #79's shell: `app/session_cwd.py`'s only non-stdlib import is
    # `app.paths`, and `app.paths`'s is `app.data_root`, the resolver this file already
    # imports above — no package, no venv.
    from app import session_cwd as _SESSION_CWD_MODULE
except ModuleNotFoundError:  # pragma: no cover - same fallback as above
    import session_cwd as _SESSION_CWD_MODULE  # type: ignore

# The runtime data root — `app.paths.DATA_ROOT`'s three rules, read from the one
# copy of them (#1415). It used to be restated here as
# `${LLOYD_DATA:-~/lloyd-data}`, which is rule 2 with neither the marker check
# nor rule 3, so an unset `LLOYD_DATA` — the normal state of every shell, and of
# a sandbox or a round's checkout — pointed this script's deletes, gzips and
# rewrites at the LIVE root while its own report said it had swept nothing of the
# tree it was run from. A misdirected sweep was also uncatchable: the Bash delete
# guard parses command strings and never sees a Python `unlink`, and the tripwire
# needs 10 % and 200 files gone inside 15 minutes, ~5,600 of the live root's
# ~56,000.
try:
    DATA_ROOT = resolve_data_root_for_tree(_TREE)
except DataRootMissing as exc:
    # Refuse, loudly, before a single file is opened. Falling back to
    # `<tree>/.lloyd-data` here would start the second copy of everything the
    # data move exists to prevent, and falling back to the tree would put this
    # sweep's destructive reach inside a code checkout.
    print(f"[retention-sweep] REFUSING to run: {exc}", file=sys.stderr)
    sys.exit(2)

TASKS_DIR = DATA_ROOT / "_pipeline" / "tasks"
SESSIONS_DIR = DATA_ROOT / "sessions"
AUTONOMY_RUNS_DIR = DATA_ROOT / "autonomy-runs"
# The one store this sweep touches outside the data root: it truncates the
# `## Activity Log` section of the autonomy task files in the vault. Derived the
# way `app.paths.VAULT_ROOT` is (`Path.home() / "obsidian"`), which under a
# gate's HOME is the round's link into the LIVE vault —
# `scripts/automod/worktree.py::HOME_LINK_SKIP` skips `lloyd` and `lloyd-data`
# and links everything else, and `worktree.py:86` is explicit that the symlink
# stops `rmtree`, not `write_text`. So this rung gets the override
# `vaultwatch.py:46` and `scripts/backup/backup-vault.sh:28` already read: a
# round can point it at a copy of the task files instead of the live ones.
AUTONOMY_TASKS_DIR = vault_root() / "autonomy"
CANDIDATES_DIR = DATA_ROOT / "_pipeline" / "skills" / "candidates"
# The one transcript scratch home. Both youtube skills name it as TRANSCRIPT_DIR, so this
# constant and that literal are the same directory — tests/test_youtube_artifact_phase.py
# pins the pair, because a scratch dir the sweep has never heard of is an unbounded store
# that reads as bounded. Deliberately not under /tmp (systemd-tmpfiles-clean.timer reaps it
# daily) and not in the vault (raw inputs are not what the Obsidian Sync quota is for).
TRANSCRIPT_SCRATCH_DIR = DATA_ROOT / "_pipeline" / "tmp"
# The retired survey's queue pair (#1574). Named as two files, not a directory: the
# survey wrote only these two under `_pipeline/`, and a glob over `_pipeline` would put
# this sweep's `unlink` next to the task logs, the skill candidates and the transcript
# scratch that the rungs above own with their own rules. Both are module-level constants
# because `tests/test_retention_sweep.py`'s fixture redirects every path constant this
# module holds — a tuple of the two built here would freeze the LIVE paths past that
# redirection, which is exactly the fixture's guard exists to prevent.
GROUNDSKEEPER_QUEUE_FILE = DATA_ROOT / "_pipeline" / "groundskeeper-queue.json"
GROUNDSKEEPER_WRITES_FILE = DATA_ROOT / "_pipeline" / "groundskeeper-writes.jsonl"
#: 30, the same horizon as the other mtime-bounded file stores here (task logs,
#: transcript scratch, skill candidates, spill dirs). Uniform rather than chosen for this
#: pair: the queue was last written 2026-09-23 and any window under 30 d would reclaim it
#: sooner for no reason a reader can check, and a window over 30 d would let a survey
#: revived later have a queue it just built pruned while its own writer is still running.
#: `tests/test_retention_sweep.py` asserts this value rather than trusting the literal.
GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS = 30

TASK_LOG_MAX_AGE_DAYS = 30
SESSION_ARCHIVE_AGE_DAYS = 90
# Background runs — autonomy tasks and worker jobs — are recorded now, and they
# are the overwhelming majority of the directory by count. The figure is a range
# over a named window rather than a rate, because the width is the finding:
# 333-569 four-part sessions a day 2026-10-13 to 10-22 (filename date prefix over live .json plus .json.gz),
# against 1-5 chat-shaped sessions a day over the same 2026-10-13 to 10-22. One
# job's grid moves a day's total by ±100 — the owed-check class alone minted 216
# transcripts on 2026-10-19 and 52 on 2026-10-21 — and each figure is a count of
# what is still on disk, not a count of what was minted, because the sweep gzips
# at the horizon instead of deleting. They archive sooner than a conversation
# because they
# are read for a different reason and over a different span: a chat is
# something the user may come back to for months, a background transcript is
# forensics for "what did the thing that ran last night actually do". Same
# gzip-never-delete rule, so a run from six months ago is still recoverable —
# it is only out of the listings. That is how long a transcript stays
# openable by id; the Background tab itself is a recent view — the newest 150
# runs out of at most 600 files scanned, about the last 15 hours on screen.
BACKGROUND_SESSION_ARCHIVE_AGE_DAYS = 30
#: How long a bench *trial* transcript stays live: #2648.
#:
#: The 30 days above exists because a background run is incident evidence — the
#: autonomy run that tripped an alarm is read a week later, which is what the §12
#: paragraph in `architecture/background-runs.md` calls "out of the listings and
#: recoverable". An autoresearch trial is evidence for one thing only: the round that
#: ran it. `run_bench_sdk` began recording every trial on 2026-09-14 (`4abc079a`, the
#: vault-protection landing — the two September wipes were caused by trials that left
#: no transcript naming a single command), and the inversion shipped with no retention
#: policy, so the class has been riding a horizon meant for evidence: measured
#: 2026-10-13, 1,590 `source: bench` + 424 `source: bench-mine` live transcripts — 19%
#: of the directory's live `.json` — and one detached skill grid wrote 273 in a
#: single day (2026-10-07). A week is a round's working life plus the weekend it is
#: read on; past that the transcript is a scoring artefact and `autoresearch/scores`
#: already holds the number that outlives it.
#:
#: Gzip, never delete — the same rule as every other store here, so a round re-opened
#: on day 8 can still be read. Nothing else is shortened: `app.sessions_io
#: .is_bench_source` compares exact source names, so a head that cannot be read, a
#: session with no `source`, and a `worker`/`autonomy` run from any other writer keep
#: the 30 days above.
BENCH_SESSION_ARCHIVE_AGE_DAYS = 7
RUN_RECORD_MAX_AGE_DAYS = 30
ACTIVITY_LOG_MAX_ENTRIES = 200
CANDIDATE_MAX_AGE_DAYS = 30
#: Hard ceiling on how long the reopen hold in `sweep_candidates` may keep ONE snapshot
#: on disk, measured on that file's own mtime like the horizon above it.
#:
#: 75 = `REOPEN_AFTER_DAYS` (60, owned by `scripts/skill_verdicts.py`) plus 15 days of
#: slack, and the slack is the reason it is not exactly 60: the hold asks "is this key's
#: date leg still in the future?", so a snapshot has to survive to the instant the leg
#: comes due, and 15 days is the room for the nightly job to re-adjudicate it at that
#: instant rather than one the sweep already emptied. It is NOT a second reopen horizon —
#: `sweep_candidates` never adds `REOPEN_AFTER_DAYS` to anything; it calls
#: `skill_verdicts.reopen_expiry` and only compares that answer to `now` (#3632 clause 2).
#:
#: What it is for is the unbounded case. A hold keyed only to "the leg has not come due"
#: is as long as the ledger says it is, and the ledger's anchor is operator-written text:
#: `_parse_ts` accepts any ISO stamp, so one future-dated `first_decided_at` would keep
#: every snapshot for that key forever and the store named in #3632 — a corpus the sweep
#: exists to bound — would become unbounded by a typo. Past this ceiling the file goes
#: whatever the ledger claims, and the report line still counts it as deleted rather than
#: held, so a cap that fired is visible.
CANDIDATE_HOLD_MAX_AGE_DAYS = 75
# How long a raw transcript survives after it was fetched. Long enough for the two follow-ups
# that actually re-read it — a re-digest within the week, and an audit asking whether a digest
# matched its input — and short enough that the directory holds a rolling month instead of
# everything ever extracted. Measured 2026-09-14: 5 files, 208,885 B, oldest mtime 2026-09-08
# — every byte of it written by a session and none of it ever deleted. Deleting is safe at
# all only because the video note carries transcript_path + transcript_md5.
TRANSCRIPT_MAX_AGE_DAYS = 30
# The sessions store's sidecar: one `<session_id>.tool-results/` directory per
# session that ever spilled, written by app/harness/tool_result_spill.py next to the
# transcript. Rung 2 globs `*.json`, so these were invisible to every age rule from the
# day the spill module landed — the same silent-inertness shape `_run_record_age_seconds`
# records for run records, caused here by the store changing shape under a fixed glob.
# Measured 2026-09-16: 804 dirs / 5,617 files / 130.1 MiB = 23.9 % of the store, and 372
# of the 804 dirs (61.4 MiB) name an id with no `sessions/<id>.json` at all — task
# subagents, bench trials and the e2e harness spill under ids that never get a transcript,
# so no rule that joins to a session can reach them and the window has to sit on the
# directory itself. 30 d matches BACKGROUND_SESSION_ARCHIVE_AGE_DAYS: a background
# transcript is out of the listings by then, so its spilled tool results are forensics on
# a run nobody is reading any more. The name of the directory is derived from
# SPILL_DIR_SUFFIX, and tests/test_retention_sweep.py pins that suffix against the writer's
# own `_spill_dir()` — a spill root that moved or renamed must fail a test, not read as
# "0 candidates, therefore bounded".
SPILL_DIR_SUFFIX = ".tool-results"
SPILL_DIR_GLOB = f"*{SPILL_DIR_SUFFIX}"
SPILL_MAX_AGE_DAYS = 30
# The queue's run history (`workers.db` table `runs`). Same horizon as the markdown run
# records above, because they are the same event written twice — once by the task runner
# into `autonomy-runs/`, once by the queue into sqlite — and a reader who compares "what
# ran last month" across the two surfaces should not get two different answers. The name
# is the one `skills/retention-sweep/SKILL.md` documents; the two are pinned together by
# tests/test_retention_sweep.py.
WORKER_RUN_MAX_AGE_DAYS = 30
# The queue's items (`workers.db` table `queue`), terminal states only (#1466). Its own
# constant so the two horizons can move apart, but 30 today: a run row outliving the
# item it names, or the reverse, is a join that answers differently depending on which
# table the reader started from.
QUEUE_MAX_AGE_DAYS = 30
# The operator-hold journal (`workers.db` table `pause_journal`, #2615). Its own
# constant so this horizon can move apart from the two above, and 30 today for the
# same reason they are 30: someone asking "what held the fleet last month" should get
# one answer whichever workers.db store they started from. The store is append-only
# by design — two rows per hold, so a hold taken every hour for a month is 1,460 rows
# — but append-only is not bounded, and the rule this script's own skill states
# outright is that a store missing from its table is a store nothing bounds.
PAUSE_JOURNAL_MAX_AGE_DAYS = 30
#: States a queue row can be pruned in. Everything else — `queued`, `claimed`,
#: `running`, and any state a future writer invents — is kept, because an unknown
#: state is not evidence the work is over.
QUEUE_TERMINAL_STATES = ("completed", "poisoned", "quarantined")
# How long to wait for a write lock the live queue pool is holding before giving up on
# this store. Bounded on purpose: the sweep is a weekly background job and the queue is
# the thing users wait on, so the sweep yields rather than contends — and the bound is
# what makes the skip reportable at all, since an unbounded wait would hang the job that
# is supposed to report it.
DB_BUSY_TIMEOUT_MS = 5000
# candidates still awaiting action are never pruned regardless of age
CANDIDATE_KEEP_STATUSES = ("pending", "proposed", "flagged_for_authoring")
_CANDIDATE_STATUS_RE = re.compile(r"^status:\s*(\S+)", re.MULTILINE)
#: The candidate's join to the verdict ledger: the `pattern:` frontmatter field is the
#: ledger's `pattern_key`, and it is the only thing a hold can be looked up by. Scoped to
#: the frontmatter head like `skill_verdicts.read_candidate` scopes its own `_PATTERN_RE`,
#: because mined bodies carry example `pattern:` lines. Read by a regex rather than by
#: `read_candidate` itself because that helper also parses `occurrences:` with `int()`, and
#: a candidate carrying `occurrences: three` would then raise out of the store that is
#: supposed to finish its sweep and print a line whatever the ledger says (#3632 clause 4).
_CANDIDATE_PATTERN_RE = re.compile(r"^pattern:\s*(\S+)", re.MULTILINE)
_CANDIDATE_HEAD_BYTES = 2000

# last_active sits near the top of the session JSON (insertion order,
# indent=2) — read a small prefix instead of parsing 390MB of transcripts.
_LAST_ACTIVE_RE = re.compile(r'"last_active":\s*"([^"]+)"')


def _session_age_days(path: Path, now: float) -> float:
    try:
        head = path.open("r", encoding="utf-8", errors="replace").read(4096)
        m = _LAST_ACTIVE_RE.search(head)
        if m:
            from datetime import datetime
            ts = datetime.fromisoformat(m.group(1)).timestamp()
            return (now - ts) / 86400.0
    except Exception:
        pass
    try:
        return (now - path.stat().st_mtime) / 86400.0
    except OSError:
        return 0.0


def sweep_task_logs(apply: bool, now: float) -> tuple[int, int]:
    """Delete _pipeline/tasks entries older than TASK_LOG_MAX_AGE_DAYS.
    Returns (count, bytes)."""
    count = freed = 0
    if not TASKS_DIR.exists():
        return 0, 0
    cutoff = now - TASK_LOG_MAX_AGE_DAYS * 86400
    for entry in TASKS_DIR.iterdir():
        try:
            if entry.is_symlink() or entry.stat().st_mtime >= cutoff:
                continue
            size = (
                sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
                if entry.is_dir() else entry.stat().st_size
            )
            if apply:
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            count += 1
            freed += size
        except OSError as e:
            print(f"  ! skip {entry.name}: {e}", file=sys.stderr)
    return count, freed


_PLATFORM_RE = re.compile(r'"platform":\s*"([^"]+)"')
#: Same anchored shape as `_PLATFORM_RE`, and the same reason for anchoring: a real
#: head carries `"sources": [...]` and `"source_session_id":` ahead of its own
#: `"source"`, and either mistaken for it is a wrong class, not a missed one.
_SOURCE_RE = re.compile(r'"source":\s*"([^"]+)"')
#: How far into the head `_session_source` reads. NOT to reach the key — measured
#: 2026-10-13 over all 2,019 live bench-family transcripts, the first anchored
#: `"source":` match is the file's own and sits at byte **185-233**, so #2197's
#: 512-byte budget already sees it on every live file. (A first draft of #2648 claimed
#: 347-742 here, which is wrong; `tests/test_retention_sweep.py` re-measures it.)
#:
#: The 2 KB exists to read what comes AFTER the key. Every live `bench` transcript
#: embeds other sessions' JSON and names `"source"` a second time inside the window
#: (1,594 files, out to byte **1,548**; no `bench-mine` file repeats it), and
#: `_session_source` classifies only when every match it saw agrees — so the window
#: decides what the vote is taken on. At 512 it reads one ballot and calls a head a
#: trial whatever its payload says; at 2,048 it can see a contradiction, and a
#: contradiction abstains, which is the 30-day side. Widening this budget can therefore
#: only ever lengthen a retention window. Re-measure with the offsets over
#: `~/lloyd-data/sessions/*_bench_*.json` and `*_benchmine_*.json`.
SOURCE_WINDOW = 2048

#: Kept in step with `app.sessions_io.NON_USER_PLATFORMS`. Restated rather
#: than imported because this script is stdlib-only and runs from cron with no
#: venv; `tests/test_session_platform_checks.py` pins that the two agree.
NON_USER_PLATFORMS = ("autonomy", "worker")

#: The bench-family session sources, restated from `app.sessions_io.BENCH_SOURCES` for
#: the same reason as the two above: this file runs standalone under `cron` without app
#: on the path, and a test cross-checks the two lists against each other.
#:
#: `bench` is `scripts/autoresearch/bench_runner_sdk.py`; `bench-mine` is
#: `workers/sources/bench_mine.py`. Both write one transcript per machine-driven trial
#: with `platform: "worker"`, so the platform cannot tell a trial from a job — only the
#: source can. Matching only `bench` would leave 424 live `bench-mine` transcripts on
#: the 30-day horizon.
BENCH_SESSION_SOURCES = ("bench", "bench-mine")


def _session_source(path: Path) -> "str | None":
    """The `source` a transcript was written under, or None when the head cannot say.

    None is load-bearing, not a gap. It covers an unreadable file, a head that names no
    `source` inside `SOURCE_WINDOW`, and a head that names the key twice with TWO
    DIFFERENT VALUES — the case this refuses to arbitrate. Today that third case is a rule
    waiting for data, not one drawn from it: 0 of the 2,019 live bench-family windows name
    two different values, recorded in `architecture/background-runs.md` §12's bench
    subsection — the first draft of #2648 justified the refusal on a mining-inheritance
    claim that live data does not support. Every None gets NO class, and no class here
    means the LONGER
    window — the #1236 direction, where a read budget never silently destroys a month of
    incident evidence. The direction that would shorten one is a head that reads as a
    bench when it is not, and that is what the exact-name comparison and the anchored
    pattern are for.
    """
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:SOURCE_WINDOW]
    except OSError:
        return None
    found = {m.group(1) for m in _SOURCE_RE.finditer(head)}
    if len(found) == 1:
        return found.pop()
    return None


def _session_platform(path: Path) -> str:
    """`platform` from the session JSON's head, or "" if unreadable.

    Same 4 KB prefix read as `_session_age_days`, for the same reason: the
    directory is hundreds of megabytes of transcript and this script wants two
    scalar fields out of each file.
    """
    try:
        head = path.open("r", encoding="utf-8", errors="replace").read(4096)
        m = _PLATFORM_RE.search(head)
        return m.group(1) if m else ""
    except Exception:
        return ""


def _archive_age_for(path: Path) -> int:
    """How long this session is kept in the live listings.

    Falls back to the *conversation* policy when the platform cannot be read.
    A truncated or unreadable head must never shorten a retention window:
    keeping a background run three months too long costs a few kilobytes,
    archiving a real conversation two months early loses it from the history
    the user actually reads.

    #2648 shortens the background window for ONE source family: an autoresearch
    bench trial (`bench`, `bench-mine`). The rest of this rule is untouched — a
    `worker`/`autonomy` run from any other writer, and any file whose head or `source`
    cannot be read, keeps the 30 days above, which is the whole reason the branch is
    placed INSIDE the background arm rather than ahead of it. A file with an
    unreadable platform therefore never reaches the source probe at all, so the #1236
    direction still points one way: a failed read can only ever lengthen a window.
    """
    platform = _session_platform(path)
    if platform in NON_USER_PLATFORMS:
        if _session_source(path) in BENCH_SESSION_SOURCES:
            return BENCH_SESSION_ARCHIVE_AGE_DAYS
        return BACKGROUND_SESSION_ARCHIVE_AGE_DAYS
    return SESSION_ARCHIVE_AGE_DAYS


def sweep_sessions(apply: bool, now: float) -> tuple[int, int]:
    """Gzip inactive sessions — SESSION_ARCHIVE_AGE_DAYS for a conversation,
    BACKGROUND_SESSION_ARCHIVE_AGE_DAYS for a background run.
    Returns (count, bytes_saved)."""
    count = saved = 0
    if not SESSIONS_DIR.exists():
        return 0, 0
    for path in SESSIONS_DIR.glob("*.json"):
        try:
            if path.is_symlink():
                continue
            # #3815: a reduction sidecar is not a session. Its name carries its
            # head's id plus `SIDECAR_SUFFIX`, so it reads as a chat-shaped file with
            # no platform, ages on the 90-day CONVERSATION window while the 4-part
            # autocode heads 105 of the 107 live ones belong to go at 30, and
            # `with_suffix(".json.gz")` on it produces a file `_sidecar_payload`
            # cannot resolve — that reader names the `.json`, so the reduction record
            # would vanish with no error anywhere. It is archived beside its own
            # head, below, or — once its head is gone in both spellings and it is past
            # ORPHAN_SIDECAR_ARCHIVE_AGE_DAYS — by `collect_orphan_sidecars`, which the
            # sweep runs after this function returns (#4109).
            if _is_reduction_sidecar(path.name):
                continue
            if _session_age_days(path, now) < _archive_age_for(path):
                continue
            gz_path = path.with_suffix(".json.gz")
            orig = path.stat().st_size
            if apply:
                with path.open("rb") as src, gzip.open(gz_path, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                # Sanity: archive must round-trip as JSON before the
                # original is deleted.
                with gzip.open(gz_path, "rt", encoding="utf-8") as fh:
                    json.load(fh)
                path.unlink()
                saved += orig - gz_path.stat().st_size
                # The head's sidecar rides with it, in this same pass (#3815): left
                # behind it is a live file whose head is an archive, and it would then
                # sit out the difference between its own 90-day window and the head's
                # 30. Counted and measured like any other archive, so the printed
                # number is the number of files that left the directory.
                for side in _sidecar_beside(path, SESSIONS_DIR):
                    side_orig = side.stat().st_size
                    side_gz = side.with_suffix(".json.gz")
                    with side.open("rb") as s_src, gzip.open(side_gz, "wb") as s_dst:
                        shutil.copyfileobj(s_src, s_dst)
                    with gzip.open(side_gz, "rt", encoding="utf-8") as s_fh:
                        json.load(s_fh)
                    side.unlink()
                    saved += side_orig - side_gz.stat().st_size
                    count += 1
            else:
                saved += orig  # dry-run: report candidate size
            count += 1
        except Exception as e:
            print(f"  ! skip {path.name}: {e}", file=sys.stderr)
    return count, saved


#: How long an ORPHANED reduction sidecar stays a live file before this sweep archives
#: it (#4109). 30 days is `BACKGROUND_SESSION_ARCHIVE_AGE_DAYS`, and it is that constant
#: on purpose rather than a new number: a sidecar exists for exactly one consumer — a live
#: head being compacted — and the head it belongs to is a background transcript, which
#: leaves the live listings at 30 anyway. The number the sidecar used to age on was
#: `SESSION_ARCHIVE_AGE_DAYS` = 90, and 90 was only ever what the `*.json` walk's
#: default happened to give a file whose real class was "unclassifiable" (`_archive_age_for`
#: cannot read a platform out of it). The bound this replaces was therefore never chosen;
#: it was the fallback, and it sat three times longer than the record it describes.
#:
#: An orphan is what a hand deletion, `DELETE /api/sessions/{id}` or
#: `POST /api/sessions/clear` leaves behind: both remove a transcript and touch no
#: sidecar. Until #4109 nothing collected one at all — this walk `continue`d past every
#: sidecar and the only collection site was inside the block that archives that sidecar's
#: HEAD, so the owner of the file was its head, and when the head was gone by hand the
#: record was invisible to every lister AND unowned by every pass, permanently. Measured
#: on the live store the day the item was filed: 212 sidecars, 212 with a live head, 0
#: orphans — a bound with no owner, not a leak in progress. That is the state this makes
#: false, and it is why the pass archives rather than deletes: an archive is reversible,
#: which is what lets the fix be merged while #4109's disposition ruling is still owed.
ORPHAN_SIDECAR_ARCHIVE_AGE_DAYS = 30


def _head_of_sidecar(sidecar_name: str) -> str:
    """The transcript name a sidecar's head would have, by name arithmetic alone.

    The suffix comes off the END, because the suffix is what makes the file a sidecar:
    `X + SIDECAR_SUFFIX` is the pair rule the writer's `reduction_sidecar_path` implements,
    so a name this function resolves is a head only if `_is_reduction_sidecar(head +
    SIDECAR_SUFFIX)` is true again. That round trip is the whole reason this is a function
    and not `Path(name).stem`: the stem of `abc.microcompact-reduced.json` is
    `abc.microcompact-reduced`, and its `.json` is a TRANSCRIPT whose own id contains the
    marker. Resolve a sidecar's head that way and the sweep archives records belonging to a
    live session, which is #3815's defect class — silently deleting a live reduction record
    — with an archive in front of it so nothing errors. `Path.stem` is what
    `_sidecar_beside` uses for the opposite direction, where the head is the caller's own
    file and the imprecision costs an extra candidate in the glob, never a wrong deletion.
    """
    return str(sidecar_name or "")[:-len(SIDECAR_SUFFIX)] + ".json"


def collect_orphan_sidecars(apply: bool, now: float) -> tuple[int, int]:
    """Archive a reduction sidecar whose head is gone in both spellings. Returns
    (count, bytes_saved).

    Both spellings is the whole check: `<stem>.json` means the head is live,
    `<stem>.json.gz` means this sweep already archived it and `_sidecar_beside` ran the
    co-archive beside it, in which pass the sidecar left this directory. Neither present
    means nothing that reads this store can reach the record — every lister and reporter
    in-tree filters sidecars out (`agent_mcp/mission_control.py`, `app/behaviour_exhibit.py`,
    `app/tool_quality.py`, `workers/sources/session_distill.py`), and `sweep_sessions`
    skips it by name — so its age decides, and its age is its own mtime because a sidecar
    carries no `timestamp:` field for `_session_age_days` to find.

    The archive is written, round-tripped as JSON, and only then the source removed, which
    is `sweep_sessions`' rule for every other file here. What it is NOT is readable by
    `_sidecar_payload`: that reader names the `.json`, so an orphan's archive is a
    recoverable byte-blob and nothing more. That is the same trade `test_archiving_a_head_takes_its_sidecar_with_it`
    already accepted for a co-archived sidecar — a record whose only consumer was a live
    head being compacted has the same value dead as archived — and it is why the owed
    disposition ruling can still be taken after this lands: an archive can be reverted, a
    deletion cannot.
    """
    count = saved = 0
    if not SESSIONS_DIR.exists():
        return 0, 0
    for side in sorted(SESSIONS_DIR.glob(f"*{SIDECAR_SUFFIX}")):
        try:
            if side.is_symlink():
                continue
            stem = side.name[:-len(SIDECAR_SUFFIX)]
            if (SESSIONS_DIR / f"{stem}.json").exists():
                continue      # live head: it rides with that head, in `sweep_sessions`
            if (SESSIONS_DIR / f"{stem}.json.gz").exists():
                continue      # already archived with its head, or its head was gzipped
            if _session_age_days(side, now) < ORPHAN_SIDECAR_ARCHIVE_AGE_DAYS:
                continue
            orig = side.stat().st_size
            if apply:
                gz = side.with_suffix(".json.gz")
                with side.open("rb") as src, gzip.open(gz, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                with gzip.open(gz, "rt", encoding="utf-8") as fh:
                    json.load(fh)
                side.unlink()
                saved += orig - gz.stat().st_size
            else:
                saved += orig  # dry-run: report candidate size
            count += 1
        except Exception as e:
            print(f"  ! skip {side.name}: {e}", file=sys.stderr)
    return count, saved


_RUN_TS_RE = re.compile(r"^(?:completed_at|started_at):\s*'?([0-9]{4}-[0-9]{2}-[0-9]{2}"
                        r"[T ][0-9:.+-]*)", re.MULTILINE)


def _run_record_age_seconds(path: Path, now: float) -> float | None:
    """Age of a run record, from its frontmatter timestamp.

    mtime is not usable here: a bulk operation on 2026-08-22 reset the mtime of
    every run record, which made this sweep silently inert — `find autonomy-runs
    -name 'run_*.md' -mtime +30` matched 0 of 3,350 files. The frontmatter
    timestamp is what the record actually means. Falls back to mtime when the
    frontmatter is unreadable.
    """
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:600]
        m = _RUN_TS_RE.search(head)
        if m:
            ts = m.group(1).strip().replace(" ", "T")
            if ts.endswith("Z"):
                ts = ts[:-1] + "+00:00"
            dt = datetime.fromisoformat(ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return now - dt.timestamp()
    except (OSError, ValueError):
        pass
    try:
        return now - path.stat().st_mtime
    except OSError:
        return None


def sweep_autonomy_runs(apply: bool, now: float) -> tuple[int, int]:
    """Delete autonomy run records older than RUN_RECORD_MAX_AGE_DAYS.

    Matches both the current `run_<task>_<ts>.md` names and the legacy
    epoch-millisecond names (e.g. `1774837994780.md`) written by the
    pre-2026-03 scheduler — 844 of those were permanently exempt from retention
    because the old glob only matched `run_*.md`. Non-record files such as
    wiki-sweep-latest.json are still left alone.
    """
    count = freed = 0
    if not AUTONOMY_RUNS_DIR.exists():
        return 0, 0
    max_age = RUN_RECORD_MAX_AGE_DAYS * 86400
    for path in AUTONOMY_RUNS_DIR.glob("*/*.md"):
        name = path.name
        if not (name.startswith("run_") or name[:-3].isdigit()):
            continue
        try:
            if path.is_symlink():
                continue
            age = _run_record_age_seconds(path, now)
            if age is None or age < max_age:
                continue
            size = path.stat().st_size
            if apply:
                path.unlink()
            count += 1
            freed += size
        except OSError as e:
            print(f"  ! skip {path.name}: {e}", file=sys.stderr)
    return count, freed


#: An Activity Log entry is a bullet at column 0 (`autonomy.append_activity_line`
#: writes `- <ts>: <note>`, one physical line). An indented bullet is the leaked
#: continuation of a multi-line note, not an entry, so it is junk like any other
#: non-bullet — which is why this test is `startswith` and not `lstrip().startswith`:
#: the lstrip form was half of why the junk could not be removed (#845).
ENTRY_BULLET_PREFIX = "- "
#: The one line the sweep itself writes. `- …` is a bullet, so a check that
#: counts non-bullets as junk has to name it, and `prior`/`prior_lines` below are
#: parsed back out of it.
PRUNE_MARKER_PREFIX = "- …"


def sweep_activity_logs(apply: bool) -> tuple[int, int, int]:
    """Bound '## Activity Log' sections: the last ACTIVITY_LOG_MAX_ENTRIES
    entries, and nothing else.

    Returns (files_touched, entries_pruned, non_entry_lines_removed).

    Two shapes are removed here, and they are counted apart in the marker because
    they mean different things. Entries past the cap are the log doing what a
    rolling window should; a non-bullet line under the heading is a note that
    wrote its own continuation lines into the file, and it is the reason the cap
    never worked. `sweep_activity_logs` used to build its entry list from
    `lstrip().startswith("- ")`, so a bare line was in neither set: not an entry
    the cap could count, not a line any branch removed. It therefore survived
    every sweep forever, and the file grew past its declared bound while the
    marker reported a healthy prune — `24-data-pipeline.md` stood at 359 such
    lines for a year while its own marker counted 6,841 entries pruned, and every
    one of those sweeps ran on that exact file. So: non-blank lines that are
    neither entries nor the prune marker go, and a file shedding 359 junk lines
    reports 359 lines, not 359 runs.
    """
    files = pruned = dropped = 0
    if not AUTONOMY_TASKS_DIR.exists():
        return 0, 0, 0
    for path in sorted(AUTONOMY_TASKS_DIR.glob("[0-9]*.md")):
        try:
            lines = path.read_text(encoding="utf-8").split("\n")
        except OSError as e:
            print(f"  ! skip {path.name}: {e}", file=sys.stderr)
            continue
        try:
            start = next(i for i, ln in enumerate(lines)
                         if ln.strip().lower() == "## activity log") + 1
        except StopIteration:
            continue
        # The log ends at the next heading, so the section bound is what decides
        # which lines are junk. Swept to end-of-file instead, a task file that
        # ever grows a section below its log would have that section's prose
        # deleted as though it were leaked note text.
        end = next((i for i in range(start, len(lines))
                    if lines[i].lstrip().startswith("#")), len(lines))
        entries = [i for i in range(start, end)
                   if lines[i].startswith(ENTRY_BULLET_PREFIX)
                   and not lines[i].startswith(PRUNE_MARKER_PREFIX)]
        junk = [i for i in range(start, end)
                if lines[i].strip()
                and not lines[i].startswith(ENTRY_BULLET_PREFIX)]
        excess = entries[:-ACTIVITY_LOG_MAX_ENTRIES] \
            if len(entries) > ACTIVITY_LOG_MAX_ENTRIES else []
        # fold any prior marker lines into the new one
        prior = prior_lines = n_markers = 0
        for i in range(start, end):
            if lines[i].startswith(PRUNE_MARKER_PREFIX):
                m = re.search(r"(\d+) older entries", lines[i])
                prior += int(m.group(1)) if m else 0
                m = re.search(r"non-entry lines removed: (\d+)", lines[i])
                prior_lines += int(m.group(1)) if m else 0
                n_markers += 1
        if not excess and not junk:
            continue
        drop = set(excess) | set(junk) | {i for i in range(start, end)
                                         if lines[i].startswith(PRUNE_MARKER_PREFIX)}
        kept = [ln for i, ln in enumerate(lines) if i not in drop]
        marker = (f"{PRUNE_MARKER_PREFIX} {prior + len(excess)} older entries "
                  f"pruned by retention sweep "
                  f"(keeping last {ACTIVITY_LOG_MAX_ENTRIES})")
        if prior_lines + len(junk):
            # Counted apart, because "358 older entries pruned" about a file that
            # ran 200 times and shed 358 junk lines is a number pointing at a
            # failure loop that never happened. Suffixed form, not `N lines`, so
            # the line reads the same at 1 as at 359.
            marker += f"; non-entry lines removed: {prior_lines + len(junk)}"
        kept.insert(start, marker)
        if apply:
            path.write_text("\n".join(kept), encoding="utf-8")
        files += 1
        # What *this* run removed. The marker above carries the folded history, so
        # returning those counts too would report a year of accumulated prunes as
        # today's work — the old rung reported this-run-only, and the printed
        # number is what an operator compares against last week's.
        pruned += len(excess)
        dropped += len(junk)
    return files, pruned, dropped


def _candidate_frontmatter_head(text: str) -> str:
    """The frontmatter block of a candidate, or a prefix when it has no `---` fences.

    The same slice `skill_verdicts.read_candidate` searches, and for the same reason: a
    mined body carries quoted `status:` and `pattern:` lines from the sessions it mined, and
    a match against one of those would join a candidate to a verdict made about a different
    pattern.
    """
    return text.split("---", 2)[1] if text.startswith("---") else text[:_CANDIDATE_HEAD_BYTES]


def _verdicts_module():
    """The sibling `scripts/skill_verdicts.py`, importable from either call style.

    Lazy and function-local because it is a sibling script, not a package member: it
    resolves when the sweep runs as `python3 scripts/groundskeeper/retention-sweep.py` and
    also when a test loads this file with importlib, where `scripts/` is not on `sys.path`.
    The one importer of it in this file is `candidate_reopen_expiries`, which wraps the call
    — an ImportError here must reach that handler, never silence the hold by propagating out
    of a store that has always finished its sweep (#3632 clause 4).
    """
    scripts_dir = str(_TREE / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import skill_verdicts
    return skill_verdicts


def candidate_reopen_expiries() -> dict[str, datetime]:
    """`pattern_key` -> date-leg reopen expiry, for every terminal key in the ledger.

    The candidate store and the verdict ledger are joined here and nowhere else: the
    horizon that decides whether a snapshot may be unlinked is `skill_verdicts
    .reopen_expiry`, which ages on `first_decided_at` (#2746), so this sweep cannot drift
    into a second arithmetic copy of 60 days and neither can the anchor move back under it
    — a key re-confirmed by the nightly write-back still expires on its FIRST decision, and
    a hold computed from the latest append would silently release its evidence 60 days after
    the last re-confirmation instead of the first (#3632 clause 2).

    Only terminal rows are returned: a non-terminal verdict binds nothing, so its evidence
    needs no protection beyond the keep-list. A row whose date cannot be read is left out,
    which is `reopen_expiry` returning None — and an un-readably-dated key then ages on the
    30-day rule like any key with no ledger row at all.

    An EMPTY dict means "hold nothing, age everything on `CANDIDATE_MAX_AGE_DAYS`", and it
    is returned for every failure to read the ledger: the file is missing, the module will
    not import, the store path is a directory. Falling back to the rule the store has always
    run is the right direction of failure for this sweep specifically: the alternative,
    retaining everything, converts an unreadable ledger into an unbounded corpus and a
    permanently red `df` — while the bounded cost of the fallback, evidence unlinked 60 days
    early, is exactly the pre-existing behaviour #3632 is narrowing rather than widening.
    The reason is printed, so a fallback that outlives a bad afternoon is reported.
    """
    try:
        sv = _verdicts_module()
        table = sv.load_verdicts(sv.store_path())
    except Exception as e:                                    # noqa: BLE001
        print(f"  ! verdict ledger unreadable ({type(e).__name__}: {e}); candidates keep the "
              f"{CANDIDATE_MAX_AGE_DAYS}-day rule", file=sys.stderr)
        return {}
    out: dict[str, datetime] = {}
    for key, row in table.items():
        try:
            if not sv.is_terminal(row):
                continue
            expiry = sv.reopen_expiry(row)
        except Exception as e:                                # noqa: BLE001
            print(f"  ! verdict for {key} unreadable ({type(e).__name__}: {e}), "
                  f"its candidates keep the {CANDIDATE_MAX_AGE_DAYS}-day rule",
                  file=sys.stderr)
            continue
        if expiry is not None:
            out[key] = expiry
    return out


def sweep_candidates(apply: bool, now: float,
                     reopen_expiries: dict[str, datetime] | None = None) -> tuple[int, int, int]:
    """Delete processed skill-candidate files older than CANDIDATE_MAX_AGE_DAYS.

    Candidates whose status is still actionable (CANDIDATE_KEEP_STATUSES) are kept, exactly
    as before. A file past that horizon whose ledger key still binds — a terminal verdict
    whose date-leg reopen has not come due — is HELD rather than unlinked, because that
    reopen is the reason the verdict was allowed to end the pattern's life and it re-adjudicates
    the key off these very files: `skill_verdicts.py check` is file-driven, so a key whose
    snapshots are gone re-proposes blind instead of being re-judged (#3632). The hold never
    outlasts `CANDIDATE_HOLD_MAX_AGE_DAYS` of the file's own mtime, whatever the ledger says.

    `reopen_expiries` is `candidate_reopen_expiries()`; None (the default) loads it, so a
    caller that has not thought about the ledger gets the coupled rule rather than the
    uncoupled one. An empty dict is a deliberate "hold nothing" and is what the fallback
    returns.

    Returns (deleted count, bytes freed, held count). The held count is files past the
    horizon that this rule alone spared — a file younger than `CANDIDATE_MAX_AGE_DAYS` is
    not held, it is simply not yet due, and counting it would put every nightly emission
    into the number the operator reads as "the reopen hold is protecting the corpus".
    """
    count = freed = held = 0
    if not CANDIDATES_DIR.exists():
        return 0, 0, 0
    if reopen_expiries is None:
        reopen_expiries = candidate_reopen_expiries()
    cutoff = now - CANDIDATE_MAX_AGE_DAYS * 86400
    hold_cutoff = now - CANDIDATE_HOLD_MAX_AGE_DAYS * 86400
    for path in CANDIDATES_DIR.glob("candidate-*.md"):
        try:
            mtime = path.stat().st_mtime
            if path.is_symlink() or mtime >= cutoff:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            head = _candidate_frontmatter_head(text)
            m = _CANDIDATE_STATUS_RE.search(head)
            status = (m.group(1) if m else "").lower()
            if any(status.startswith(k) for k in CANDIDATE_KEEP_STATUSES):
                continue
            if (reopen_expiries and mtime > hold_cutoff):
                pm = _CANDIDATE_PATTERN_RE.search(head)
                expiry = reopen_expiries.get(pm.group(1)) if pm else None
                if expiry is not None and expiry.timestamp() > now:
                    held += 1
                    continue
            size = path.stat().st_size
            if apply:
                path.unlink()
            count += 1
            freed += size
        except OSError as e:
            print(f"  ! skip {path.name}: {e}", file=sys.stderr)
    return count, freed, held


def sweep_transcript_scratch(apply: bool, now: float) -> tuple[int, int]:
    """Delete raw transcript scratch older than TRANSCRIPT_MAX_AGE_DAYS.

    Only plain files directly in TRANSCRIPT_SCRATCH_DIR are touched, and symlinks are
    skipped — the directory is written by ad-hoc extraction sessions, so what is in it is
    not guaranteed to be a transcript, and a sweep of a scratch dir must never follow a
    symlink out of it. Returns (count, bytes)."""
    count = freed = 0
    if not TRANSCRIPT_SCRATCH_DIR.exists():
        return 0, 0
    cutoff = now - TRANSCRIPT_MAX_AGE_DAYS * 86400
    for path in TRANSCRIPT_SCRATCH_DIR.iterdir():
        try:
            if path.is_symlink() or not path.is_file():
                continue
            if path.stat().st_mtime >= cutoff:
                continue
            size = path.stat().st_size
            if apply:
                path.unlink()
            count += 1
            freed += size
        except OSError as e:
            print(f"  ! skip {path.name}: {e}", file=sys.stderr)
    return count, freed


def _spill_contents(dir: Path) -> tuple[float | None, int]:
    """(newest mtime, total bytes) over the plain files inside a spill dir.

    One walk, because the byte total reported for a candidate has to be the bytes
    the delete actually reclaims. Symlinks are skipped rather than followed: the
    harness writes plain files here, so a link in a spill dir is not a spill, and
    rmtree would take the link either way — counting its target's size would report
    a reclaim the delete does not deliver.
    """
    newest: float | None = None
    total = 0
    for entry in dir.rglob("*"):
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            st = entry.stat()
        except OSError:
            continue
        if newest is None or st.st_mtime > newest:
            newest = st.st_mtime
        total += st.st_size
    return newest, total


def sweep_session_spills(apply: bool, now: float) -> tuple[int, int]:
    """Delete spill dirs whose newest inner file predates SPILL_MAX_AGE_DAYS.

    Returns (count, bytes).

    A directory is a candidate on the age of its NEWEST file, never the dir's own
    mtime and never its oldest spill: taking a directory that a session is still
    writing into would delete the newest results, which are the ones in use.

    One thing spares a candidate: the session that owns it is still inside its own
    archive window. Spill exists so the model can re-read a large tool result from
    disk with `Read` (tool_result_spill.py:10-14), so the read-back target of a live
    session must survive even when the directory has been on disk past the window —
    which is exactly what a long-running conversation's spill dir looks like. Once
    `sessions/<sid>.json` is itself past its archive line the session is about to
    leave the listings anyway and its spill goes with it; when there is no transcript
    at all (the task/bench/e2e id class) the age rule is the only thing that can
    reach the directory, and it applies unconditionally — that is the class this
    rung exists for.

    `*.changes` is deliberately NOT swept even though it sits in the same directory
    with the same shape: those directories are the change ledger's own pre-images,
    which `_change_ledger.py`'s `prune()` ages on its own clock and a sweep would
    destroy the very state the ledger keeps.
    """
    count = freed = 0
    if not SESSIONS_DIR.exists():
        return 0, 0
    cutoff = now - SPILL_MAX_AGE_DAYS * 86400
    for path in SESSIONS_DIR.glob(SPILL_DIR_GLOB):
        try:
            if path.is_symlink() or not path.is_dir():
                continue
            newest, size = _spill_contents(path)
            if newest is None:
                # An empty directory holds nothing to age by; the directory itself is
                # the only signal, and an empty spill dir is worthless regardless.
                newest = path.stat().st_mtime
            if newest >= cutoff:
                continue
            session_json = SESSIONS_DIR / (path.name[: -len(SPILL_DIR_SUFFIX)] + ".json")
            if (session_json.is_file()
                    and _session_age_days(session_json, now) < _archive_age_for(session_json)):
                continue
            if apply:
                shutil.rmtree(path)
            count += 1
            freed += size
        except OSError as e:
            print(f"  ! skip {path.name}: {e}", file=sys.stderr)
    return count, freed


def sweep_groundskeeper_queue(apply: bool, now: float) -> tuple[int, int]:
    """Delete the retired survey's queue pair past GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS.

    Returns (count, bytes), counting files — so the line reads `2 deleted` for the pair
    and `0 deleted` for a tree that has neither file, which is the same answer a fresh
    install gives and the only honest one: `0` here means the window held nothing, not
    that the store was unreachable. There is no skip form because there is nothing to
    skip on — two `unlink`s, no lock and no schema.

    The files are looked up as module globals on every call rather than iterated from a
    tuple, so the test fixture's redirection of the two constants is what actually gets
    deleted. A symlink is passed over rather than unlinked: this store retires two
    specific files that nothing writes any more, so a path that has become a link is not
    one of them, and removing the link would report the store's real target gone while
    leaving it in place.
    """
    count = freed = 0
    cutoff = now - GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS * 86400
    for path in (GROUNDSKEEPER_QUEUE_FILE, GROUNDSKEEPER_WRITES_FILE):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            if path.stat().st_mtime >= cutoff:
                continue
            size = path.stat().st_size
            if apply:
                path.unlink()
            count += 1
            freed += size
        except OSError as e:
            print(f"  ! skip {path.name}: {e}", file=sys.stderr)
    return count, freed


# ---------------------------------------------------------------------------
# automod round residue — the two stores the loop leaves outside the data root
# ---------------------------------------------------------------------------
#
# Every rung above bounds something under `DATA_ROOT`. The self-modification loop
# leaves two things that are not under it and that nothing in this repository has
# ever deleted (#1644, carrying #1037's ruling):
#
#   ~/lloyd-work/<round_id>/   The round's worktree home. `worktree.remove()`
#                              rmtree's it at round close, but a round the gate
#                              refused or a human aborted keeps it, and
#                              `worktree.prune_orphans` is `git worktree prune` plus a
#                              listing — it never removes a directory. Measured at
#                              triage (2026-09-27): 525 MB across 12 dirs, the oldest
#                              (SM_20260910_104045, 272 MB) 17 days past its last
#                              ledger event and unregistered in `git worktree list`.
#   refs/heads/automod/<rid>   The round's branch. `abort()` keeps it deliberately —
#                              "it is the only forensic record of what was attempted" —
#                              and outside a resume nothing has ever deleted one.
#                              Measured: 226 branches at triage, 82 at filing.
#
# `~/.local/state/lloyd-automod/rounds/` is deliberately NOT a store here: #1037's
# ruling keeps the state dirs indefinitely, so `AUTOMOD_STATE_ROUNDS` exists only so a
# test can point at the place and prove an `--apply` left it standing. For its first two
# months the paragraph asserted instead an UNDATED count, #1644's triage figure, which was
# already stale the month it was written and is now the wrong order of magnitude; #4060's
# filing carries it, and this paragraph deliberately does not, because an undated figure
# that is wrong is how an exemption stops being checkable.
#
# Re-measured 2026-11-11 with `ls ~/.local/state/lloyd-automod/rounds/ | wc -l` and `du -sh`:
# 2,662 dirs / 136 MB (119,369,436 B of files under it = 44,842 B/dir; the gap to `du` is
# the directory entries and block rounding, which is the cost that actually matters
# here — the parent directory entry alone is 95,868 B), oldest `SM_20260906_174939`, the
# loop's first day. It is not flattening: `grep -c` over the listing answers 1,211 for
# `SM_202610` and 347 for `SM_202611` in eleven days, so the store turns over the whole of
# that retired count every four weeks, which is how it came to sit at 3.2x it on dirs and
# 5.6x on bytes by the day it was re-measured (#4060). So the hold now carries the shape
# the branch hold below already carries rather than a bare number:
# `STATE_ROUNDS_REOPEN_DIRS` (10,000 dirs, ~3.8x the count above) and
# `STATE_ROUNDS_REOPEN_MB` (500 MB, taken at the branch hold's figure deliberately) are the
# two measurements at which keeping-indefinitely is re-asked, `measure_state_rounds` takes
# them every sweep, and the weekly line prints the live count and bytes beside both bounds.
# Nothing deletes at either figure — this is a held store that is finally being measured,
# not a store that was bounded.

#: Reclaim a settled round's `~/lloyd-work/<round_id>/` directory this many days after
#: that round's newest ledger event (#1037's ruling, as recorded on #1644).
WORKTREE_DIR_MAX_AGE_DAYS = 7
#: Reclaim a `~/lloyd-work/` entry that is NOT a round home this many days after its own
#: mtime (#2099). Measured at triage: 18,287 MiB of the store sat in entries the round rule
#: never reached — `cand-1914` 6074 MiB, `cand2-1914` 6074, `review-1914-clean` 5980, none
#: of them a git worktree at all — against 33 MiB under `SM_*/`, and the report line named
#: them only as `12 not a round id`, which is translucent forever rather than bounded.
#:
#: The horizon is deliberately the SAME as a settled round's, and the argument for that is
#: an ordering one: a round home carries a ledger row dating it and is still kept only 7
#: days as forensics, so an entry with no row, no registration and no live round has a
#: strictly weaker claim to be wanted, and cannot deserve the longer window.
#:
#: Nothing here keys on a scratch SPELLING. `git grep` at triage found no code that creates
#: `cand-1914`, `cand2-1914` or `review-1914-clean` — they are ad-hoc `cp -a` copies of the
#: tree — so a pattern list (`cand-*`, `review-*`, `check-*`) could not cover future
#: spellings, and `review_tools.py:136` writes `review_<label>` while the residue on disk
#: is `review-<label>`, so even the spellings that exist disagree. What bounds an entry is
#: the complement: not the live round, not a registered worktree, no ledger row that could
#: date it, and past this window.
#:
#: Aged on the entry's OWN mtime — the only age a dir with no ledger row has, the same
#: clock the file stores above use — which every create or remove directly inside it
#: refreshes. `tests/conftest.py:223` and `architecture/testing.md:30-31` tell every human
#: and agent to make `~/lloyd-work/check-$$` for test runs, so the store has a permanently
#: self-renewing producer; a `check-$$` cut by `git worktree add` is held by the window at
#: `REGISTERED_DIR_MAX_AGE_DAYS` below, and this one reaches only the abandoned ones.
SCRATCH_DIR_MAX_AGE_DAYS = 7
#: Delete a dir in this store that IS a registered git worktree, past this many days.
#:
#: #3003, and the rail this constant bounds is the one the store's other two windows
#: cannot reach. `SCRATCH_DIR_MAX_AGE_DAYS` above skips every registered path before it
#: ever asks an age, and `automod.worktree.prune_orphans` is `git worktree prune`, which
#: deregisters only a worktree whose working directory is ALREADY gone. The two rules
#: excluded each other's case exactly, and the case between them is the common one: the
#: throwaway checkout `tests/conftest.py:248` cuts with `git worktree add --detach
#: ~/lloyd-work/check-$$ HEAD` and whose `git worktree remove it after` half nobody
#: completes. Measured on 2026-10-18: 38 registered worktrees, 3,191 MiB, mtimes 12-18 d,
#: and `git worktree prune --dry-run --verbose` printing nothing because every working
#: directory still exists. So a forgotten checkout was held by the ref it left in
#: `.git/worktrees/` forever, and the rung's own report line said so honestly
#: (`36 registered`) while having no rule that could act on it.
#:
#: Same horizon as the unregistered one, same argument as above: a registered dir whose
#: producer was told in the same sentence to remove it has a weaker claim to be wanted
#: than a round home, which is kept 7 days as forensics. The registration is what bought
#: it the extra protection, and a registration is a leak marker here, not a reason.
#:
#: Aged on the entry's OWN mtime, as the window above is — so a checkout somebody is
#: still using renews itself and is not reclaimed, which is the whole reason this is a
#: window and not "delete every `check-*`". The 13 dirs that were 1.8-6.6 d old at
#: triage are kept by exactly that, and go on the next tick if their producer never
#: returns.
REGISTERED_DIR_MAX_AGE_DAYS = 7
#: The one name in this store that NO window above may ever age: `~/lloyd-work/.t/`, the
#: per-round child `TMPDIR` root the promotion gate creates for every round it runs
#: (`scripts/automod/gate.py`'s `CHILD_TMP_DIRNAME`, restated here because importing the
#: promotion ladder into a cron-fired sweep is a heavier dependency than one directory
#: name deserves — `test_the_child_tmp_names_are_the_ones_the_gate_declares` pins the two
#: spellings against that file's source instead). #4697.
#:
#: The exemption is written in code, not left to the clock. `.t` is not a round id, so
#: before #4697 the scratch window aged it on its OWN mtime, and that mtime is renewed by
#: every gate run: the container read as `scratch <7d` forever while its children piled up
#: underneath it — 82 of them and 713 MB on 2026-11-29, 59 past the horizon, the oldest 60
#: days, 73 of them carrying no `.owner` and therefore invisible to the gate's own prune
#: too. Aging a container on its own freshness is precisely how a young-but-fat store
#: stays unbounded.
#:
#: The other edge is the dangerous one, and it is why this is an exemption rather than an
#: accident of a busy producer. Pause automod for eight days and `.t`'s mtime goes quiet;
#: the next `--apply` then reached `shutil.rmtree` on the WHOLE container — every other
#: session's scratch and any in-flight gate's `TMPDIR` gone in one call, with no `.owner`
#: read and no registration rail asked first. So this rung descends into the name and never
#: ages it. What the children below it are bounded by is `SCRATCH_DIR_MAX_AGE_DAYS`: the
#: same 7 days their `~/lloyd-work` siblings get, which is the horizon the item asked for.
#:
#: A string and not a `Path`, so the fixture's unredirected-store-root guard
#: (`_unredirected_destructive_paths` in `tests/test_retention_sweep.py`) does not read it
#: as one: the rung builds the path from the `root` it was already handed.
CHILD_TMP_DIRNAME = ".t"
#: The marker file the gate writes inside each child tmpdir naming the round home that
#: owns it — gate.py's `_CHILD_TMP_OWNER`, same source-text guard as above.
_CHILD_TMP_OWNER = ".owner"
#: How many reclaimed `.t` children the report line names before collapsing to `(+N more)`.
#: The count is the number an operator approves; the names are there so a `12 child tmp`
#: can be traced to the round or the scratch that made them, which is the only way this
#: store's residue ever gets attributed instead of just deleted. Same idiom, same reason as
#: `FACTS_QUARANTINE_NAMES_SHOWN`. Eight is the size of the residue's head at filing:
#: `gzwin`, `rev3849`, `retag-replay`, `mut2382`, `redcheck.RX1vXB` and the `1858-*` family
#: accounted for 836 MB of the 916 MB apparent, so one line reaches the whole story on the
#: store as it stands.
CHILD_TMP_NAMES_SHOWN = 8
#: Delete an `automod/<round_id>` branch this many days after the round settled — but
#: only once its tip is an ancestor of `main`, which is the state that says the work is
#: in the tree and is what makes an irreversible delete forensic-safe.
BRANCH_MAX_AGE_DAYS = 30
#: An unreachable tip is HELD and NEVER deleted — settled, not an open question. The
#: branch of a refused or aborted round is the only thing left saying what it attempted,
#: and no age changes that. Measured reason at triage: of the 226 branch tips, 37 are
#: ancestors of `main` and 0 are reachable from `refs/automod/rounds/*` — `squash_onto`
#: keeps the PRE-squash HEAD at the keep-ref while the branch moves to the squashed
#: commit — so the unreachable set is 189 refused and aborted rounds, every one of them
#: a sole record.
#:
#: This age is therefore a REPORTING THRESHOLD, not a deletion horizon: past it the tip
#: is counted (`due_ruling`) and printed, and nothing else happens to it. The delete
#: question reopens only on a measurement — more than 1000 unreachable tips, or a `.git`
#: directory above 500 MB that an unreachable-branch pin is holding open — and the held
#: count on the weekly report line is the series to watch for the first of those. Both
#: bounds are below, and the printed line prints them, so a reader of the report never
#: has to open this file to learn what would change the answer.
BRANCH_UNREACHABLE_HOLD_DAYS = 90
#: Unreachable tips above which the never-delete decision is reopened for measurement,
#: not for an opinion. 189 at triage; 1000 is a headroom of ~5x, chosen because the cost
#: of holding is forensic and the cost of deleting a sole record is unrecoverable.
BRANCH_UNREACHABLE_REOPEN_TIPS = 1000
#: A `.git` above this many MB, with unreachable automod tips in it, is the other
#: measurement that reopens the question: it says the hold is costing the repo itself,
#: which is the only price the 90 d figure was ever standing in for.
BRANCH_UNREACHABLE_REOPEN_GIT_MB = 500
#: Round state dirs above which #1037's keep-indefinitely decision is reopened for
#: measurement, not for an opinion — the same construction as the two bounds above, for
#: the same reason: a hold with no number beside it is re-litigated by whoever notices it
#: first, and a hold with a dated-but-unbounded number is re-litigated by the store.
#:
#: 2,662 dirs at the 2026-11-11 re-measurement, adding ~1,200 a month, so 10,000 is ~3.8x
#: headroom — about six years at the October rate. It is the PRIMARY bound of the pair
#: because what this store costs is directory entries and inodes, not bytes: the parent
#: directory entry measured 95,868 B and each round costs ~43 KB of file bytes, so a byte
#: figure alone is the wrong instrument for it (#4060's whole complaint).
STATE_ROUNDS_REOPEN_DIRS = 10000
#: State rounds above this many MB is the other measurement that reopens the question: the
#: price-the-repo-pays argument again, and deliberately the SAME figure as
#: `BRANCH_UNREACHABLE_REOPEN_GIT_MB`, because at the 44,842 B/dir the store measures today
#: the two bounds are one measurement read twice — 10,000 dirs x 44,842 B = 427 MB, under
#: the 500 MB line — so neither can be passed without the other in sight. MB here is
#: 1,048,576 B over FILE bytes (`_bytes_under`), which reads 113.8 where `du -sh` reads 136
#: at the same instant: the file measure is the smaller of the two, so a `du` re-check at
#: the bound is the honest one, and the dir bound above is the one that carries the hold.
STATE_ROUNDS_REOPEN_MB = 500
#: The ref a branch tip must be an ancestor of to count as landed.
MAIN_REF = "main"
#: Round ids are `SM_<YYYYMMDD>_<HHMMSS>`; the prefix also covers the `SM_TEST`,
#: `SM_T`, `SM_TRIAL`, `SM_SEAM`, `SM_PINS` scratch dirs the loop's own tests leave
#: behind, which is deliberate — they fall into the no-ledger-row bucket below.
ROUND_ID_PREFIX = "SM_"
#: The loop's own branch namespace, spelled as `worktree.py:128` and `:383` spell it.
BRANCH_NAMESPACE = "automod/"
#: Exit status for an `--apply` that refused, the same status the `.lloyd-data-root`
#: refusal at the top of this file exits with.
NOT_PRODUCTION_EXIT = 2


class AutomodStoreUnavailable(RuntimeError):
    """An automod store could not be READ, so its count would mean nothing.

    The same reason `worktree.list_registered` raises instead of returning `[]`:
    a `git` call that failed and a call that came back empty arrive at this rung
    as the same zero, and "nothing is due" is the opposite of "nothing could be
    checked". A rung that cannot read its store says so and deletes nothing.
    """


def _automod_module(name: str):
    """Import one `scripts.automod` helper, or None if this tree cannot give it.

    Imported rather than restated for three rules this file would otherwise
    duplicate: where `~/lloyd-work` is, how a branch is named for a round, and how
    the registered worktrees are read (that reader raises on a failed `git` call,
    which is the behaviour this rung needs and would not get from a local copy).
    Cron and autonomy task #79 run this file with a bare `python3`, and
    `scripts.automod.worktree` / `.state` are stdlib-only, so the import is
    available — but it is not ASSUMED: a tree that cannot give it gets the skip
    note below, never a guessed path.
    """
    try:
        return __import__(f"scripts.automod.{name}", fromlist=["*"])
    except Exception:  # noqa: BLE001 - absence is a state, not a bug
        return None


def _automod_paths() -> dict[str, Path]:
    """Where the loop keeps its state, resolved by the loop's own module.

    `scripts.automod.state` reads `LLOYD_AUTOMOD_STATE` at import, so pointing
    that variable is the sanctioned way to run this sweep against a copy — the
    same shape as `LLOYD_VAULT_ROOT` for the vault-touching rung. Falls back to
    `state.py`'s own formula (`~/.local/state/lloyd-automod`) when the module is
    unavailable, and says which it used by printing the resolved paths.
    """
    state = _automod_module("state")
    if state is not None:
        return {"ledger": Path(state.LEDGER_PATH), "current": Path(state.CURRENT_PATH),
                "rounds": Path(state.ROUNDS_DIR)}
    root = Path(os.environ.get("LLOYD_AUTOMOD_STATE",
                               Path.home() / ".local" / "state" / "lloyd-automod"))
    return {"ledger": root / "promotions.jsonl", "current": root / "current.json",
            "rounds": root / "rounds"}


def _automod_work_root() -> Path:
    """`~/lloyd-work`, by `scripts.automod.worktree.WORK_ROOT` — not a copy of it."""
    worktree = _automod_module("worktree")
    if worktree is not None:
        return Path(worktree.WORK_ROOT)
    return Path.home() / "lloyd-work"


_paths = _automod_paths()

#: The round worktree homes. Named `_ROOT`, not `_DIR`, for the honest reason: it is
#: not under `DATA_ROOT`, so it must not be swept into the set
#: `test_the_one_resolution_owns_every_directory_the_sweep_touches` holds to that root.
#: `tests/test_retention_sweep.py`'s fixture redirects it anyway — its guard is
#: name-blind and every `Path` in here is a delete target by default.
AUTOMOD_WORK_ROOT = _automod_work_root()
#: The loop's append-only audit trail — the only thing that says when a round settled.
AUTOMOD_LEDGER = _paths["ledger"]
#: Which round is landing RIGHT NOW. Deleted at settle, so a missing file means no
#: round is in flight, not that the check was skipped.
AUTOMOD_CURRENT = _paths["current"]
#: The state dirs the ruling keeps indefinitely. Not a store: no rung writes here, and
#: a test holds this path to prove `--apply` walked past it.
AUTOMOD_STATE_ROUNDS = _paths["rounds"]
#: The checkout whose refs the branch arm may delete from. Separate from the tree this
#: script was loaded from on purpose: `_TREE` is a sys.path detail and the
#: `tests/test_retention_sweep.py` fixture guard enumerates module `Path` constants, so
#: the one place a `git branch -D` can be aimed has to be enumerable by that guard.
#: Defaulting it to the tree the script lives in is the production behaviour — the
#: groundskeeper runs from the live checkout, which is exactly the case the guard below
#: admits and no other.
AUTOMOD_REPO = Path(_TREE)


def automod_rung_refusal(tree: Path | None = None) -> str | None:
    """Why the automod rungs must not run from this tree, or None if they may.

    The hazard is specific: a round's worktree shares the LIVE repository's refs, so a
    `git branch -D` issued from inside a gate removes production branches — and unlike
    every file store above, there is no data root between this rung and the thing it
    destroys. So the rung runs only where the code tree IS the production checkout,
    decided by the same two predicates `app.data_root.resolve_data_root` uses for that
    word (the tree equals `<passwd home>/lloyd`, and it is not a linked worktree),
    called through the module so `LLOYD_DATA`-style test redirection reaches them.

    Returned as a sentence naming both trees because the refusal is the report line: an
    operator who ran `--apply` from a sandbox has to be able to see, from the line
    alone, which root it declined.
    """
    here = _TREE if tree is None else Path(tree)
    production = _DATA_ROOT_MODULE.live_checkout()
    if _DATA_ROOT_MODULE.tree_is_worktree(here):
        return (f"REFUSED: this sweep is running from {here}, a linked git worktree, "
                f"not the production checkout {production} — its refs are the live "
                f"repo's, so no branch or round directory was touched")
    if here.resolve() != Path(production).resolve():
        return (f"REFUSED: this sweep is running from {here}, not the production "
                f"checkout {production} — no branch or round directory was touched")
    return None


def _settle_times(ledger: Path) -> dict[str, float]:
    """`round_id` -> seconds-since-epoch of that round's NEWEST ledger event.

    Newest, not first: a round that was gated twice or resumed has several events, and
    the age that matters for "is this residue still wanted" is when the loop last
    touched it. A row with no numeric `ts` falls back to its `created_at` ISO stamp; a
    row with neither, or an undecodable line, is skipped rather than guessed at — the
    ledger is append-only under a lock and this rung must not be the reason a
    malformed line becomes an age.
    """
    out: dict[str, float] = {}
    try:
        text = ledger.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        rid = row.get("round_id")
        if not isinstance(rid, str) or not rid:
            continue
        seconds = row.get("ts")
        if not isinstance(seconds, (int, float)):
            seconds = _iso_seconds(row.get("created_at"))
        if seconds is None:
            continue
        if seconds > out.get(rid, float("-inf")):
            out[rid] = float(seconds)
    return out


def _iso_seconds(value) -> float | None:
    """Seconds for the ledger's `created_at` form, or None if it is not one."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _current_round(current: Path) -> str | None:
    """The round `current.json` names, or None when no round is in flight."""
    try:
        doc = json.loads(current.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rid = doc.get("round_id") if isinstance(doc, dict) else None
    return rid if isinstance(rid, str) and rid else None


def _bytes_under(dir: Path) -> int:
    """Total file size under `dir`, following no symlink and never raising.

    Called on directories a rung has already decided to remove — the walk is bounded by
    what a reclaim was going to delete anyway — and on one store it only measures:
    `measure_state_rounds` below, which walks the held `rounds/` dirs to print their size
    and never hands the number to a delete.
    """
    total = 0
    for root, _dirs, files in os.walk(dir):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


def _registered_under(dir: Path, registered: list[str]) -> list[str]:
    """The registered paths at or under `dir`, spelled as `git worktree list` printed
    them.

    `_names_registered` is this filtered to a boolean; the reclaim needs the paths
    themselves, because `git worktree remove` is addressed by the string git printed and
    NOT by anything derived from the directory it is standing next to. #3003's hazard:
    `~/lloyd/.git/worktrees/` holds an admin dir literally named `lloyd`, and it belongs
    to a worktree under `~/.cache/`, not to the main checkout (a main working tree has no
    admin dir). A rule keyed to `.git/worktrees/*` names, or to a basename regex, aims at
    the wrong tree; a rule keyed to the path string cannot.

    Both sides go through `realpath` because the round layout is a symlink farm by design
    (`worktree.ensure_round_home` links into the live tree), and a registered path spelled
    through a link would otherwise read as "not registered" while the worktree is live —
    the one mistake this guard exists to make impossible.
    """
    real = Path(os.path.realpath(dir))
    return [path for path in registered
            if (candidate := Path(os.path.realpath(path))) == real
            or real in candidate.parents]


def _names_registered(dir: Path, registered: list[str]) -> bool:
    """Whether `git worktree list` named any path at or under `dir`."""
    return bool(_registered_under(dir, registered))


def _remove_registered_worktrees(repo: Path, paths: list[str]) -> tuple[int, str]:
    """Take a forgotten checkout's registration WITH its directory. (#3003 clause 2)

    Runs the trio `workers/sources/arch_review.py::remove_worktree` runs per
    registration, through `automod.worktree`'s own `git`/`prune` helpers: `git worktree
    remove --force` on the path `git worktree list` printed, then `rmtree` ONLY if the
    directory survives that, then `git worktree prune`. Neither `worktree.remove` nor
    `prune_orphans` can stand in: `remove` takes a round id and derives the path from the
    round layout (a `check-$` has no round id), and `prune_orphans` only deregisters a
    worktree whose working dir is ALREADY gone — which is exactly what a live `check-*`
    is not, so `git worktree prune --dry-run` printed nothing over all 38 of them. A bare `shutil.rmtree` is precisely what this rule must not do:
    it frees the bytes and leaves `.git/worktrees/<name>/` behind, so `git worktree list`
    still names a tree that is not there and the store's byte count is bounded while its
    registration count is not.

    `--force` is what makes the common case work — a `check-$` a test run left behind is
    full of untracked files, and plain `git worktree remove` refuses those ("contains
    untracked files (use 'force' if sure)"). It is NOT what makes this safe: a refusal
    still falls through to the `rmtree`, and nothing is counted as gone until the re-list
    below stops naming the path. Measured and recorded on #3003: dropping `--force` from
    the call keeps `tests/test_retention_sweep.py -k registration` green, so the re-list
    is what pins this rule, not the flag.

    Returns `(gone, why)` — how many of `paths` are ABSENT from a fresh `git worktree
    list` afterwards (read back, not assumed from the subprocess exit code) and the first
    failure verbatim.
    """
    worktree = _automod_module("worktree")
    if worktree is None:
        return 0, ("scripts.automod.worktree is not importable from this tree, so a "
                   "registered worktree cannot be removed safely")
    wanted = {os.path.realpath(p) for p in paths}
    why = ""
    for path in paths:
        try:
            r = worktree.git(repo, "worktree", "remove", "--force", str(path))
            if r.returncode != 0 and Path(path).is_dir():
                why = why or (f"{path}: git worktree remove --force said "
                              f"{(r.stderr or r.stdout or '').strip()[:160]}")
            # git takes the tree and its registration together; the rmtree only mops up
            # a directory git refused to remove, and that refusal is already recorded.
            if Path(path).is_dir():
                shutil.rmtree(path, ignore_errors=True)
        except Exception as exc:  # a git failure here is reported, never swallowed
            why = why or f"{path}: {exc}"
    try:
        worktree.prune(repo)
    except Exception as exc:
        why = why or f"git worktree prune failed: {exc}"
    try:
        left = {os.path.realpath(p) for p in worktree.list_registered(repo)}
    except Exception as exc:
        return 0, why or f"the registration re-list after removing failed: {exc}"
    gone = len(wanted - left)
    if not why and gone != len(wanted):
        why = f"{len(wanted) - gone} of {len(wanted)} registration(s) still listed"
    return gone, why


def _registered_worktrees(repo: Path) -> list[str]:
    """The loop's own reader, which raises rather than returning `[]` on a failed read."""
    worktree = _automod_module("worktree")
    if worktree is None:
        raise AutomodStoreUnavailable(
            "scripts.automod.worktree is not importable from this tree, so the "
            "registered worktrees cannot be read")
    try:
        return list(worktree.list_registered(repo))
    except Exception as exc:  # WorktreeListUnavailable and any git failure
        raise AutomodStoreUnavailable(str(exc)) from exc


# --------------------------------------------------------------------------
# The credential rail on the work root's LOOSE files (#4463)
# --------------------------------------------------------------------------

#: Where the aggregator's request credential lives is that module's fact, not this
#: script's: `agent_mcp/aggregator_auth.py` owns the path, publishes the value once, and
#: documents `LLOYD_MCP_TOKEN_FILE` as the way to move it. Held as the resolver OBJECT —
#: the same shape `test_the_sweep_imports_the_resolver_instead_of_restating_it` holds
#: the data-root trio — so a redirect there redirects this rail too and the file's own
#: name appears nowhere in this one. `#1415`'s lesson restated for a new file: the
#: failure was never a wrong constant, it was a second implementation of where things
#: live, and a literal here would keep matching a file nobody uses while the real
#: credential moved, then report a tightened store.
#:
#: `None` is not a crash. This script runs under a bare `python3` from cron and from
#: autonomy task #79, and the credential is a nice-to-have needle there: the header
#: literal below still decides the match, and the run says which half it had (#4463).
try:
    from agent_mcp.aggregator_auth import AUTH_HEADER as _AGG_AUTH_HEADER
    from agent_mcp.aggregator_auth import token_path as _aggregator_token_path
except Exception:  # noqa: BLE001 - no-venv invocation is the expected path
    _AGG_AUTH_HEADER = "X-Lloyd-Aggregator-Token"
    _aggregator_token_path = None


def _credential_needles() -> tuple[list[bytes], str]:
    """The byte strings that mark a scratch file as carrying the aggregator credential.

    Two needles, and the difference between them is the reason for both. The header
    literal is the durable one: a file that prints the header the aggregator requires is
    carrying the secret beside it, and it stays a marker after that secret moves. The
    credential value is the wider one — it catches a file that names the secret without
    naming the header — and it exists only while the token file can be read.

    The value is READ, never published. `read_token(publish=True)` mints a credential
    when the file is absent, so a retention sweep that called it would create a secret
    the aggregator never agreed to and refuse every tool call in the product over it.

    Returns `(needles, why)`, where `why` is the reason the credential half is missing
    and is empty when it is not.
    """
    needles = [_AGG_AUTH_HEADER.encode("utf-8")]
    if _aggregator_token_path is None:
        return needles, ("agent_mcp.aggregator_auth was not importable from this tree, "
                         "so the header literal alone decided the match")
    path = _aggregator_token_path()
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return needles, (f"the credential file {path} is unreadable "
                         f"({exc.strerror or type(exc).__name__}), so the header literal "
                         "alone decided the match")
    if not value:
        return needles, (f"the credential file {path} is empty, so the header literal "
                         "alone decided the match")
    needles.append(value.encode("utf-8"))
    return needles, ""


def _bytes_contain(path: Path, needles: list[bytes], chunk: int = 1 << 20) -> bool:
    """Whether any needle appears anywhere in `path`'s bytes.

    Chunked rather than `read_bytes()` because this runs over every loose file at the top
    of the work root on a machine that is also hosting the model: the largest thing the
    walk finds must not be what a retention sweep allocates. The carried tail is the
    longest needle, so a credential straddling a chunk boundary is a hit rather than a
    miss — and a miss there is exactly the leaked copy left group-readable.

    A file that cannot be read is not a match. `unreadable by us` and `carrying a secret`
    are different facts, and the one that would justify reaching for a chmod here is not
    established by an error.
    """
    tail_len = max((len(n) for n in needles), default=1) - 1
    tail = b""
    try:
        with path.open("rb") as fh:
            while True:
                buf = fh.read(chunk)
                if not buf:
                    return False
                window = tail + buf
                if any(n in window for n in needles):
                    return True
                tail = window[-tail_len:] if tail_len else b""
    except OSError:
        return False


def _owner_claims_round(child: Path, work_root: Path) -> bool:
    """Whether a child tmpdir's `.owner` marker still claims it for a round (#4697).

    True — and therefore never reclaimed at any age — in three states:

    * the marker names a directory inside `work_root`: that round's home is on disk, so
      the round is live or its forensics have not yet been reclaimed, and either way its
      `TMPDIR` is somebody's;
    * the marker exists but cannot be read: the gate writes exactly one line, so a
      permission error or an IO fault is not evidence that the round is gone. The gate's
      own prune reads an unreadable marker the same way (`gate.py`'s
      `continue  # no owner file: not ours to judge`), and a sweep that deletes harder
      than the producer would be the worse of the two guards;
    * the marker exists and is empty, which is the same partial-write case.

    False — so the child is judged by its own age like an owner-less one — when there is
    no marker at all, or it names a path that is gone, or a path OUTSIDE `work_root`.
    The containment half matters on this box specifically: a marker written before the
    two roots moved under `~/lloyd-data`, or by a checkout with a different `$HOME`,
    names a directory that exists somewhere and means nothing here, and without the
    check it would pin a stale tmpdir forever.
    """
    marker = child / _CHILD_TMP_OWNER
    if not marker.is_file():
        return False
    try:
        owner = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return True
    if not owner:
        return True
    claimed = Path(owner)
    try:
        return claimed.is_dir() and work_root.resolve() in claimed.resolve().parents
    except OSError:
        return False


def _sweep_child_tmpdirs(child_root: Path, *, work_root: Path, apply: bool,
                         now: float, registered: list[str]) -> dict:
    """Bound the automod gate's per-round child `TMPDIR` root, one level deep (#4697).

    Called for `~/lloyd-work/.t/` and for nothing else: the container is exempt from every
    window in this store (see `CHILD_TMP_DIRNAME`), and what the windows could not reach
    were its children. Each direct child is judged by the SAME clock its `~/lloyd-work`
    siblings use — its own mtime against `SCRATCH_DIR_MAX_AGE_DAYS` — with one rail asked
    first, the one the producer leaves for it: a child whose `.owner` marker still claims
    it for a round home that exists is kept whatever its age, so a live round, a round
    that settled yesterday, and the gate's own in-flight `TMPDIR` can never be taken from
    under it. A child whose marker names a gone round home is reclaimed at exactly the age
    an owner-less one is, which is the whole of the bound: the 73 owner-less children
    measured at filing, 836 MB of the store's 916.

    Nothing here keys on a name. The gate writes 10-hex children and refuses to delete any
    other spelling (`_drop_child_tmpdir`'s pattern, which #4697 deliberately leaves
    alone — a gate should not be deleting scratch it did not make), but 68 of the children
    measured at filing were ad-hoc agent spellings (`gzwin`, `rev3849`, `retag-replay`,
    `1858-base`), so a hex-only rule would leave the store exactly as unbounded as it is
    now. What bounds a child is age plus the absence of an owner claim, the same complement
    the scratch window above uses.

    Every non-directory is passed over WITHOUT being counted or touched, which is a
    deferral rather than an oversight: #4463's credential mode-tightening rail reads only
    top-level entries of the work root and never enters here, and whether the loose files
    at the top of `.t` ride 'tighten the mode, never delete' or the temp-dir rule is a
    ruling #4697 owes, not a clause it settled.

    Returns the counts and the reclaimed names `_worktree_line` prints; `reclaimed` is the
    caller's to fold into its own total, because one report line covers both levels of this
    store.
    """
    out = {"child_tmp_reclaimed": 0, "child_tmp_kept": 0, "child_tmp_owner": 0,
           "registered": 0, "bytes": 0, "failed": 0, "why": "", "child_tmp_names": []}
    try:
        children = sorted(child_root.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        # An unreadable root must not answer as an empty one — `0 reclaimed` here would
        # read as "the bound held" over a store this rung never saw (#1644's `skip` rule,
        # carried to the descent).
        out["failed"] += 1
        out["why"] = f"{child_root.name}: unreadable: {exc}"
        return out
    cutoff = now - SCRATCH_DIR_MAX_AGE_DAYS * 86400
    for child in children:
        try:
            if child.is_symlink() or not child.is_dir():
                continue
            if _registered_under(child, registered):
                # Rarest bucket here and still the rail that must come first: a
                # registration is a checkout `git` believes in, and `rmtree` would leave
                # the admin dir behind (#3003's hazard) whatever the temp-dir rule says.
                out["registered"] += 1
                continue
            if _owner_claims_round(child, work_root):
                out["child_tmp_owner"] += 1
                continue
            if child.stat().st_mtime > cutoff:
                out["child_tmp_kept"] += 1
                continue
            size = _bytes_under(child)  # measured while it still exists
            if apply:
                try:
                    shutil.rmtree(child)
                except OSError as exc:
                    print(f"  ! skip {child_root.name}/{child.name}: {exc}",
                          file=sys.stderr)
                    out["failed"] += 1
                    out["why"] = out["why"] or f"{child.name}: {exc}"
                    continue
            out["child_tmp_reclaimed"] += 1
            out["bytes"] += size
            out["child_tmp_names"].append(child.name)
        except OSError as exc:
            print(f"  ! skip {child_root.name}/{child.name}: {exc}", file=sys.stderr)
            out["failed"] += 1
            out["why"] = out["why"] or f"{child.name}: {exc}"
    return out


def sweep_automod_worktrees(apply: bool, now: float, *, work_root: Path | None = None,
                            ledger: Path | None = None, current: Path | None = None,
                            repo: Path | None = None,
                            registered: list[str] | None = None) -> dict:
    """Reclaim `~/lloyd-work/` entries: a round home past its settle time, scratch past mtime.

    Three windows, one store. A name matching `ROUND_ID_PREFIX` is a round the ledger should
    be able to date, so it is aged on its newest `promotions.jsonl` event and kept at any
    age when no row exists (#1644's clause 3). Every other entry — the `cp -a` copies, the
    probe dirs, the pruned `check-$$` worktrees — has no row to date it by and is aged on
    its own mtime past SCRATCH_DIR_MAX_AGE_DAYS (#2099). A registered non-round entry got no
    window at all until #3003 and is now aged on the same clock past
    REGISTERED_DIR_MAX_AGE_DAYS; see that constant for why the registered rail was never the
    bound it was described as. The rails are asked of EVERY name, round-spelled or not,
    BEFORE any window is: the round `current.json` names, an `SM_` home the ledger can date,
    and `~/lloyd` itself are kept whatever their age, and a registration inside the
    registration window is kept as a renewing producer.

    The rails come first, and in that order, because the failure they each prevent is
    different: reclaiming the in-flight round's home destroys a gate mid-run, and reclaiming
    a registered worktree deletes a checkout `git` still believes in — `base1961` is exactly
    that case on the live box and is not `SM_`-prefixed, which is the bug in the old prefix
    test that short-circuited both rails for it before either was consulted.

    One name is taken out of all three windows by hand: `CHILD_TMP_DIRNAME`, the gate's
    child `TMPDIR` root. It is not a round and has no ledger row, so the scratch window
    used to age the CONTAINER on its own mtime, which every gate run renews — the store
    printed `scratch <7d` over 713 MB while 59 of its 82 children sat past the horizon and
    nothing descended (#4697). Asking an age of a directory a live producer renews is the
    shape of an unbounded store; the failure in the other direction is worse still, because
    a paused automod lets that mtime go quiet for eight days and the next `--apply`
    `rmtree`s the whole root with other sessions' scratch inside it. So the rung now
    descends one level into that name and bounds the CHILDREN by the same window their
    siblings get, and the container is never itself a candidate. See
    `_sweep_child_tmpdirs` for the owner rail it asks before any age.

    Returns the counts the report line prints, with `skip` non-empty when the store
    could not be read at all. The keys are each a NAMED outcome, because the failure
    this rung has to avoid is a `0 reclaimed` that means four different things:

      reclaimed        directories removed (under `--apply`) or due for removal (dry run)
      reclaimed_rounds   ... of those, the ones dated by a ledger row
      reclaimed_scratch  ... of those, the non-round entries aged on mtime (#2099)
      bytes            their total file size
      young          a round settled inside the horizon — kept, still recent forensics
      untracked      NO ledger row, so no settle time — never deleted (clause 3)
      scratch_kept   a non-round entry inside the window — kept, its mtime says used
      registered     kept by a registration: the round layout (any age), or a non-round
                     checkout renewed inside REGISTERED_DIR_MAX_AGE_DAYS (#3003)
      deregistered   a registered NON-round entry past that window — removed under
                     `--apply`, due for removal in a dry run, exactly like
                     `reclaimed_scratch` above it, and never counted in `registered`
                     because it is not being kept
      child_tmp_reclaimed
                     a child of the gate's `~/lloyd-work/.t/` root past the scratch window
                     with nothing claiming it — removed under `--apply`, due for removal in
                     a dry run, counted in `reclaimed` and in `bytes`, and printed inside
                     the reclaimed split as `child tmp`. NOT counted in
                     `reclaimed_rounds`/`reclaimed_scratch`/`deregistered`, so those three
                     plus this one still sum to `reclaimed` (#4697)
      child_tmp_kept a `.t` child inside the scratch window — kept, its mtime says used
      child_tmp_owner a `.t` child its `.owner` marker still claims for a round — kept at
                     any age, which is what stops a live or just-settled round losing the
                     `TMPDIR` its gate is writing into
      live           the round `current.json` names — never deleted, any age
      not_a_dir      a symlink or a plain file — never REMOVED by this rung, at any age;
                     a plain file's MODE may still be tightened below (#4463)
      credential_tightened   a loose top-level file whose bytes carry the aggregator
                     credential, set to mode 0600 under `--apply` or due for it in a dry
                     run — counted in BOTH modes, like `deregistered` above it, because
                     an operator approves `--apply` against these numbers. Never a
                     deletion: these same loose files are other sessions' in-flight
                     patches and logs (#4463)
      failed         `git worktree remove` refused, `rmtree` or the age read refused
                     (permissions, a busy mount); `why` carries the first reason verbatim
    """
    root = Path(work_root if work_root is not None else AUTOMOD_WORK_ROOT)
    times = _settle_times(Path(ledger if ledger is not None else AUTOMOD_LEDGER))
    live = _current_round(Path(current if current is not None else AUTOMOD_CURRENT))
    out = {"reclaimed": 0, "reclaimed_rounds": 0, "reclaimed_scratch": 0, "bytes": 0,
           "young": 0, "untracked": 0, "scratch_kept": 0, "registered": 0, "live": 0,
           "deregistered": 0,
           "child_tmp_reclaimed": 0, "child_tmp_kept": 0, "child_tmp_owner": 0,
           "child_tmp_names": [],
           "not_a_dir": 0, "failed": 0, "credential_tightened": 0, "skip": "", "why": ""}
    if not root.is_dir():
        return out
    if registered is None:
        try:
            registered = _registered_worktrees(Path(repo if repo is not None else _TREE))
        except AutomodStoreUnavailable as exc:
            out["skip"] = f"SKIPPED (registered worktrees unreadable: {exc})"
            return out
    cutoff = now - WORKTREE_DIR_MAX_AGE_DAYS * 86400
    scratch_cutoff = now - SCRATCH_DIR_MAX_AGE_DAYS * 86400
    reg_cutoff = now - REGISTERED_DIR_MAX_AGE_DAYS * 86400
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        out["skip"] = f"SKIPPED ({root} unreadable: {exc})"
        return out
    # Resolved once, above the walk: this is one fact about the box (what a credential
    # copy looks like), not one fact per entry, and a store with 100 loose files must not
    # read the token 100 times. Computed AFTER the two skip returns above, so a store
    # this rung could not read also does not get its credential file opened.
    needles, needles_why = _credential_needles()
    for dir in entries:
        try:
            if dir.is_symlink() or not dir.is_dir():
                # A non-directory used to be the end of this entry's story at ANY age,
                # and that is how a 317-byte copy of the live aggregator credential sat in
                # this store at mode 644 for six weeks while the sweep printed `1 not a
                # directory` over it (#4463). Tighten the mode; never remove the file —
                # the loose files here are other sessions' in-flight patches, probe
                # scripts and logs, and a rail that deleted them to fix one leak would be
                # the worse bug. A symlink is skipped outright because `chmod` FOLLOWS
                # one: tightening through it would edit another session's file outside the
                # work root by way of a name inside it. And a file already at 0600 is not
                # counted, so the bucket is work outstanding rather than a headcount of
                # correct files that would name the same one every night forever.
                if not dir.is_symlink():
                    try:
                        mode = dir.stat().st_mode
                        if mode & 0o077 and _bytes_contain(dir, needles):
                            if apply:
                                # Owner bits are carried over, not reset to 6: this is
                                # `chmod -R go-rwx`, not `chmod 600`. The measured
                                # resident here is a 0644 JSON dump, for which the two
                                # spellings are the same 0600 — but a 0755 probe script
                                # that prints the header must come out 0700, because
                                # taking its execute bit away would be a second mutation
                                # this rail was never asked to make to another session's
                                # file, and the one that WAS asked for is reversible.
                                dir.chmod(mode & ~0o077)
                            out["credential_tightened"] += 1
                    except OSError as exc:
                        print(f"  ! skip {dir.name}: {exc}", file=sys.stderr)
                        out["failed"] += 1
                out["not_a_dir"] += 1
                continue
            if dir.name == CHILD_TMP_DIRNAME:
                # Handled here, ahead of every window and every rail below, because this
                # is the one name in the store that must never be aged at all — and the
                # one whose contents no window could reach while it stood (#4697). Ask
                # the container nothing; descend instead.
                kids = _sweep_child_tmpdirs(dir, work_root=root, apply=apply, now=now,
                                            registered=registered)
                for key in ("child_tmp_reclaimed", "child_tmp_kept", "child_tmp_owner",
                            "registered", "bytes", "failed"):
                    out[key] += kids[key]
                out["child_tmp_names"] += kids["child_tmp_names"]
                out["reclaimed"] += kids["child_tmp_reclaimed"]
                out["why"] = out["why"] or kids["why"]
                continue
            if live is not None and dir.name == live:
                out["live"] += 1
                continue
            under = _registered_under(dir, registered) if registered else []
            if under:
                # The registered rail used to be an unconditional `continue`, and that
                # is what made the store unbounded (#3003): a `check-$$` cut by
                # `git worktree add` IS a registration, so it was kept at any age,
                # while `git worktree prune` reaches only dirs already gone — two
                # rails each excluding the other's case. What the other rails still
                # need protected here is the round layout; everything else is now
                # bounded by REGISTERED_DIR_MAX_AGE_DAYS.
                if dir.name.startswith(ROUND_ID_PREFIX):
                    # A round home is dated by its ledger row, which is the more
                    # specific fact, and clause 3 keeps it protected however
                    # registered it is. The live round never reaches here at all.
                    out["registered"] += 1
                    continue
                try:
                    mtime = dir.stat().st_mtime
                except OSError:
                    mtime = 0.0
                if mtime > reg_cutoff:
                    out["registered"] += 1  # renewed by use; its producer may return
                    continue
                entry_bytes = _bytes_under(dir)  # measured while it still exists
                if apply:
                    gone, why = _remove_registered_worktrees(repo, under)
                    if gone < len(under):
                        out["failed"] += 1
                        out["why"] = out["why"] or f"{dir.name}: {why}"
                        continue
                    shutil.rmtree(dir, ignore_errors=True)
                # Counted in BOTH modes, the way the scratch rail counts a due entry:
                # `reclaimed` means "removed (--apply) or due for removal (dry run)",
                # so a dry run printing `0 reclaimed, 0.0 MiB freed` for a pending
                # deregistration would contradict its own key list and print one state
                # as two different lines.
                out["deregistered"] += 1
                out["reclaimed"] += 1
                out["bytes"] += entry_bytes
                continue
            # Both rails have now been answered for this name, whatever it is spelled
            # like. What the name still decides below is only WHICH age can date it: a
            # round id has a ledger row to be dated by, and nothing else does.
            due_round = False
            due_scratch = False
            if dir.name.startswith(ROUND_ID_PREFIX):
                settled = times.get(dir.name)
                if settled is None:
                    out["untracked"] += 1
                    continue
                if settled > cutoff:
                    out["young"] += 1
                    continue
                due_round = True
            elif dir.stat().st_mtime > scratch_cutoff:
                out["scratch_kept"] += 1
                continue
            else:
                due_scratch = True
            size = _bytes_under(dir)
            if apply:
                try:
                    shutil.rmtree(dir)
                except OSError as exc:
                    print(f"  ! skip {dir.name}: {exc}", file=sys.stderr)
                    out["failed"] += 1
                    continue
            out["reclaimed"] += 1
            out["reclaimed_rounds"] += 1 if due_round else 0
            out["reclaimed_scratch"] += 1 if due_scratch else 0
            out["bytes"] += size
        except OSError as exc:
            print(f"  ! skip {dir.name}: {exc}", file=sys.stderr)
            out["failed"] += 1
    # The credential reason is folded in LAST and with the rung's own `or` idiom, so it
    # can never shadow a real failure's verbatim reason above it: `why` is documented as
    # "the first reason", and a report that read `1 FAILED to remove (the credential file
    # is unreadable)` would send an operator to the wrong store. When nothing failed, it
    # is the only reason there is, and this is the one place a reader learns the rail ran
    # with half its needles.
    out["why"] = out["why"] or needles_why
    return out


def _branch_tips(repo: Path) -> dict[str, str]:
    """Every `automod/*` branch and its tip, in one `for-each-ref` call.

    Raises when the read fails: an empty dict from a failed call and an empty dict
    from a repo with no automod branches look identical, and the first one must not
    arrive as `0 deleted`.
    """
    worktree = _automod_module("worktree")
    if worktree is None:
        raise AutomodStoreUnavailable(
            "scripts.automod.worktree is not importable from this tree, so its "
            "`git` runner is unavailable")
    # `refs/heads/` is prefixed here and not inside the constant: `BRANCH_NAMESPACE`
    # is how a branch is NAMED (`automod/<round_id>`, the spelling `worktree.py` uses
    # in `git branch -D`), and the test below asserts the enumerated names against
    # that spelling. The full ref path is this call's business.
    r = worktree.git(repo, "for-each-ref", "--format=%(refname:lstrip=2)\t%(objectname)",
                     f"refs/heads/{BRANCH_NAMESPACE.rstrip('/')}/")
    if r.returncode != 0:
        raise AutomodStoreUnavailable(
            f"git -C {repo} for-each-ref failed rc={r.returncode}: "
            f"{(r.stderr or '').strip()[:200]}")
    tips: dict[str, str] = {}
    for line in r.stdout.splitlines():
        name, _, sha = line.partition("\t")
        if name.startswith(BRANCH_NAMESPACE) and sha:
            tips[name] = sha.strip()
    return tips


def _commits_reachable_from(repo: Path, ref: str) -> set[str]:
    """Every commit reachable from `ref`, in one call.

    Membership in this set IS `git merge-base --is-ancestor <tip> main`, and
    `tests/test_retention_sweep.py` asserts it against that very command for every
    seeded branch rather than trusting the equivalence. One `rev-list` is 1,638 lines
    and 6 ms on this repository against one `merge-base` per branch (233 at triage);
    the reason it is worth a pinned test instead of the loop of calls is that the
    command names the predicate, so a change here that broke the identity could not
    pass unnoticed.
    """
    worktree = _automod_module("worktree")
    if worktree is None:
        raise AutomodStoreUnavailable("scripts.automod.worktree is unavailable")
    r = worktree.git(repo, "rev-list", ref)
    if r.returncode != 0:
        raise AutomodStoreUnavailable(
            f"git -C {repo} rev-list {ref} failed rc={r.returncode}: "
            f"{(r.stderr or '').strip()[:200]}")
    return {line.strip() for line in r.stdout.splitlines() if line.strip()}


def sweep_automod_branches(apply: bool, now: float, *, ledger: Path | None = None,
                           current: Path | None = None, repo: Path | None = None,
                           work_root: Path | None = None,
                           registered: list[str] | None = None,
                           main_ref: str = MAIN_REF) -> dict:
    """Delete `automod/<round_id>` past BRANCH_MAX_AGE_DAYS when its tip is in main.

    The tip condition is the whole safety story: branch deletion is irreversible, and
    an ancestor of `main` is a round whose content is in the tree, so the branch is
    scaffolding. An unreachable tip is held and counted (`held_unreachable`, of which
    `due_ruling` are past BRANCH_UNREACHABLE_HOLD_DAYS) and NEVER deleted: for a refused
    or aborted round that branch is the only record of what was attempted, which is a
    settled decision rather than this rung's call to re-litigate. `due_ruling` is a
    reporting count over a threshold, and the two measurements that would reopen the
    question — `BRANCH_UNREACHABLE_REOPEN_TIPS` and `BRANCH_UNREACHABLE_REOPEN_GIT_MB` —
    are recorded at their constants and printed on the report line; this rung acts on
    neither of them.

    Same named-outcome shape as the worktree rung, plus `deleted`/`failed` for the
    `git branch -D` itself, whose exit status is checked by `worktree.delete_branch`
    and a refusal is counted, never ignored.
    """
    root = Path(work_root if work_root is not None else AUTOMOD_WORK_ROOT)
    here = Path(repo if repo is not None else _TREE)
    times = _settle_times(Path(ledger if ledger is not None else AUTOMOD_LEDGER))
    live = _current_round(Path(current if current is not None else AUTOMOD_CURRENT))
    out = {"deleted": 0, "young": 0, "held_unreachable": 0, "due_ruling": 0,
           "untracked": 0, "registered": 0, "live": 0, "failed": 0, "skip": ""}
    try:
        tips = _branch_tips(here)
        reachable = _commits_reachable_from(here, main_ref)
        if registered is None:
            registered = _registered_worktrees(here)
    except AutomodStoreUnavailable as exc:
        out["skip"] = f"SKIPPED ({exc})"
        return out
    delete_cutoff = now - BRANCH_MAX_AGE_DAYS * 86400
    hold_cutoff = now - BRANCH_UNREACHABLE_HOLD_DAYS * 86400
    for branch, tip in sorted(tips.items()):
        rid = branch[len(BRANCH_NAMESPACE):]
        if live is not None and rid == live:
            out["live"] += 1
            continue
        if _names_registered(root / rid, registered):
            out["registered"] += 1
            continue
        settled = times.get(rid)
        if settled is None:
            out["untracked"] += 1
            continue
        if settled > delete_cutoff:
            out["young"] += 1
            continue
        if tip not in reachable:
            out["held_unreachable"] += 1
            if settled <= hold_cutoff:
                out["due_ruling"] += 1
            continue
        if apply:
            worktree = _automod_module("worktree")
            if worktree is None or not worktree.delete_branch(here, branch):
                print(f"  ! skip {branch}: git branch -D refused", file=sys.stderr)
                out["failed"] += 1
                continue
        out["deleted"] += 1
    return out


# --------------------------------------------------------------------------
# workers.db — the queue's own run history
# --------------------------------------------------------------------------

def _resolve_workers_db() -> Path:
    """The queue's database, resolved by the queue's own rule.

    Imported from `workers.queue.configured_db_path` rather than restated: that
    function folds in `config.yaml`'s `workers.db_path` and the data-root move, and
    a second rule written here would prune whichever file the literal points at
    while the queue kept writing somewhere else — a sweep that reports "3 deleted"
    about a database nobody reads is worse than one that never runs.

    Falls back to `DATA_ROOT / "workers.db"` when the import is unavailable. That is
    the common case this script is written for — cron and autonomy task #79 invoke it
    with a bare `python3`, and `workers.queue` pulls in `app.config`, which needs the
    project venv. The fallback is `configured_db_path`'s own default (`app.paths`'
    `DATA_ROOT / "workers.db"`) reached by the resolver this module already trusts, so
    the two agree in a venv and disagree only into a report that says which file it
    counted.
    """
    try:
        from workers.queue import configured_db_path

        return Path(configured_db_path())
    except Exception:  # noqa: BLE001 - no-venv invocation is the expected path
        return DATA_ROOT / "workers.db"


#: The ONE path this module opens the queue database at. The test fixture redirects
#: this constant into tmp_path, and that fixture's guard treats a `_DB`-suffixed
#: Path as destructive exactly like a `_DIR`, so a new caller that forgets to patch
#: it fails a test instead of pruning the live queue.
WORKERS_DB = _resolve_workers_db()


def _db_skip_note(exc: BaseException) -> str:
    """The report form `skills/retention-sweep/SKILL.md` documents for a lock.

    A skip is reported with its reason and never as `0 deleted`, because `0` and
    "the prune did not run" arrive at the same number and mean opposite things: one
    says the window was empty, the other says the store is still unbounded.
    """
    text = str(exc)
    if "locked" in text or "busy" in text:
        return f"SKIPPED (database locked: {text})"
    return f"SKIPPED (database error: {text})"


def sweep_worker_runs(apply: bool, now: float, *, db: Path | None = None,
                      busy_timeout_ms: int = DB_BUSY_TIMEOUT_MS) -> tuple[int, int, str]:
    """DELETE `runs` rows whose `completed_at` is older than WORKER_RUN_MAX_AGE_DAYS.

    Returns `(rows, bytes, skip_note)`; `skip_note` is "" when the store was reached.
    Bytes is a size delta and is 0 in dry run — the row count is what the horizon
    bounds, and a DELETE that reuses its pages for the next INSERT frees no bytes on
    disk while deleting exactly as many rows as it was asked to.

    The count and the delete share one write transaction: `BEGIN IMMEDIATE` takes the
    lock before either, so the number reported is the number removed and a row the
    queue inserts in between is in neither. Taking that lock is also what makes a busy
    queue observable — with a deferred begin the read succeeds and only the DELETE
    notices, which is a report of `0` for a store that was never swept.
    """
    return _prune_db_rows(apply, now, db=db, busy_timeout_ms=busy_timeout_ms,
                          table="runs", where="completed_at < ?", params=(),
                          max_age_days=WORKER_RUN_MAX_AGE_DAYS)


def sweep_queue_rows(apply: bool, now: float, *, db: Path | None = None,
                     busy_timeout_ms: int = DB_BUSY_TIMEOUT_MS) -> tuple[int, int, str]:
    """DELETE terminal `queue` rows older than QUEUE_MAX_AGE_DAYS (#1466).

    Only `QUEUE_TERMINAL_STATES`; a live row is never counted or deleted. Aged by
    `completed_at`, which every terminal writer stamps, falling back to `enqueued_at`
    (NOT NULL) so a terminal row missing its stamp is still bounded rather than kept
    forever. Same contract as `sweep_worker_runs`: `(rows, bytes, skip_note)`.
    """
    marks = ",".join("?" for _ in QUEUE_TERMINAL_STATES)
    return _prune_db_rows(apply, now, db=db, busy_timeout_ms=busy_timeout_ms,
                          table="queue",
                          where=(f"state IN ({marks}) "
                                 f"AND COALESCE(completed_at, enqueued_at) < ?"),
                          params=QUEUE_TERMINAL_STATES,
                          max_age_days=QUEUE_MAX_AGE_DAYS)


def sweep_pause_journal(apply: bool, now: float, *, db: Path | None = None,
                        busy_timeout_ms: int = DB_BUSY_TIMEOUT_MS) -> tuple[int, int, str]:
    """DELETE `pause_journal` rows older than PAUSE_JOURNAL_MAX_AGE_DAYS (#2615).

    The journal is append-only by contract — nothing in the pool or the route ever
    deletes from it, because the whole of #2615 is that no store kept this history at
    all — so this prune is its only bound. Same contract as `sweep_worker_runs`:
    `(rows, bytes, skip_note)`, one write transaction, no row deleted in dry run.

    The horizon can cut a hold in half: a take is always older than its own lift, so
    at day 31 the take row goes first and leaves the lift row joined to nothing. That
    is a hold this window no longer counts, which is what a horizon means; the
    pairing is not repaired, because inventing a take row to balance a count would be
    the fabrication this store was added to make impossible.
    """
    return _prune_db_rows(apply, now, db=db, busy_timeout_ms=busy_timeout_ms,
                          table="pause_journal", where="at < ?", params=(),
                          max_age_days=PAUSE_JOURNAL_MAX_AGE_DAYS)


def _prune_db_rows(apply: bool, now: float, *, db: Path | None, busy_timeout_ms: int,
                   table: str, where: str, params: tuple,
                   max_age_days: int) -> tuple[int, int, str]:
    """Count, and under `apply` delete, `table` rows matching `where` in one write txn.

    `where` ends in the cutoff placeholder; `params` fill the ones before it.
    """
    path = db if db is not None else WORKERS_DB
    if not path.is_file():
        # Absent db is the empty case, not a repair: a round, a sandbox or a fresh
        # install has no queue yet, and "nothing to prune" is the true answer.
        return 0, 0, ""

    try:
        size_before = path.stat().st_size
        conn = sqlite3.connect(str(path), timeout=busy_timeout_ms / 1000.0)
    except sqlite3.Error as exc:
        return 0, 0, _db_skip_note(exc)

    try:
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        present = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,)).fetchone()
        if present is None:
            # A database without the table is the same case as no database at all —
            # a fresh or relocated store, not something to repair. The sweep's job is
            # to bound rows, and creating or migrating schema here would put a weekly
            # cleanup tool in the path of the queue's own migration.
            return 0, 0, ""
        cutoff = (datetime.fromtimestamp(now, tz=timezone.utc)
                  - timedelta(days=max_age_days)).isoformat()
        args = (*params, cutoff)
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            return 0, 0, _db_skip_note(exc)
        try:
            rows = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]
            if apply and rows:
                conn.execute(f"DELETE FROM {table} WHERE {where}", args)
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            return 0, 0, _db_skip_note(exc)
        freed = max(0, size_before - path.stat().st_size) if apply else 0
        return rows, freed, ""
    finally:
        conn.close()


def _worktree_line(w: dict) -> str:
    """One report line for the `~/lloyd-work` store, identical in both modes.

    Every kept count is named, because a bare `0 reclaimed` is the number four
    different states produce: the horizon held nothing, no directory has a ledger row,
    every worktree is registered, or the directory list could not be read. Only the
    first of those is a clean bill. #2099 added a fifth and a sixth — the entry was a
    non-round dir inside the scratch window, or it was a symlink or a plain file — and
    each gets its own words here for the same reason the others do: the store that was
    unbounded was invisible precisely because the line had no bucket for it, only the
    `not a round id` catch-all that reported it as kept forever.

    The reclaimed total is split into its two windows on the line, because "3 reclaimed"
    does not say whether the sweep removed a settled round's forensics or a 6 GiB
    candidate copy, and those are different decisions an operator approves. The store
    label itself keeps the wording #1644 shipped — `autonomy/79-retention-sweep.md`
    quotes this line in those words — and the scratch half spells its own window inside
    its own bucket.

    #3003. `registered` now means ONLY "kept by registration" (the round layout, plus a
    non-round checkout renewed inside its window), and a registered entry PAST that
    window rides the reclaimed split as `1 deregistered`, counted in BOTH modes like
    the `1 scratch` beside it, because `reclaimed` means "removed or due" here. That is
    the pair the old line could not express: at filing it printed `36 registered` and
    nothing reclaimed, which read as "held by registration" when the truth was that a
    forgotten `check-$` had never been bounded at all. One state therefore prints one
    line: a dry run and an `--apply` over an identical store answer the same, which is
    what makes the dry-run line readable as the approval prompt it is.
    """
    if w["skip"]:
        return f"  ~/lloyd-work round dirs >{WORKTREE_DIR_MAX_AGE_DAYS}d: " \
               f"{w['skip']} — nothing reclaimed"
    kept = [f"{w['young']} <{WORKTREE_DIR_MAX_AGE_DAYS}d",
            f"{w['untracked']} no ledger row",
            f"{w['scratch_kept']} scratch <{SCRATCH_DIR_MAX_AGE_DAYS}d",
            f"{w['registered']} registered", f"{w['live']} live round"]
    # #4697: the gate's child `TMPDIR` root prints its CHILDREN, not itself. The line used
    # to be able to say `1 scratch <7d` over a container holding 82 of them, 59 past the
    # horizon, because the container's own renewed mtime was the only age the rung asked —
    # which is the same one state printed as another state that the paragraph above is
    # about, one level down. Both child outcomes are named, reclaimed and kept alike, so
    # the descent is legible from the line alone, and both print identically in either mode
    # for the reason #3003 already states below.
    if w["child_tmp_reclaimed"]:
        # Inside the reclaimed split rather than among the kept counts: `reclaimed` means
        # "removed (--apply) or due for removal (dry run)" here, and a child due for
        # removal is work the operator is approving, not something being kept.
        child_tmp = f", {w['child_tmp_reclaimed']} child tmp"
    else:
        child_tmp = ""
    if w["child_tmp_kept"]:
        kept.append(f"{w['child_tmp_kept']} child tmp "
                    f"<{SCRATCH_DIR_MAX_AGE_DAYS}d")
    if w["child_tmp_owner"]:
        # Its own words, and not folded into `live round`: `live` is the one round
        # `current.json` names, and what keeps these is the producer's own marker naming a
        # round home that is still on disk, which is a wider set and a different promise.
        kept.append(f"{w['child_tmp_owner']} child tmp owned by a round")
    if w["not_a_dir"]:
        kept.append(f"{w['not_a_dir']} not a directory")
    if w["credential_tightened"]:
        # #4463: the one thing this rung DOES to a non-directory, so it gets its own
        # words rather than hiding inside `not a directory` two lines above — a mode
        # change no operator read is a mode change nobody approved. It rides among the
        # kept counts because the file IS kept: tightening a mode is the whole of what
        # this rail may do to it, and printing it under `reclaimed` would say otherwise.
        kept.append(f"{w['credential_tightened']} credential tightened")
    if w["failed"]:
        # The reason rides along, the way the branch store reports its two
        # FAILED cases: a count of registrations this store could not take down
        # tells an operator nothing about which name git refused.
        kept.append(f"{w['failed']} FAILED to remove"
                    + (f" ({w['why']})" if w["why"] else ""))
    deregistered = f", {w['deregistered']} deregistered" if w["deregistered"] else ""
    line = (f"  ~/lloyd-work round dirs >{WORKTREE_DIR_MAX_AGE_DAYS}d: "
            f"{w['reclaimed']} reclaimed "
            f"({w['reclaimed_rounds']} round home, {w['reclaimed_scratch']} scratch"
            f"{deregistered}{child_tmp}), "
            f"{w['bytes'] / 1024 / 1024:.1f} MiB freed (kept: {', '.join(kept)})")
    if w["child_tmp_names"]:
        # The names ride the line, not a count of their own: 68 of the children at filing
        # carried spellings no rule wrote (`gzwin`, `rev3849`, `1858-base`), and a bound
        # that only prints `12 child tmp` deletes other people's scratch without ever
        # telling anyone whose it was or what made it. Capped and totalled the way the
        # snapshot store caps its candidate list, so the line stays one line whatever the
        # residue, and prints the same in dry run as under `--apply` because the names are
        # collected when an entry is judged, not when it is removed.
        named = ", ".join(w["child_tmp_names"][:CHILD_TMP_NAMES_SHOWN])
        extra = len(w["child_tmp_names"]) - CHILD_TMP_NAMES_SHOWN
        line += (f" — reclaimed from ~/lloyd-work/{CHILD_TMP_DIRNAME}/: {named}"
                 + (f" (+{extra} more)" if extra > 0 else ""))
    return line


def _branch_line(b: dict) -> str:
    """One report line for the branch store, identical in both modes.

    The unreachable count is the one an operator reads first: at triage it is 189 of
    226 tips, and the decision over them is made — they are never deleted, because a
    refused or aborted round's tip is the sole record of what it attempted. The
    `past 90d` figure beside it counts how many have been held past the reporting
    threshold, which is the series to watch: it reopens the question only above
    BRANCH_UNREACHABLE_REOPEN_TIPS tips or a `.git` above BRANCH_UNREACHABLE_REOPEN_GIT_MB
    MB, and this sweep deletes none of them at either figure. The line says all of that
    so the weekly report cannot advertise a settled decision as an open question — the
    alarm-that-survives-its-retraction shape, where the retraction is never reprinted
    and only the ask is.
    """
    if b["skip"]:
        return (f"  automod/* branches >{BRANCH_MAX_AGE_DAYS}d & ancestor of "
                f"{MAIN_REF}: {b['skip']} — nothing deleted")
    kept = [f"{b['young']} <{BRANCH_MAX_AGE_DAYS}d",
            f"{b['held_unreachable']} unreachable held: never deleted, sole record "
            f"({b['due_ruling']} past {BRANCH_UNREACHABLE_HOLD_DAYS}d)",
            f"{b['untracked']} no ledger row", f"{b['registered']} registered",
            f"{b['live']} live round"]
    if b["failed"]:
        kept.append(f"{b['failed']} FAILED to delete")
    return (f"  automod/* branches >{BRANCH_MAX_AGE_DAYS}d & ancestor of {MAIN_REF}: "
            f"{b['deleted']} deleted (kept: {', '.join(kept)}) "
            f"— the delete question reopens only above {BRANCH_UNREACHABLE_REOPEN_TIPS} "
            f"held tips or a .git above {BRANCH_UNREACHABLE_REOPEN_GIT_MB} MB")


# ---------------------------------------------------------------------------
# The fourth thing the loop leaves outside the data root, and the one it keeps
# ---------------------------------------------------------------------------
#
# `rounds/<id>/` is the store the section above exempts (#1037's ruling). It gets a rung
# because an exemption priced against an undated figure is an exemption nobody can re-check
# — the count that paragraph carried was stale before it shipped, and the sweep is the only
# component on this box that ever looks at the directory. What this rung does with the
# measurement is PRINT it, against the two reopen bounds in that section. It deletes
# nothing, in either mode, at either bound.


def measure_state_rounds(dir: Path | None = None) -> dict:
    """Count the loop's `rounds/<id>/` state dirs and the bytes under them. READ ONLY.

    The store is held indefinitely by #1037's ruling, so there is no window to apply and
    no `apply` parameter to take: taking one would advertise a delete this rung cannot
    perform, which is the shape #1837's retraction class is about. The two numbers returned
    are compared against `STATE_ROUNDS_REOPEN_DIRS` and `STATE_ROUNDS_REOPEN_MB` on the
    report line, and that comparison is the entire fate of the measurement.

    `dirs` counts TOP-LEVEL entries, because that is the count the exemption was priced
    against (`ls rounds/ | wc -l`) and the count a directory-entry cost is a function of;
    a round's own nesting (`home/lloyd/…`) shows up in `bytes` and not in `dirs`. A
    missing directory is `0 dirs` rather than a raise — the honest answer for a box where
    the loop has never run, and the same answer an empty store gives. An UNREADABLE one is
    `skip`, because a count that failed to read and a count of nothing arrive as the same
    zero and only one of them means the hold is cheap.
    """
    root = Path(dir if dir is not None else AUTOMOD_STATE_ROUNDS)
    out = {"dirs": 0, "bytes": 0, "skip": ""}
    if not root.is_dir():
        return out
    try:
        out["dirs"] = sum(1 for entry in root.iterdir()
                          if entry.is_dir() and not entry.is_symlink())
    except OSError as exc:
        out["skip"] = f"SKIPPED ({root} unreadable: {exc})"
        return out
    out["bytes"] = _bytes_under(root)
    return out


def _state_rounds_line(m: dict) -> str:
    """One report line for the held `rounds/` store, identical in both modes.

    There is no verb to change, because there is no delete: the same sentence comes out of
    a dry run and an `--apply`, which is what makes the line readable as the state of the
    hold rather than as a proposal an operator is approving. The count and the size are
    THIS run's measurement, and the two numbers after them are the constants that decide
    whether the hold is re-asked, so a reader of the weekly report learns both what the
    store is and what would change the answer — the pair the branch line above prints and
    this store, until #4060, printed neither.
    """
    if m["skip"]:
        return (f"  lloyd-automod/rounds/ dirs: {m['skip']} — nothing deleted, "
                f"nothing measured")
    mb = m["bytes"] / 1024 / 1024
    return (f"  lloyd-automod/rounds/ dirs: {m['dirs']} kept, {mb:.1f} MB — held "
            f"indefinitely by #1037's ruling, nothing deleted here; the hold reopens "
            f"only above {STATE_ROUNDS_REOPEN_DIRS} dirs or "
            f"{STATE_ROUNDS_REOPEN_MB} MB")


# ── 13. promotions ledger — archive the rows the loop no longer reads ──────────
#
# Alan's ruling on #1975 (2026-10-01) chose archive-out over digest-in-place after
# triage measured that the cold cycle's cost tracks ROW COUNT, not payload bytes: the
# same 28,476 rows padded from 32.8 MB to 61.8 MB decoded in 0.26-0.29 s (+49% bytes,
# +0.01 s) while cutting to 21,050 rows decoded in 0.20 s. So the rows leave. What the
# ruling did not lift, and what the two rungs above depend on, is that no row is lost:
# the gzip beside the ledger holds the original line, byte for byte.

#: Age after which a promotions-ledger row leaves the live file for the monthly
#: archive (#1975, from #1858's owed entry 2; the VALUE is #2043's ruling). 14 is
#: deliberately NOT the horizon every other store in this file uses. At the
#: 1,992,001 B/day the committed copy of this ledger adds over its own last 7 days,
#: 14 days is 14 x 1,992,001 = 27,888,014 bytes of live file, 41.6% of the
#: `state.py` decode-cache ceiling and inside the ±20% band the cold cycle's ledger
#: budget is calibrated on. The 30-day alternative — every other horizon here —
#: steady-states above the TOP of that band, so it would bound this store by spending
#: the budget the store exists to protect, and on a ledger whose whole history is
#: younger than the window it would leave the fold with nothing to move at all. The
#: shortened value is also what makes `newest-of-round` load-bearing rather than a
#: courtesy (see `_archive_plan`): a round's rows go archivable a fortnight before the
#: 30-day branch horizon asks this ledger when that round settled, and a round with no
#: live row is a round the two rungs above count `no ledger row` and therefore never
#: delete.
LEDGER_ARCHIVE_AGE_DAYS = 14

#: Prefix of the monthly gzip that receives the archived rows, beside the ledger. One
#: file per month of the ledger's OWN history, never one per sweep, so a reader who wants
#: September's rows opens September's file whatever week the sweep ran in.
LEDGER_ARCHIVE_PREFIX = "promotions-archive-"

#: How many times the settled rewrite re-reads the tail before it gives up. The ledger is
#: appended to by `state.append_event` with no lock (`LOCK_PATH` guards round
#: transitions, not appends), and `os.replace` is unconditional, so the only thing
#: standing between this rung and a vanished audit row is re-reading the bytes that
#: appeared since the read that built the new file, and refusing to rename while the file
#: will not hold still.
LEDGER_REWRITE_ATTEMPTS = 5

#: The `board_health()` keys the neutrality proof may let move, and the only ones (#3650).
#:
#: What the proof exists to catch is a fold that changes what the board panel ANSWERS.
#: `board_health()` (`scripts/automod/backlog.py:8284`) is what the dashboard's backlog
#: panel, the scorecard's net-flow row and the board steward's prompt all read, so a
#: rewrite of the audit ledger that moved any other figure of its payload would be this
#: sweep editing the board rather than bounding a file — that is the difference a refusal
#: is for. The two arms below are the exception, and the exception belongs to one reader:
#: `triaged_ids` (`scripts/automod/backlog.py:3162`) is handed a ledger file and reads
#: nothing else, so an open `draft` item whose ONLY `backlog_triage` row is past
#: `LEDGER_ARCHIVE_AGE_DAYS` reads as never-triaged on the folded side and moves from
#: `draft.triaged` into `draft.pool`. Its item file is not in this write and its status
#: bytes do not change, so the board still answers the same question about the same item;
#: only a row-counting arm count moved. That is what #3650 rules acceptable, and it is the
#: ruling that replaced the earlier "refuse until that item is closed" position, which held
#: the fold permanently refused on a 35 MB store.
#:
#: Exact dotted paths in a `frozenset`, compared with membership — not a prefix, not a
#: subtree: `draft` is a partition that counts each item once
#: (`scripts/automod/backlog.py:8296`), so a fold that changed how many items sit in `draft`
#: would move `.draft.total` with it, and that key stays refused. Spelling this `"draft"` or
#: `draft.*` would excuse every arm and the total along with them, which is a guard that
#: refuses nothing; `tests/test_retention_sweep.py` pins this value by equality and pins a
#: refusal on `.draft.total`, `.up_next.ready` and `.sweep.unswept` for exactly that reason.
LEDGER_NEUTRALITY_TOLERATED_KEYS = frozenset({".draft.triaged", ".draft.pool"})


def _ledger_row_seconds(row: dict) -> float | None:
    """The age `sweep_promotions_ledger` window-members on — `_settle_times`'s own rule.

    `ts` when it is numeric, else the `created_at` ISO stamp, else None. Not a second
    clock: the rungs that age round residue read exactly this pair through
    `_settle_times`, so a row that is "31 days old" to this rung is the same 31 days to
    them. Two clocks here is how a row ends up archived on one and still load-bearing on
    the other.
    """
    seconds = row.get("ts")
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
        seconds = _iso_seconds(row.get("created_at"))
    return float(seconds) if seconds is not None else None


def _archive_plan(rows: list[tuple[bytes, dict]],
                  now: float) -> tuple[list[int], dict[int, str]]:
    """Which row indexes archive, and why each other row stayed.

    A row archives when it is past `LEDGER_ARCHIVE_AGE_DAYS` AND it is not the NEWEST row
    of its round. The second condition is the one that keeps stores 11 and 12 bounded
    rather than unbounded: `_settle_times` answers "when did this round last matter" with
    a MAX over the round's rows, and both deletion rungs refuse to touch a round whose
    answer is missing — `sweep_automod_branches` counts it `untracked` and prints it as
    `no ledger row` forever. Archiving a settled round's last live row would therefore
    take its settle time with it. #1975 re-triage finding 3 saw that coming at a 30-day
    window, where this store's horizon and those rungs' coincided by construction; #2043's
    14-day window makes the rule load-bearing rather than redundant, because a round's rows
    go archivable a fortnight before either rung asks about it at all — so this condition,
    and not the size of the window, is what keeps stores 11 and 12 bounded. Keeping one row
    per round costs one row per round and preserves every answer `_settle_times` gives — max
    untouched, exactly.

    Returns `(archive_indexes, kept_reason)` where `kept_reason` names, per kept index,
    the rule that kept it (`young`, `newest-of-round`, `no-age`, `not-a-dict`,
    `malformed`) so the report can tell "the window held nothing" from "every candidate
    was somebody's newest row".
    """
    newest: dict[str, float] = {}
    for _line, row in rows:
        if not isinstance(row, dict):
            continue
        rid = row.get("round_id")
        seconds = _ledger_row_seconds(row)
        if not isinstance(rid, str) or not rid or seconds is None:
            continue
        if seconds > newest.get(rid, float("-inf")):
            newest[rid] = seconds

    archive: list[int] = []
    kept: dict[int, str] = {}
    horizon = LEDGER_ARCHIVE_AGE_DAYS * 86400
    for index, (_line, row) in enumerate(rows):
        if not isinstance(row, dict):
            kept[index] = "malformed"
            continue
        seconds = _ledger_row_seconds(row)
        if seconds is None:
            kept[index] = "no-age"
            continue
        if (now - seconds) < horizon:
            kept[index] = "young"
            continue
        rid = row.get("round_id")
        if isinstance(rid, str) and rid and seconds >= newest.get(rid, seconds):
            # Somebody's newest row, on the same clock `_settle_times` answers with.
            kept[index] = "newest-of-round"
            continue
        archive.append(index)
    return archive, kept


def _board_health_diff(before, after, path: str = "") -> list[str]:
    """Dotted paths where two `board_health()` payloads disagree, [] if they agree.

    Compares values, not bytes: `board_health()` returns a dict and its consumers read
    keys, so a payload that re-serialises in a different order is the same output. A type
    change at an equal-valued pair (`1` vs `True`) is a difference. The list is the
    refusal message, so it names the keys and stops at a handful.
    """
    if before == after and type(before) is type(after):
        return []
    if isinstance(before, dict) and isinstance(after, dict):
        out: list[str] = []
        for key in sorted(set(before) | set(after)):
            out.extend(_board_health_diff(before.get(key), after.get(key),
                                          f"{path}.{key}"))
        return out
    return [path or "<root>"]


def _neutrality_refusal(bh_before, bh_after) -> str | None:
    """Why one fold may not overwrite the ledger, or None if it may.

    What the proof exists to catch is a fold that changes what the board panel ANSWERS.
    `board_health()` is the backlog panel's body, the scorecard's net-flow row and the board
    steward's prompt, and this rung is rewriting the audit ledger that three of its figures
    are counted from — so if any other figure of the payload comes back different over the
    folded bytes, the sweep has edited the board while pretending to bound a file, and the
    only honest response is to leave the store alone and say so. That is the whole rule, and
    every refusal this function returns is that one claim naming a dotted path.

    Two figures are excused, by exact path, in `LEDGER_NEUTRALITY_TOLERATED_KEYS` (#3650).
    They may move because of who counts them: the `draft` partition splits items by whether
    `triaged_ids` has ever seen a `backlog_triage` row for them, and `triaged_ids` reads
    only the file it is handed, never the monthly archives beside it. So an open `draft`
    item whose ONLY triage row is past `LEDGER_ARCHIVE_AGE_DAYS` is triaged on the before side
    and never-triaged on the after side, and its one count steps from `.draft.triaged` to
    `.draft.pool`. Its item file is not in this write and its status bytes do not change, so
    the board still answers the same question about the same item; only a row-counting arm
    moved. Before #3650 that flip refused EVERY fold on this box — the one open item it reaches
    is #2796 — which left `promotions.jsonl` unbounded at 35 MB and the dashboard node that
    measures it red.

    Not excused, and the reason the tolerance is a set of paths rather than a prefix:
    `.draft.total` (a partition that counts each item once moves its total only if an item
    really left or joined `draft`), and everything outside the draft arms — `.up_next.ready`,
    `.sweep.unswept`, the windows, the `promoted_*` counts. A fold that moves one of those is
    a fold this sweep must not write.
    """
    moved = [key for key in _board_health_diff(bh_before, bh_after)
             if key not in LEDGER_NEUTRALITY_TOLERATED_KEYS]
    if not moved:
        return None
    return "board_health() changed at " + ", ".join(moved[:5])


def _board_health_payload(ledger: Path, backlog_dir: Path | None = None, *,
                          now: float):
    """`board_health()` over one specific ledger file, or None if it cannot be had.

    Resolved through `scripts.automod.backlog`, the module that DEFINES it, so the proof
    is against the function the dashboard calls and not a copy of its logic. Returns None
    — which the caller reads as "neutrality unprovable" and refuses to write — when the
    module cannot be imported or does not answer that name. Both halves matter:
    `scripts/automod/state.py` is imported by path from a tree whose repo root is not on
    `sys.path` when a test loads this file with `importlib`, so a missing module must read
    as an absent proof rather than a green one, and a module that is present but has been
    refactored away from `board_health` must not raise `AttributeError` and take the run
    down mid-sweep instead of refusing.

    `now` is REQUIRED and keyword-only, and it is the whole reason the two calls of one
    proof are comparable. `board_health` stamps `.decisions.window.since/.until` from its
    own `now` (`board_decisions.py:339`), second precision, and the calls are 1-3 s apart,
    so with a per-call clock the payload differs at those two keys over BYTE-IDENTICAL
    bytes — measured on this tree at 1.44 s and 0.87 s a call, diff
    `['.decisions.window.since', '.decisions.window.until']`. That made the shipped probe
    refuse EVERY fold, in production as in the suite, and the fold never wrote (#1975
    review, upheld on reproduction). A keyword default of `None` would leave that clock
    reachable, so a caller that forgets it gets a `TypeError` the rung reports as a
    refusal naming the type — not a silent verdict that the store is unsafe to bound.
    """
    try:
        backlog = _automod_module("backlog")
        if backlog is None or not hasattr(backlog, "board_health"):
            return None
        return backlog.board_health(ledger, backlog_dir=backlog_dir, now=now)
    except Exception as exc:  # noqa: BLE001 - an unprovable fold is a refused fold
        print(f"  promotions ledger: board_health() unreadable ({exc}); not archiving")
        return None


def _ledger_archive_path(ledger: Path, age_seconds: float) -> Path:
    """`promotions-archive-<YYYYMM>.jsonl.gz` beside the ledger, for that row's month.

    Keyed off the row's own age in seconds, which the caller has already proven it has
    (window membership needs it) — never off a `created_at` string that a `ts`-only row
    does not carry, which is how the first draft of this rung produced a file called
    `promotions-archive-None.jsonl.gz` (#1975 round finding). UTC month, because
    `created_at` is written UTC and a month that shifts with the operator's timezone
    splits one month of rows across two files.
    """
    month = time.strftime("%Y%m", time.gmtime(age_seconds))
    return ledger.parent / f"{LEDGER_ARCHIVE_PREFIX}{month}.jsonl.gz"


def _archive_append(target: Path, lines: list[bytes]) -> int:
    """Append the lines not already in `target`, and return how many went.

    Read-then-append rather than blind append because the rewrite that follows can still
    refuse: rows are archived BEFORE they leave the live file — the order that makes loss
    impossible — so a refused rewrite leaves them in both places, and a later run would
    append them again. A duplicate is the lesser evil against deleting a row that never
    reached an archive, and this closes it anyway. Memory is bounded by `lines`, not by
    the archive: the pending set shrinks as matching lines stream past.
    """
    pending = set(lines)
    if not pending:
        return 0
    if target.is_file():
        try:
            with gzip.open(target, "rb") as fh:
                for line in fh:
                    pending.discard(line)
        except OSError:
            pass
    rest = [ln for ln in lines if ln in pending]
    if not rest:
        return 0
    with gzip.open(target, "ab") as fh:
        for ln in rest:
            fh.write(ln)
    return len(rest)


def _rewrite_live_ledger(ledger: Path, body: bytes, read_bytes: int, *,
                        attempts: int = LEDGER_REWRITE_ATTEMPTS,
                        on_attempt=None, noun: str = "ledger") -> tuple[bool, str | None]:
    """Rename `body` over the live ledger only once it has stopped growing.

    The race this exists for: `state.append_event` opens the ledger in append mode and
    fsyncs under no lock, at ~2.3 appends a minute on 2026-10-01, while building this
    file takes seconds. `os.replace` is unconditional, so a rename of a snapshot taken
    before those appends silently renames live audit rows out of existence. So: everything
    appended after the snapshot at `read_bytes` is grafted on verbatim — those rows are
    minutes old, never archive candidates — and the rename only goes ahead when
    `st_size` still says `read_bytes + len(appended)`, i.e. nothing landed between the
    tail read and the rename. Five attempts, then a refusal that leaves the live file
    exactly as it was: a sweep that cannot get the ledger to hold still is a sweep that
    does not touch it.

    Returns `(settled, refusal)`. `on_attempt` exists for the test that proves the graft:
    the same hook production never passes, called with the attempt index immediately
    before each rename.

    Shared with store fourteen (#2225), which passes `noun="journal"`. The provenance
    journal has the same shape that forced the graft here — an appender that opens the
    file in append mode under no lock (`supply_chain._journal_decision`) while this rename
    is in flight — so it gets this routine rather than a second implementation of the same
    race. `noun` colours the refusal text only, so store thirteen's messages are
    byte-identical with the default.
    """
    tmp = ledger.parent / f".{ledger.name}.archiving"
    # The snapshot's end, FIXED for the whole loop. Advancing it to the current size
    # between attempts is the off-by-one that loses a row: the bytes that made this
    # attempt unsafe are exactly the bytes a re-read from the new end would step over.
    # Every attempt therefore re-reads the entire tail since the snapshot.
    seen = read_bytes
    landed = 0
    for attempt in range(attempts):
        try:
            with open(ledger, "rb") as src:
                src.seek(seen)
                appended = src.read()
        except OSError as exc:
            return False, f"{noun} unreadable ({exc})"
        payload = body + appended
        try:
            with open(tmp, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as exc:
            _unlink_quietly(tmp)
            return False, f"temp file unwritable ({exc})"
        if on_attempt is not None:
            on_attempt(attempt)
        try:
            settled = ledger.stat().st_size == seen + len(appended)
        except OSError as exc:
            _unlink_quietly(tmp)
            return False, f"{noun} vanished ({exc})"
        if settled:
            os.replace(tmp, ledger)
            return True, None
        landed = max(landed, ledger.stat().st_size - seen)
    _unlink_quietly(tmp)
    return False, (f"{noun} kept growing under the archive ({landed} bytes landed in "
                   f"{attempts} attempts); live file untouched")


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _month_buckets(rows: list[tuple[bytes, dict | None]],
                   indices: list[int]) -> dict[str, list[bytes]]:
    """The rows chosen for archive grouped by the month their own stamp names — the
    bucket `promotions-archive-<YYYYMM>.jsonl.gz` is written under, and now also the
    grouping the neutrality proof stages by (#3612). ONE function serves the staging
    and the write so the bytes the proof shows the readers are the bytes the rotation
    lands: staging a different month split than the one that gets written would prove
    a fold that never happens."""
    months: dict[str, list[bytes]] = {}
    for index in indices:
        seconds = _ledger_row_seconds(rows[index][1])
        month = time.strftime("%Y%m", time.gmtime(seconds))
        months.setdefault(month, []).append(rows[index][0])
    return months


def sweep_promotions_ledger(apply: bool, now: float, *, ledger: Path | None = None,
                            backlog_dir: Path | None = None, health=None,
                            on_attempt=None) -> dict:
    """Archive promotions-ledger rows older than LEDGER_ARCHIVE_AGE_DAYS.

    `~/.local/state/lloyd-automod/promotions.jsonl` is the loop's own audit trail: 32
    MB, ~28,600 rows, +2 MB a day, decoded whole by `board_health()` on every dashboard
    cycle and pruned by nothing until now. Rows past the window are copied into
    `promotions-archive-<YYYYMM>.jsonl.gz` beside the ledger and taken out of the live
    file; each round's newest row stays (see `_archive_plan`), and the whole write
    happens only after `board_health()` answers identically over the file as it is and the
    file as it would be, apart from the two `draft` arm counts
    `LEDGER_NEUTRALITY_TOLERATED_KEYS` excuses — see that constant for what the proof is
    for and why those two are the exception.

    Order of one applied run, which is the order that makes a crash survivable:

    1. Read the ledger once, as BYTES. The bytes are the snapshot every later decision is
       taken from, and the size the graft compares against.
    2. Choose the rows (`_archive_plan`).
    3. Prove neutrality over two temp copies — the snapshot's bytes, and the kept bytes —
       so a row appended while the proof ran cannot make the diff non-empty and cannot
       make it empty either. The kept copy is asked beside a STAGED archive of the rows
       this fold is about to land (#3612), because the readers `board_health` is built
       from answer over live PLUS rotations, and a rotation not yet written is evidence
       destroyed rather than evidence filed. Non-empty diff, or no `board_health` to ask:
       refuse, live file untouched, and the byte pair reported is the size the store still
       is. Copies and staged archives are unlinked in one `finally`.
    4. Append the archived lines to their monthly gzips, in the same month buckets the
       proof staged, so what lands is what was proven.
    5. Rename over the live file through `_rewrite_live_ledger`, grafting the tail.

    A dry run stops after step 3 and writes nothing at all — not even the archive — so
    the numbers an operator approves are the numbers this function computed over the bytes
    it actually read.

    `health` injects the probe (`(path) -> payload`) so a test never pays for a real board
    walk: the real `board_health()` costs ~1.4-1.6 s over an EMPTY board and this calls it
    twice. `backlog_dir` redirects the board for the same reason. With `health` absent the
    shipped probe asks `board_health()` twice on THIS run's `now` — see
    `_board_health_payload` — so the only thing a non-empty diff can be is a real change in
    what the board panel answers, which is what makes a write admissible.
    """
    ledger = Path(ledger) if ledger is not None else Path(AUTOMOD_LEDGER)
    out = {"moved": 0, "bytes": 0, "archived": 0, "before": 0, "after": 0,
           "refused": None, "candidates": 0, "kept_newest": 0}
    try:
        raw = ledger.read_bytes()
    except OSError:
        out["after"] = 0
        return out
    out["before"] = len(raw)
    out["after"] = len(raw)

    lines = raw.splitlines(keepends=True)
    rows: list[tuple[bytes, dict]] = []
    for line in lines:
        body = line.strip()
        try:
            row = json.loads(body.decode("utf-8", "replace")) if body else None
        except ValueError:
            row = None
        rows.append((line, row if isinstance(row, dict) else None))

    archive_idx, kept = _archive_plan(rows, now)
    out["kept_newest"] = sum(1 for why in kept.values() if why == "newest-of-round")
    out["candidates"] = len(archive_idx) + out["kept_newest"]
    if not archive_idx:
        return out

    dropped = set(archive_idx)
    moved = [rows[i][0] for i in archive_idx]
    kept_bytes = b"".join(line for i, (line, _r) in enumerate(rows) if i not in dropped)
    out["bytes"] = sum(len(ln) for ln in moved)

    # ── the neutrality proof, in both modes ───────────────────────────────────
    # It runs on a dry run too, because it is the only thing that says this archive is
    # safe, and a safety check that only runs when it is already too late to change its
    # mind is a log line and not a gate. Both sides are COPIES of the snapshot: comparing
    # the live file against a copy would let a row that landed in the 3 s between the two
    # reads decide the verdict.
    #
    # #3612 adds a third condition the proof has to hold. `board_health` splits its
    # drafts into `triaged` and `pool` on `triaged_ids`, and those readers now answer
    # over the live file PLUS the `promotions-archive-<YYYYMM>.jsonl.gz` rotations
    # beside it, so a verdict outlives `LEDGER_ARCHIVE_AGE_DAYS`. But this probe runs
    # BEFORE step 4 writes the month gzip, so at proof time the rows about to move are
    # in neither copy nor archive and the after side is a store whose evidence was
    # DESTROYED — precisely the loss this gate exists to refuse. Measured on the live
    # store 2026-10-31 with the readers widened and nothing staged, the diff was still
    # `.draft.pool, .draft.triaged` and the fold stayed unreachable: #2796's only
    # `backlog_triage` row (2026-10-16T00:08:30Z) had crossed the window about five
    # hours before the first refusing run, and it is an open item (`status: draft`).
    # So the after-side copy is now asked beside a STAGED archive of exactly the bytes
    # step 4 is about to land, grouped by `_month_buckets` — the same grouping the write
    # uses, which is what makes the staged bytes and the landed bytes the same bytes.
    # With the stage in place the live fold diffs to nothing and `triaged_ids` answers
    # 861 items on both sides.
    #
    # The stage must sit in the ledger's own parent dir: that is the only directory
    # `state.ledger_archives()` globs (`promotions-archive-*`, suffix-free on purpose).
    # It is therefore unlinked in THIS `finally` together with both copies — a survivor
    # would be a phantom rotation that every later merged read counts, this proof's own
    # next run first, answering for rows the live file still holds. The `-neutral`
    # infix keeps it from colliding with a real month gz.
    probe = health or (lambda path: _board_health_payload(path, backlog_dir, now=now))
    before_copy = ledger.parent / f".{ledger.name}.neutral-before"
    after_copy = ledger.parent / f".{ledger.name}.neutral-after"
    buckets = _month_buckets(rows, archive_idx)
    staged: list[Path] = []
    try:
        before_copy.write_bytes(raw)
        after_copy.write_bytes(kept_bytes)
        for month, moved_lines in buckets.items():
            staged_file = (ledger.parent
                           / f"{LEDGER_ARCHIVE_PREFIX}{month}-neutral.jsonl.gz")
            _archive_append(staged_file, moved_lines)
            staged.append(staged_file)
    except OSError as exc:
        out["refused"] = f"proof copy unwritable ({exc})"
    try:
        if out["refused"] is None:
            try:
                bh_before, bh_after = probe(before_copy), probe(after_copy)
            except Exception as exc:  # noqa: BLE001 - see _board_health_payload
                bh_before = bh_after = None
                out["refused"] = f"board_health() raised {type(exc).__name__}: {exc}"
            if out["refused"] is None:
                if bh_before is None or bh_after is None:
                    out["refused"] = "board_health() unavailable — neutrality unprovable"
                else:
                    out["refused"] = _neutrality_refusal(bh_before, bh_after)
    finally:
        _unlink_quietly(before_copy)
        _unlink_quietly(after_copy)
        for staged_file in staged:
            _unlink_quietly(staged_file)
    if out["refused"] is not None:
        # `X -> 0 bytes live` is the one sentence this store must never print while the
        # audit ledger is still 32 MB: a refused archive leaves the live file at the size
        # it was, so the pair repeats the before count instead of inventing an after one.
        out["after"] = out["before"]
        out["moved"] = out["bytes"] = out["archived"] = 0
        return out

    out["moved"] = len(moved)
    if not apply:
        return out

    # The grouping `_month_buckets` computed for the staged proof, not a second
    # grouping of the same rows: what lands is what was proven (#3612).
    for month in sorted(buckets):
        target = ledger.parent / f"{LEDGER_ARCHIVE_PREFIX}{month}.jsonl.gz"
        out["archived"] += _archive_append(target, buckets[month])

    settled, refusal = _rewrite_live_ledger(ledger, kept_bytes, len(raw),
                                           on_attempt=on_attempt)
    if not settled:
        out["refused"] = refusal
        out["moved"] = out["archived"] = 0
        out["after"] = out["before"]
        return out
    try:
        out["after"] = ledger.stat().st_size
    except OSError:
        out["after"] = len(kept_bytes)
    return out


def _ledger_line(l: dict) -> str:
    """The thirteenth store line, identical in dry run and `--apply`.

    `0 archived` means the window held nothing, and the byte pair is then the same number
    twice — the honest shape of "this run changed nothing". A refusal is not a `0`: it is
    printed as a refusal repeating the live byte count, because `0 archived` would read to
    the operator who approves this run as an empty window when in fact a 32 MB audit file
    is sitting there unbounded and the rung knows it.
    """
    if l["refused"]:
        return (f"  promotions ledger: REFUSED ({l['refused']}) — live file untouched, "
                f"{l['before']} bytes")
    if l["moved"] == 0 and l["kept_newest"]:
        return (f"  promotions ledger: 0 archived ({l['before']} -> {l['after']} bytes "
                f"live) — all {l['kept_newest']} rows past "
                f"{LEDGER_ARCHIVE_AGE_DAYS}d are their round's newest, kept so the "
                f"round-dir and branch rungs still have a settle time")
    return (f"  promotions ledger: {l['moved']} archived ({l['before']} -> "
            f"{l['after']} bytes live)")


# ── 14. supply-chain provenance journal (backlog #2225) ─────────────────────────
#
# $DATA_ROOT/supply-chain/provenance.jsonl is the install-provenance journal:
# `app/harness/supply_chain.py::_journal_decision` appends one folded row per UNATTENDED
# install decision under no lock with no cut of any kind, while
# `scripts/automod/scorecard.py::_provenance` — the row-17 reader — opens the file and
# parses EVERY line on every run, then drops each row older than `compute`'s own 7.0-day
# window. The reader pays for the whole file to answer a question about the last week of
# it, which is the coupling that made the promotions ledger (#1975) a store; the shape is
# copied from there, and the two differences that make this a separate rung rather than a
# second call are that there is no `board_health()` here to keep neutral and no per-round
# "newest row" to protect — the reader's window does that job for the file as a whole,
# provided this store's window stays wider than the reader's. Hence the constant.
PROVENANCE_JOURNAL_NAME = "provenance.jsonl"
PROVENANCE_JOURNAL = DATA_ROOT / "supply-chain" / PROVENANCE_JOURNAL_NAME

#: Window for the journal, in days. 30 because that is this sweep's uniform horizon for a
#: file — `TASK_LOG_MAX_AGE_DAYS`, `TRANSCRIPT_MAX_AGE_DAYS`, `SPILL_MAX_AGE_DAYS` and
#: `RUN_RECORD_MAX_AGE_DAYS` are all 30 — and because the only reader counts the rows
#: inside ITS 7.0-day window out of a file it reads whole: a fold closer than 7 days would
#: move rows report row 17 is about to count and silently zero the store it exists to
#: bound. `test_the_provenance_window_is_30_days_and_outlives_the_scorecard_window` reads
#: the reader's number out of `inspect.signature(scorecard.compute)`, so a re-windowed
#: scorecard reddens a test instead of stranding this sentence.
#:
#: What the bound is for, measured 2026-10-05T08:50Z against the live file. The writer
#: stopped writing bulk on 2026-10-01T14:51:53Z, when `644f9183` folded the `-r <file>`
#: expansion out of each row: the journal was then 212,202 bytes in 36 rows / 2,191
#: entries at ~5,894 bytes a row, every row written BEFORE that fold, and it has grown by
#: 0 rows in the 3.74 days since. One post-fold row is ~154 bytes — the
#: `{at, command, names, session, session_class}` shape, measured by calling
#: `_journal_decision` with an explicit `path=`. So this store shelves a standing ~199 KB
#: of pre-fold detail and 154 bytes per future unattended decision; it is a shelf, not a
#: flood gate. That measurement is also why the writer keeps no rotation of its own and
#: why the archive is the only thing here that removes a row (#2225 clause 6 kept
#: `app/harness/supply_chain.py` out of this change).
PROVENANCE_ARCHIVE_AGE_DAYS = 30
PROVENANCE_ARCHIVE_PREFIX = "provenance-archive-"


def _provenance_row_seconds(line: bytes) -> float | None:
    """The age a journal line carries in its own `at`, or None if it carries no readable one.

    `at` is the writer's field (`_journal_decision` writes
    `datetime.now(timezone.utc).isoformat()`), so the age of a row is read from the row.
    `_iso_seconds` is the same tolerant parser the promotions ledger ages on, so a stamp
    with an offset or a fraction ages identically in both stores. None is returned for a
    line that is not JSON, is not an object, has no `at`, or has one that will not parse:
    such a row has no age, and the `%Y%m` bucket below is only ever computed from a stamp
    that got this far, which is what keeps #1975's `promotions-archive-None.jsonl.gz` from
    being re-created as `provenance-archive-None.jsonl.gz`.
    """
    try:
        row = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(row, dict):
        return None
    return _iso_seconds(row.get("at"))


def sweep_provenance_journal(apply: bool, now: float, *, journal: Path | None = None,
                             on_attempt=None) -> dict:
    """Fold the journal rows past their own `at` into a month gzip beside the live file.

    Reads the file once and keeps its bytes exactly: a row is either kept verbatim or
    copied verbatim into `provenance-archive-<its UTC month>.jsonl.gz`, and the rewritten
    live file is the concatenation of the kept lines. Byte identity is the contract, not a
    stylistic preference: what the archive promises is that a line taken out of the live
    journal comes back out of the month's gzip unchanged, which is what lets an archived
    decision be checked against the bytes the writer wrote. Re-serialising the parsed row
    instead of copying its line would break that promise while still printing JSON the
    scorecard parses — key order, separators and float formatting are all `json.dumps`
    choices — and nothing downstream would notice, so the only check that holds is the one
    on the bytes.

    The month bucket comes from the row, not from `now`, so a row is filed in the month it
    was decided in however long the sweep has been idle.

    Two things this never does:

    * **It does not remove the live journal.** Report row 17's `recorded` flag is
      `path.exists()` (scorecard.py:729), and its `no journal yet` branch (scorecard.py:1187)
      prints only for an ABSENT file, so an `unlink` here would turn a shorter journal into
      a machine with no journal at all. When every row is archived the file stays, empty.
      An absent journal is left absent, and nothing is created for it either.
    * **It does not archive a row it cannot date.** A row whose `at` is missing or
      unparseable stays in the live file, byte for byte, and is counted in `undated` — its
      own bucket on the report line, never folded into the archived count and never hidden
      behind a 0. The cost is that an undated row sits outside this store's bound
      altogether: the 30-day window never applies to it and it stays in the live file for as
      long as the journal exists. That is deliberate — unreadable lines are evidence, and the
      alternative is a delete justified by a field the row does not have.

    The append seam: `_journal_decision` appends under no lock, so a dispatch can land a
    decision while this is building its replacement file, and `os.replace` is
    unconditional. The promotions ledger met the same race at ~2.3 appends a minute and
    answers it with `_rewrite_live_ledger`, which grafts whatever arrived since the
    snapshot onto the new file and only renames once the size says nothing else has landed;
    that routine is reused here rather than re-implemented (see its docstring). Its refusal
    leaves the live journal exactly as it was, with rows already in the gzip — duplicates
    the dedupe in `_archive_append` closes on the next pass, the lesser evil against
    deleting a row that never reached an archive.
    """
    journal = Path(journal) if journal is not None else PROVENANCE_JOURNAL
    out = {"apply": apply, "present": False, "before": 0, "after": 0, "bytes": 0,
           "moved": 0, "archived": 0, "undated": 0, "refused": None}
    try:
        raw = journal.read_bytes()
    except OSError:               # no journal yet — nothing to bound, and none is created
        return out
    out["present"] = True
    out["before"] = out["after"] = len(raw)

    kept: list[bytes] = []
    buckets: dict[str, list[bytes]] = {}
    for line in raw.splitlines(keepends=True):
        seconds = _provenance_row_seconds(line)
        if seconds is None:
            out["undated"] += 1            # no age: kept, and named apart on the report
            kept.append(line)
            continue
        if now - seconds <= PROVENANCE_ARCHIVE_AGE_DAYS * 86400:
            kept.append(line)
            continue
        buckets.setdefault(time.strftime("%Y%m", time.gmtime(seconds)), []).append(line)

    out["moved"] = sum(len(lines) for lines in buckets.values())
    out["bytes"] = sum(len(ln) for lines in buckets.values() for ln in lines)
    if not buckets:
        return out
    if not apply:
        # The count a dry run prints is the count the run would write, so the line an
        # operator approves `--apply` from and the line the apply prints differ in the
        # verb alone.
        return out

    def target_for(month: str) -> Path:
        return journal.parent / f"{PROVENANCE_ARCHIVE_PREFIX}{month}.jsonl.gz"

    def read_size() -> int:
        return len(journal.read_bytes()) if journal.is_file() else -1

    try:
        for month, lines in buckets.items():
            _archive_append(target_for(month), lines)
    except OSError as exc:
        out["refused"] = f"archive append failed ({type(exc).__name__}: {exc}); live journal intact"
        return out

    # The snapshot's OWN end, not the file's size now. `raw` was read above, the gzip loop
    # just spent its seconds building the archives, and `_rewrite_live_ledger` fixes
    # `seen = read_bytes` and grafts only what arrived after it — so handing it a size
    # re-read here moves `seen` past any row `_journal_decision` appended during that loop,
    # and the row sits in neither `body` nor `appended` while `os.replace` renames the file
    # over it: a decision lost from both the live journal and the archive, reported as a
    # clean fold. Store thirteen passes `len(raw)` for the same reason; a re-read is the
    # off-by-one the helper's own docstring names. `read_size()` stays for `after`, where
    # the file has been replaced and its current length IS the answer.
    settled, refusal = _rewrite_live_ledger(journal, b"".join(kept), len(raw),
                                           on_attempt=on_attempt, noun="journal")
    if not settled:
        out["refused"] = refusal
        return out
    out["after"] = read_size()
    out["archived"] = out["moved"]
    return out


def _provenance_line(p: dict) -> str:
    """One journal line, and one number per mode: what would move, or what did.

    An absent journal says so rather than printing 0 bytes: an empty store and an absent
    one are different facts, and row 17 of the scorecard prints a different sentence for
    each of them (`scorecard.py:729`, `scorecard.py:1187`). The `undated` tail is the one
    bucket that must never be readable off the archived count — three undated rows beside
    one archived row printed as `1 archived` is a number that hides a whole class of row.
    """
    label = f"  provenance journal >{PROVENANCE_ARCHIVE_AGE_DAYS}d"
    tail = ("" if not p["undated"] else
            f" — {p['undated']} undated row(s) kept (no parseable `at`)")
    if not p["present"]:
        return f"{label}: no journal yet — nothing to bound"
    if p["refused"]:
        return f"{label}: REFUSED ({p['refused']}) — live journal intact"
    verb = "would archive" if not p["apply"] else "archived"
    if p["moved"] == 0:
        return f"{label}: 0 {verb} ({p['before']} bytes live)" + tail
    if not p["apply"]:
        return f"{label}: {p['moved']} {verb} ({p['before']} bytes live, {p['bytes']} B of it)" + tail
    return (f"{label}: {p['moved']} {verb} ({p['before']} → {p['after']} bytes live, "
            f"{p['bytes']} B out)" + tail)


# ── 15. spoken-turn latency rows (backlog #2273) ──────────────────────────────
#
# `<data root>/voice/turns.jsonl` is the store #2273 created so a voice latency claim
# has a denominator. `agent-services/livekit_worker.py::ReplySpeaker._record_turn`
# appends one row per spoken reply through `app.voice_turns.append_turn`, and
# `scripts/maintenance/voice_turn_trend.py` opens the file and parses EVERY line on
# every run — the same coupling that made the promotions ledger store 13 (#1975) and
# the provenance journal store 14 (#2225) stores rather than files: a reader that
# reads whole pays for all of history to answer a question about the last stretch of
# it. The shape is copied from store 14 for that reason; the two differences are that
# a turn row carries its age twice (`epoch` and `at`) and that the window is not 30.
#
# The volume, measured 2026-10-06 from `~/lloyd-data/logs/lloyd-agent-worker.log`
# before a single row existed: 8 `[latency]` lines over the log's whole span
# (2026-09-22 → 2026-10-05, 13 days), i.e. ~0.6 spoken replies a day. A row is ~600
# bytes — 574 for the row `tests/test_retention_sweep.py` builds out of
# `TurnTimeline.as_dict()` plus the eight identity fields the worker adds, twelve stage
# deltas and two stamps — so the size is not what this window is for: the parse that
# every reader pays for is.
VOICE_TURNS_FILE = _VOICE_TURNS_MODULE.turns_path(DATA_ROOT)

#: Window for the store, in days. NOT the 30 this sweep uses for its file stores, and
#: the reason is the reader's own floor rather than a different appetite for history:
#: `voice_turn_trend.py` refuses to grade a population below
#: `MIN_ROWS_FOR_VERDICT` (30 rows), and at ~0.6 rows a day a 30-day horizon caps the
#: file at ~18 rows — the bound would then guarantee the store can never hold a
#: population the trend is allowed to verdict, and the nightly job would print
#: `abstain` forever while a green report line said the store was bounded. 90 days
#: holds ~54 rows and is the horizon this file already uses for the one store a person
#: may come back to months later (`SESSION_ARCHIVE_AGE_DAYS`).
#: `tests/test_retention_sweep.py` asserts the window against the trend's floor and
#: the measured daily rate, so a re-windowed sweep that would starve the reader reddens
#: a test instead of quietly making the trend unusable.
VOICE_TURNS_MAX_AGE_DAYS = 90
VOICE_TURNS_ARCHIVE_PREFIX = "turns-archive-"

# ---------------------------------------------------------------------------
# Store 16: pytest's basetemp roots in /tmp (#2418). The only store here with a
# COUNT bound instead of an age window — see the store 16 paragraph in the module
# docstring for why count is the shape the pressure has.
# ---------------------------------------------------------------------------

#: How many `pytest-<N>` run directories the root is allowed to hold. The newest N are
#: kept and every older one is collected, so the value is a ceiling on the PEAK, which is
#: what the tmpfs actually runs out of. Derived from the incident's own arithmetic rather
#: than chosen: #1010's closure measured 500,487 inodes across 27 stale runs — 18,537 a
#: run — so 16 x 18,537 = 296,592 inodes is 28.3% of the 1,048,576-inode tmpfs
#: `agent-services/guardian/tmpwatch.py` watches, where 27 runs at that density is the
#: 100% reading under which the production tree was deleted on 2026-09-22 and 2026-09-29.
#: It also has to sit above the number of pytest sessions that can be in flight at once,
#: because the guarantee that protects a live run is that the newest-numbered dir is never
#: a candidate; one dir per session (xdist workers share their session's root) makes 16 an
#: order of magnitude of slack. `tests/test_retention_sweep.py` asserts both sides.
PYTEST_TMP_MAX_DIRS = 16

#: What a run directory is called. Digits only, and that is not an aesthetic choice:
#: pytest keeps a `pytest-current` symlink to the newest run in the same root, so a
#: `pytest-*` glob would select the one entry that names the run in flight. Anything else
#: in the root is a stray name, left alone and counted apart on the report line.
_PYTEST_RUN_DIR_RE = re.compile(r"^pytest-(\d+)$")


def _pytest_tmp_root() -> Path:
    """The root pytest writes its numbered basetemps into, built the way pytest builds it.

    `tempfile.gettempdir()` plus `getpass.getuser()`, with `"unknown"` when the name
    cannot be resolved — the rules of `_pytest/tmpdir.py` (`get_user()`, and the
    `pytest-of-{user}` join beside it) rather than a restatement from memory. A store
    bounded at a path the writer does not write reports a number and changes nothing,
    which is the failure class this file's own guardrails are about.
    """
    try:
        user = getpass.getuser() or "unknown"
    except Exception:               # every route getpass takes can raise (KeyError, OSError)
        user = "unknown"
    return Path(tempfile.gettempdir()) / f"pytest-of-{user}"


#: The store's root, as a module constant so `tests/test_retention_sweep.py`'s fixture
#: redirects it like every other deletable path here. `/tmp` is not under `DATA_ROOT`, so
#: nothing about the resolved data root reaches it — the same situation as the vault's
#: activity logs and the automod ledger, each of which that fixture also redirects.
PYTEST_TMP_ROOT = _pytest_tmp_root()


def _count_inodes(dir: Path) -> int:
    """How many filesystem objects live under `dir`, itself included.

    The unit the incident on this store was measured in (`df -i`, and #1010's 500,487
    across 27 runs), which is why this store reports inodes and not bytes: /tmp here is a
    tmpfs whose 1,048,576-entry budget runs out while `df -h` still reads 1%. One bounded
    walk, and only over dirs already selected for deletion — walking the whole root would
    be the million-stat scan `tmpwatch` caps its own tick to avoid.
    """
    total = 1
    for path in dir.rglob("*"):
        try:
            path.lstat()
        except OSError:              # a racing unlink: the entry is already not there
            continue
        total += 1
    return total


def sweep_pytest_tmpdirs(apply: bool, *, root: Path | None = None) -> dict:
    """Collect pytest's oldest basetemp dirs once the root holds more than PYTEST_TMP_MAX_DIRS.

    Returns the dict `_pytest_tmp_line` renders: whether the root is there, how many run
    dirs it saw, how many were collected and kept, the inodes that gave back, and `other`
    for entries that are not a `pytest-<digits>` directory. No `now` parameter, because
    there is no age in this rule: a dir is collected for being the lowest-numbered of the
    overage, never for being old, and at or under the bound nothing is collected whatever
    its mtime. `root` is the parameterised root the unit tests seed under, defaulting to
    `PYTEST_TMP_ROOT` read at call time so the fixture's redirection holds.

    Collection order is by the NUMBER in the name, never by mtime or readdir order: pytest
    takes the next number from the highest one present, so the lowest number is the oldest
    run and the highest is the one that may still be writing. An entry whose name parses
    but which is not a real directory (`pytest-current` is that symlink, and a plain file
    named `pytest-7` is not a run) is never a candidate and never deleted.
    """
    root = Path(root) if root is not None else PYTEST_TMP_ROOT
    out = {"apply": apply, "present": False, "seen": 0, "collected": 0, "kept": 0,
           "other": 0, "freed": 0, "refused": None}
    try:
        entries = list(root.iterdir())
    except OSError:                 # absent root: a suite that has never run here, or a
        return out                  # root pytest recreates on its next session
    out["present"] = True

    runs: list[tuple[int, Path]] = []
    for entry in entries:
        m = _PYTEST_RUN_DIR_RE.match(entry.name)
        try:
            a_run_dir = m is not None and entry.is_dir() and not entry.is_symlink()
        except OSError:              # unreadable stat: never a candidate, but never a crash
            a_run_dir = False
        if not a_run_dir:
            out["other"] += 1        # `pytest-current`, strays: this store's bound is not about them
            continue
        runs.append((int(m.group(1)), entry))

    out["seen"] = len(runs)
    if len(runs) <= PYTEST_TMP_MAX_DIRS:
        out["kept"] = len(runs)
        return out                            # the bound holds: nothing is collected

    overage = sorted(runs, key=lambda r: r[0])[:len(runs) - PYTEST_TMP_MAX_DIRS]
    failures = 0
    for _, path in overage:
        try:
            inodes = _count_inodes(path)
            if apply:
                shutil.rmtree(path)
        except OSError as exc:
            failures += 1
            print(f"  ! skip {path.name}: {exc}", file=sys.stderr)
            continue
        out["collected"] += 1
        out["freed"] += inodes
    out["kept"] = out["seen"] - out["collected"]
    if failures:
        out["refused"] = (f"{failures} of {len(overage)} overage dir(s) could not be "
                          "collected — see the `! skip` lines on stderr")
    return out


def _pytest_tmp_line(p: dict) -> str:
    """One store line, same in dry run and apply except the verb.

    The count it prints is the count the run acted on, with the count it saw beside it:
    `0 collected (9 run dir(s) present)` is the bound holding and `0 collected (0 run dir(s)
    present)` is not, and only the latter is a machine whose suite has never run here. The
    inode total is what collection gave back, in the unit the alarm on this store speaks —
    a line that named only dirs could not be compared against the `df -i /tmp` reading
    tmpwatch watches. A dry run says `~N inode(s) to free`, because until the delete
    happens the number is a promise about a tree that is still there.
    """
    label = f"  pytest tmp dirs (keep newest {PYTEST_TMP_MAX_DIRS})"
    if not p["present"]:
        return f"{label}: no store yet — nothing to bound"
    if p["refused"]:
        return (f"{label}: REFUSED ({p['refused']}) — "
                f"{p['collected']} of {p['seen']} run dir(s) collected")
    verb = "collected" if p["apply"] else "would collect"
    seen = f"{p['seen']} run dir(s) present"
    other = "" if not p["other"] else f", {p['other']} non-run name(s) ignored"
    if p["collected"] == 0:
        return f"{label}: 0 {verb} ({seen}{other})"
    tail = (f", {p['freed']:,} inode(s) freed" if p["apply"]
            else f", ~{p['freed']:,} inode(s) to free")
    return (f"{label}: {p['collected']} {verb} "
            f"({seen} → {p['kept']} kept{tail}{other})")


# ---------------------------------------------------------------------------
# Store 22: scratch at the TOP LEVEL of the system temp dir (#3379).
#
# Store 16 bounds ONE family of names inside `/tmp` — pytest's numbered basetemps under
# `pytest-of-<user>/`, on a count. Everything else the loop leaves at the top level is
# bounded by nothing: an action turn that types `mkdir -p /tmp/repro-3153` in Bash names a
# directory no writer in this repository owns, so no age rule anywhere reaches it. Five
# backlog items (#3107, #3237, #3348, #3361, #3373) each closed `done` having deleted
# nothing, because each ended on an owed line reading `human-only: /tmp/<one name>` — a
# path the loop may name but may not remove. This store is what turns that residue into a
# report line instead of a request.
#
# WHY THE WINDOW IS 3 DAYS AND NOT THE 7 THE ITEM ASKED FOR. `/tmp` on this box is tmpfs
# (mounted `rw,nosuid,nodev,nr_inodes=1048576,inode64,…` — no `noatime`, no `relatime`), so
# the whole corpus is uptime-bounded: `agent-services/guardian/tmpwatch.py:227-230` says the
# thing it watches "is bounded by uptime: a reboot clears it to zero", and the uptime
# measured when this item was triaged was 6 d 11 h. A 7-day window has therefore never had 7
# days of life on this machine and would report 0 forever — the same silence
# `systemd-tmpfiles`' own 10d rule kept: that policy ran 2026-10-25T18:09 and took none of
# the three orphans named in the item. 3 days sits inside the reboot interval and inside the
# 7d scratch horizon of stores 11b/21, and `TMP_SCRATCH_KEEP_DIRS` is the second rail, so a
# burst of concurrent probes is never cut mid-flight.
#
# WHY THE CLOCK IS mtime AND NEVER atime. The item asked for mtime AND atime; atime cannot
# be a condition here, because of this file's own mechanism. The report line clause 1 asks
# for an inode total, and the only inode counter in this module is `_count_inodes`, which
# `rglob`-lists every directory it walks — and on a mount with no `noatime`, listing a
# directory IS a read of it. So every directory this store has ever counted, and every
# directory a triage has measured with `find <dir> | wc -l` (which #3348, #3361 and #3373's
# own activity lines all did), carries a same-day atime. A rule requiring an OLD atime would
# be un-satisfiable by the reporting wrapped around it, and
# `tests/test_retention_sweep.py::test_the_temp_store_ages_on_mtime_and_counting_never_un_ages_it`
# proves the delete side never reads atime at all.
# ---------------------------------------------------------------------------

#: How long a top-level temp directory may sit untouched before it is a candidate, aged on
#: its own mtime. 3 days, deliberately UNDER the reboot interval of an uptime-bounded tmpfs —
#: see the block above for why 7, the window the item asked for, has never been able to fire
#: on this box.
TMP_SCRATCH_MAX_AGE_DAYS = 3

#: How many of the most recently touched entries are NEVER candidates, whatever their mtime.
#: Mirrors store 16's newest-N keep for the same reason: the guarantee that protects work in
#: flight is that the freshest entries are not the ones collected. It is a floor of
#: protection and NOT an inode ceiling — one orphan measured 220,043 inodes at triage, so no
#: count of directories bounds inodes here — the age window is what bounds the store.
TMP_SCRATCH_KEEP_DIRS = 16

#: The store's root: the system temp dir itself, and only its top-level entries. A module
#: constant so `tests/test_retention_sweep.py`'s fixture redirects it like every other
#: deletable path in this file. Without that line a unit test reaching `main()` with
#: `--apply` would collect the real `/tmp`, which is the one failure this file's guards
#: exist to make impossible (`_unredirected_destructive_paths` reddens on it).
TMP_SCRATCH_ROOT = Path(tempfile.gettempdir())


def _proc_referenced_paths(proc_root: Path = Path("/proc")) -> list[tuple[str, ...]]:
    """Every absolute path a running process names as its cwd or as one of its open files.

    The liveness evidence for store 22, and the reason it is `/proc` rather than a name
    list: the corpus this store collects is an OPEN set — anything an action turn may type
    after `mkdir -p ` — and a hand-maintained allowlist cannot close an open set (the class
    rule of 2026-09-20, and `tests/test_guardian_tmpwatch.py:289` exists to stop this tree
    growing a `KNOWN_GOOD` list at all).

    `os.readlink` reads the LINK and never the target, so nothing here follows a symlink or
    opens the file it is describing: the scan cannot resurrect a deleted inode, wake a
    device or drain a fifo someone is waiting on. Targets that name no directory
    (`socket:[123]`, `pipe:[9]`, `anon_inode:[…]`) are dropped, because they resolve under
    no directory — which is also why this store is directories-only: a held SOCKET or
    pidfile path (`/tmp/agent-supervisor.sock`, `/tmp/agent-supervisord.pid`, named by
    `agent-services/supervisor/supervisord.conf:2,6`) is protected by not being a directory,
    not by this scan.

    A path the kernel has already unlinked arrives as `<path> (deleted)`; the suffix is
    stripped and the path still counts, because a process holding a file inside a directory
    is exactly the case the rail exists for. Entries are returned as `Path.parts` tuples so
    containment is compared component-wise: a string-prefix test would let `/tmp/foo-bar`
    answer for the candidate `/tmp/foo`.
    """
    out: list[tuple[str, ...]] = []
    try:
        pids = [p for p in proc_root.iterdir() if p.name.isdigit()]
    except OSError:                                  # no /proc: an absent box, or a test root
        return out
    for pid in pids:
        links = [pid / "cwd"]
        try:
            links.extend(list((pid / "fd").iterdir()))
        except OSError:
            pass                                     # another uid's process, or it exited
        for link in links:
            try:
                target = os.readlink(link)
            except OSError:
                continue                             # the process exited mid-scan
            if target.endswith(" (deleted)"):
                target = target[:-len(" (deleted)")]
            if not target.startswith("/"):
                continue                             # socket:[…], pipe:[…], anon_inode:[…]
            out.append(Path(target).parts)
    return out


def _referenced_under(parts: tuple[str, ...],
                      live: list[tuple[str, ...]]) -> bool:
    """True when some live path is `parts` itself or lives inside it, component by component."""
    n = len(parts)
    return any(t[:n] == parts for t in live)


def _abs_path(path: Path) -> Path:
    """Absolute and normalised, WITHOUT resolving symlinks (`abspath`, not `resolve`)."""
    return Path(os.path.abspath(path))


def _tmp_scratch_nested_store_roots() -> list[Path]:
    """Roots of OTHER stores in this file that sit inside `TMP_SCRATCH_ROOT`.

    Store 16's `PYTEST_TMP_ROOT` is a direct child of the temp dir, so this store's entry
    list contains it — and deleting it would unbound store 16 wholesale, taking every pytest
    basetemp in one shot including the numbered run a suite may be writing. That is the same
    hazard store 13 documents for the promotion ledger ("bounding this store would otherwise
    unbound stores 11 and 12"), and the rule takes the same shape: hold the parent.

    Identity, never a name: the comparison is against the constant store 16 itself uses, so
    an entry is held because it IS that root (or contains it), not because of what it is
    called. A directory named `pytest-of-testuser` that is not that root is collected like
    any other — `test_no_name_is_special_in_the_temp_store` pins exactly that.
    """
    return [PYTEST_TMP_ROOT]


def sweep_tmp_scratch(apply: bool, now: float, *, root: "Path | None" = None,
                      proc_root: "Path | None" = None,
                      keep_dirs: "int | None" = None,
                      max_age_days: "int | None" = None) -> dict:
    """Collect the loop's abandoned top-level temp dirs, and only those (#3379).

    A candidate is an entry of `root` that is a real directory (a symlink is never followed
    and never removed — store 7's rule — and a socket, a pidfile or any other plain file is
    not this store's object), owned by the uid running this sweep, that is not one of the
    newest `keep_dirs` entries by mtime, whose OWN mtime is older than `max_age_days`, that
    is neither another store's root nor a directory containing one, and under which no live
    process holds its cwd or any file open. Nothing else is consulted: no name list, no
    atime.

    THE ROOT ITSELF IS NEVER A CANDIDATE — only its entries are walked, and a sweep that
    removed `gettempdir()` would take the X11 sockets, the display locks and every other
    uid's state with it. Entries owned by another uid are neither counted nor touched: the
    uid is the only ownership this sweep can judge, and `/tmp/systemd-private-*`,
    `.X11-unix` and the sandbox uids are nobody's business but theirs.

    A dry run reports the candidate count AND the inode total — the unit a tmpfs runs out in
    — and unlinks nothing: `apply` is the only thing that reaches `shutil.rmtree`. Inodes are
    counted over candidates only, never over kept entries, so the walk stays bounded to the
    trees that are about to go.
    """
    root = Path(root) if root is not None else TMP_SCRATCH_ROOT
    keep = TMP_SCRATCH_KEEP_DIRS if keep_dirs is None else int(keep_dirs)
    days = (TMP_SCRATCH_MAX_AGE_DAYS if max_age_days is None else int(max_age_days))
    out = {"apply": apply, "present": False, "dirs": 0, "stale": 0, "deleted": 0,
           "held_newest": 0, "held_fresh": 0, "held_live": 0, "held_nested": 0,
           "held_link": 0, "held_notdir": 0, "refused": 0, "inodes": 0,
           "horizon_days": days, "keep_dirs": keep}
    try:
        entries = list(root.iterdir())
    except OSError:                 # absent or unreadable root: reported, never created
        return out
    out["present"] = True
    uid = os.getuid()
    live = _proc_referenced_paths(Path(proc_root) if proc_root is not None
                                  else Path("/proc"))
    nested = [_abs_path(p).parts for p in _tmp_scratch_nested_store_roots()]
    cutoff = now - days * 86400

    owned: list[tuple[float, Path]] = []
    for entry in entries:
        try:
            st = entry.lstat()
        except OSError:
            continue                                # vanished mid-walk
        if st.st_uid != uid:
            continue                                # not ours: not counted, never touched
        if entry.is_symlink():
            out["held_link"] += 1                   # never followed, never removed
            continue
        if not entry.is_dir():
            out["held_notdir"] += 1                 # a socket, a pidfile: never a target
            continue
        abs_parts = _abs_path(entry).parts
        if any(nested_parts[:len(abs_parts)] == abs_parts for nested_parts in nested):
            out["held_nested"] += 1                 # another store bounds this one, better
            continue
        owned.append((st.st_mtime, entry))

    out["dirs"] = len(owned)
    owned.sort(key=lambda r: r[0], reverse=True)    # newest first: the keep is by recency
    for index, (mtime, entry) in enumerate(owned):
        if index < keep:
            out["held_newest"] += 1                 # never a candidate, whatever its mtime
            continue
        if mtime >= cutoff:
            out["held_fresh"] += 1
            continue
        if _referenced_under(_abs_path(entry).parts, live):
            out["held_live"] += 1                   # a process is inside it, or holding it
            continue
        out["stale"] += 1
        inodes = _count_inodes(entry)               # lists the tree: reads it, does not age it
        if not apply:
            out["inodes"] += inodes
            continue
        try:
            shutil.rmtree(entry)
        except OSError as exc:
            out["refused"] += 1
            print(f"  ! skip {entry.name}: {exc}", file=sys.stderr)
            continue
        out["deleted"] += 1
        out["inodes"] += inodes
    return out


def _tmp_scratch_line(p: dict) -> str:
    """One report line, identical in both modes except the verb and the `~` of a promise.

    The shape is store 21's: the census first (`of N uid-owned dir(s)`), then every reason a
    directory was NOT taken, named apart, then the action. The two rails a reader needs at
    zero are printed always — the newest keep and the age window — because `0 would delete`
    on a box holding 13 directories is only readable next to the rail that produced the 0;
    the other clauses print only when non-zero. The inode total is the unit the alarm on this
    store speaks: `df -i /tmp` runs out here long before `df -h` notices anything, and a dry
    run says `~N inode(s) candidate` because until the delete happens the number is a promise
    about a tree that is still there.
    """
    label = (f"  /tmp scratch dirs (top-level >{p['horizon_days']}d, "
             f"keep newest {p['keep_dirs']})")
    if not p["present"]:
        head = "no temp root yet"
    else:
        head = f"of {p['dirs']} uid-owned dir(s), {p['held_newest']} held newest"
        head += f", {p['held_fresh']} held <{p['horizon_days']}d"
        if p["held_live"]:
            head += f", {p['held_live']} held open by a process"
        if p["held_nested"]:
            head += f", {p['held_nested']} other store's root"
        if p["held_link"]:
            head += f", {p['held_link']} symlink held (never followed)"
        if p["held_notdir"]:
            head += f", {p['held_notdir']} non-dir entry held"
    tail = f" ({p['refused']} would not remove, left in place)" if p["refused"] else ""
    n = p["deleted"] if p["apply"] else p["stale"]
    verb = "deleted" if p["apply"] else "would delete"
    unit = "freed" if p["apply"] else "candidate"
    promised = "" if p["apply"] else "~"
    return (f"{label}: {head} — {n} {verb}, "
            f"{promised}{p['inodes']:,} inode(s) {unit}{tail}")


def _turn_row_seconds(line: bytes) -> float | None:
    """The age a turn row carries in its own stamp, or None if it carries no readable one.

    Read from the row, not the file: mtime is the age of the LAST spoken turn on a
    file the writer only ever appends to, which would make every row in it as young as
    tonight's. `epoch` (float seconds, written by `TurnTimeline.as_dict`) is the field
    the writer controls and wins when it is a usable number; `at` (ISO-8601 with an
    explicit `Z`) is the fallback through `_iso_seconds`, the same tolerant parser the
    promotions ledger and the provenance journal age on, so one stamped instant means
    one age in all three stores.

    None — kept, counted apart, never aged — is returned for a line that is not JSON
    (a write killed mid-append leaves exactly this), for a JSON value that is not an
    object, and for an object with neither field. Such a row has no age, and a delete
    justified by a field the row does not have is a delete of a row nobody can prove
    was old.
    """
    try:
        row = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(row, dict):
        return None
    epoch = row.get("epoch")
    if (isinstance(epoch, (int, float)) and not isinstance(epoch, bool)
            and epoch > 0):
        return float(epoch)
    return _iso_seconds(row.get("at"))


def sweep_voice_turns(apply: bool, now: float, *, path: Path | None = None,
                      on_attempt=None) -> dict:
    """Fold the turn rows past their own stamp into a month gzip beside the live file.

    Store 14's routine with store 15's window, including the two things that make it
    more than a `grep -v`: rows are copied VERBATIM into
    `turns-archive-<YYYYMM>.jsonl.gz` and the live file is rewritten as the
    concatenation of the kept lines, so a row taken out of the store comes back out of
    the archive byte for byte — and a row is in the archive BEFORE it leaves the live
    file, so a refused rewrite duplicates rather than loses. The append race is the
    same shape (the worker appends under no lock while this builds its replacement), so
    `_rewrite_live_ledger` grafts whatever landed since the snapshot and only renames
    once the size agrees, and refuses rather than step over a turn someone just spoke.

    It never removes the live file and never creates one: an absent store is a box that
    has not spoken yet, `voice_turns.read_rows` reads it as `0 row(s)`, and
    `append_turn` mkdirs on the first row. When every row is archived the file stays,
    empty — the same reason store 14 never unlinks its journal.
    """
    path = Path(path) if path is not None else VOICE_TURNS_FILE
    out = {"apply": apply, "present": False, "before": 0, "after": 0, "bytes": 0,
           "moved": 0, "archived": 0, "undated": 0, "refused": None}
    try:
        raw = path.read_bytes()
    except OSError:               # no store yet — nothing to bound, and none is created
        return out
    out["present"] = True
    out["before"] = out["after"] = len(raw)

    kept: list[bytes] = []
    buckets: dict[str, list[bytes]] = {}
    for line in raw.splitlines(keepends=True):
        seconds = _turn_row_seconds(line)
        if seconds is None:
            out["undated"] += 1            # no age: kept, and named apart on the report
            kept.append(line)
            continue
        if now - seconds <= VOICE_TURNS_MAX_AGE_DAYS * 86400:
            kept.append(line)
            continue
        buckets.setdefault(time.strftime("%Y%m", time.gmtime(seconds)), []).append(line)

    out["moved"] = sum(len(lines) for lines in buckets.values())
    out["bytes"] = sum(len(ln) for lines in buckets.values() for ln in lines)
    if not buckets or not apply:
        # The count a dry run prints is the count the run would write, so the numbers
        # an operator approves `--apply` from and the numbers the apply prints differ
        # in the verb alone.
        return out

    def target_for(month: str) -> Path:
        return path.parent / f"{VOICE_TURNS_ARCHIVE_PREFIX}{month}.jsonl.gz"

    def read_size() -> int:
        return len(path.read_bytes()) if path.is_file() else -1

    try:
        for month, lines in buckets.items():
            _archive_append(target_for(month), lines)
    except OSError as exc:
        out["refused"] = (f"archive append failed ({type(exc).__name__}: {exc}); "
                          "live turn file intact")
        return out

    # The snapshot's OWN end (`len(raw)`), not the file's size now — see the same
    # comment in `sweep_provenance_journal`: a re-read here moves the graft point past
    # any row appended during the archive loop and loses it from both files.
    settled, refusal = _rewrite_live_ledger(path, b"".join(kept), len(raw),
                                           on_attempt=on_attempt, noun="turn file")
    if not settled:
        out["refused"] = refusal
        return out
    out["after"] = read_size()
    out["archived"] = out["moved"]
    return out


def _voice_turns_line(p: dict) -> str:
    """One store line, and one number per mode: what would move, or what did.

    Shaped like the provenance line beside it: an absent store says so rather than
    printing 0 bytes (a box that has never spoken and a box whose rows all left are
    different facts), a refusal says what is intact, and the `undated` tail is its own
    bucket — never folded into the archived count, never hidden behind a 0.
    """
    label = f"  voice turn rows >{VOICE_TURNS_MAX_AGE_DAYS}d"
    tail = ("" if not p["undated"] else
            f" — {p['undated']} undated line(s) kept (no readable stamp)")
    if not p["present"]:
        return f"{label}: no store yet — nothing to bound"
    if p["refused"]:
        return f"{label}: REFUSED ({p['refused']}) — live turn file intact"
    verb = "would archive" if not p["apply"] else "archived"
    if p["moved"] == 0:
        return f"{label}: 0 {verb} ({p['before']} bytes live)" + tail
    if not p["apply"]:
        return (f"{label}: {p['moved']} {verb} ({p['before']} bytes live, "
                f"{p['bytes']} B of it)" + tail)
    return (f"{label}: {p['moved']} {verb} ({p['before']} → {p['after']} bytes live, "
            f"{p['bytes']} B out)" + tail)


# ---------------------------------------------------------------------------
# ── store 18 (#2443/#2559): the fact tree's quarantine siblings ──────────────

#: One directory per KG quarantine RUN, and nothing in the tree had ever bounded
#: them. Two writers make them: `scripts/memory/kg_rebuild.py` renames the whole
#: superseded facts tree to `<vault-derived>/facts-quarantine-<run tag>` on every
#: rebuild that swaps the tree (`:910-912`), and
#: `scripts/memory/quarantine_general_facts.py` (`QUARANTINE_PREFIX` at `:87`,
#: `quarantine_root_for()` at `:172-183`) moves the #2303 `general` residue into a
#: directory of the same shape the moment its `--apply` runs. Measured 2026-10-11:
#: the ONE directory on the box, `facts-quarantine-20260923T070837Z`, held 2,763,896
#: bytes across 2,683 files by `_bytes_under`'s own measure — 7.5 MiB of
#: block-rounded disk on `du -sh` — and had been growing unbounded since 2026-09-23,
#: with a second one pending behind #2557's still-unapplied `--apply`.
FACTS_QUARANTINE_GLOB = "facts-quarantine-*"

#: 30, the uniform delete horizon of this file, and the same horizon #1644 set on the
#: quarantine-shaped store beside it (`WORKTREE_DIR_MAX_AGE_DAYS`). The reason is that
#: item's ruling and not the number: a forensic hold without a horizon is an unbounded
#: store wearing the name of a policy. What the horizon does NOT do is make the delete
#: unconditional — a directory whose run tag cannot be parsed is held whatever its
#: age, so the only thing that can age out is a quarantine with a stated instant on it.
FACTS_QUARANTINE_MAX_AGE_DAYS = 30

#: `<prefix><YYYYMMDD>T<HHMMSS>Z>`, the tag BOTH writers emit: `run_tag()` in
#: `quarantine_general_facts.py:186-192` and `kg_rebuild.py:910`'s own
#: `strftime("%Y%m%dT%H%M%SZ")`, UTC in both. The prefix is cut out of the glob rather
#: than written twice, so the name the sweep matches and the name it can age on cannot
#: drift apart.
FACTS_QUARANTINE_PREFIX = FACTS_QUARANTINE_GLOB.removesuffix("*")
FACTS_QUARANTINE_TAG_RE = re.compile(re.escape(FACTS_QUARANTINE_PREFIX) + r"(\d{8}T\d{6}Z)$")

#: The vault-derived root: the directory that HOLDS the facts tree, which is the
#: quarantine's parent and therefore the glob's root. Derived from `DATA_ROOT` like
#: every store in this file and not read off `app.paths.VAULT_DERIVED_ROOT`, for two
#: reasons that are #1415 and #1010 in one line: `app.paths` anchors to whatever tree
#: imports it — a round's worktree gets `.lloyd-data` inside the checkout, and the
#: banner this script prints at import says so — and a constant that only ever names
#: the live root cannot be redirected into a fixture, which is how a test about
#: deleting a 2.7 MB tree ends up deleting that tree instead. For the default facts
#: root the two spellings name the same directory, which
#: `tests/test_retention_sweep.py` pins by the relative join, never the absolute.
FACTS_QUARANTINE_ROOT = DATA_ROOT / "_pipeline" / "vault-derived"

#: Cap on how many candidate and held names one report line prints. The window bounds
#: the store, so a line that named every directory in it would only ever be long on a
#: tree that had just gone past its horizon; the count printed beside it never lies.
FACTS_QUARANTINE_NAMES_SHOWN = 5

#: Past how many days a HELD quarantine directory is counted as overdue for a ruling.
#: #2793, the third owed entry of #2585, which ruled on 2026-10-15 that the
#: unparseable-run-tag hold stays as the sanctioned way to hold a `facts-quarantine-*`
#: directory and that what it was owed was age visibility, not removal — a hold nobody
#: can see the age of is a hold nobody is ever asked to end.
#:
#: A REPORTING THRESHOLD, not a deletion horizon, exactly like
#: `BRANCH_UNREACHABLE_HOLD_DAYS` above: the only thing it does is append
#: `N held past 90d (ruling due)` to the report line, and no delete path reads this
#: number. Selection stays what it has been — the delete reaches a quarantine only on an
#: age its own name states — so a directory named past this threshold at 900d is still
#: standing, and still counted. An entry with no readable age is never counted toward it:
#: `no age readable` is not a young directory, and a directory with no age has no age for
#: anyone to rule on.
FACTS_QUARANTINE_HOLD_RULING_DAYS = 90


def facts_quarantine_age(path: Path, now: float | None = None) -> tuple[float | None, str]:
    """(age in days, where the age came from) for one quarantine directory.

    Three sources, and the third is the whole point of the function:

    * ``"tag"`` — the name carries a `<YYYYMMDD>T<HHMMSS>Z` run tag, so the age is the
      instant the run stated, not the instant the filesystem last noticed the
      directory. A rename carries an mtime that a `cp -a`, a restore, or a reader that
      touched the tree can rewrite; the tag cannot be rewritten by any of those without
      renaming the quarantine, which is a decision with a name on it.
    * ``"mtime"`` — the name is the bare prefix with no tag at all. There is no stated
      instant to read, so the directory's own mtime is the only age there is, and it is
      used.
    * ``"unparseable"`` — the name carries something after the prefix that is not a
      valid UTC instant (`facts-quarantine-manual-hold`, or a `20261340T000000Z` with a
      month nobody has). The age is still reported from the mtime, because a line that
      says `?` is a line an operator cannot triage — but the source string is the
      caller's signal to HOLD it. A directory is deleted on this rung only on an age the
      name itself states: a name the sweep cannot read is a directory somebody made by
      hand, and hand-named residue is exactly what the hold rule exists to protect.
    """
    now = now if now is not None else time.time()
    m = FACTS_QUARANTINE_TAG_RE.match(path.name)
    tag = None
    if m:
        try:
            tag = datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            # Tag-shaped, so the regex matched, and still not a real instant: the one
            # shape `strptime` accepts and the calendar refuses.
            tag = None
    if tag is not None:
        return (now - tag.timestamp()) / 86400.0, "tag"
    source = "mtime" if path.name == FACTS_QUARANTINE_PREFIX else "unparseable"
    try:
        return (now - path.stat().st_mtime) / 86400.0, source
    except OSError:
        # A directory that cannot be statted has no age at all, and no age is never a
        # delete. The caller keeps it in `held`, reported with the reason.
        return None, source


def facts_quarantine_deletable_on(now: float | None,
                                  age: float | None) -> str | None:
    """The UTC date one quarantine directory becomes a delete candidate, or None if held.

    #2585. The store reported an in-window directory as part of a bare `2 within 30d`, which is
    a count with no date in it: the expression that says WHEN these directories die is the same
    comparison the delete already makes (`age > FACTS_QUARANTINE_MAX_AGE_DAYS`), and it appeared
    nowhere a human reads before the delete happened. This is that comparison solved for its
    boundary, so no second horizon number exists to drift against the first — the basis is the
    directory's own age on the store's own basis (tag instant, or mtime for a renamed directory,
    which is the `age` the caller already holds) and the answer is the date
    `basis + FACTS_QUARANTINE_MAX_AGE_DAYS` falls on in UTC.

    A date and not an instant: the horizon is a count of days, and a second-granularity stamp
    would promise a precision the comparison does not carry.

    `age is None` is the held case and returns None: a directory whose tag does not parse has no
    boundary to name, which is exactly why the delete never selects it. The caller prints `held`
    rather than inventing a date for a directory it is never going to delete.
    """
    if age is None:
        return None
    basis = (now if now is not None else time.time()) - age * 86400.0
    return datetime.fromtimestamp(basis + FACTS_QUARANTINE_MAX_AGE_DAYS * 86400.0,
                                  timezone.utc).date().isoformat()


def sweep_facts_quarantine(apply: bool, now: float,
                           *, root: Path | None = None) -> dict:
    """Remove (or, with `apply` false, name and size) a quarantine past its window.

    The root is the vault-derived directory and the glob is `facts-quarantine-*`, which
    is why the live facts tree is untouchable here rather than protected by anything:
    `facts` does not match that glob. The `kg-quarantine-<tag>.sqlite` (and its
    `-wal`/`-shm`) siblings `kg_rebuild.py:912` renames beside the directory share this
    root and share no rule with it: they are store 34's `KG_QUARANTINE_GLOB` since #4767,
    aged on their own name tag by store 34's own horizon and keep, not by this store's
    `FACTS_QUARANTINE_MAX_AGE_DAYS`. Nothing here reaches them and nothing of theirs
    reaches here — `test_the_two_new_arms_never_reach_the_live_stores_beside_them` reads
    a `facts-quarantine-*` directory's bytes back across an APPLY of both new arms. The
    pending ruling named a few lines above this docstring is the 90-day hold on a
    quarantined FACTS TREE, a question with one owner and no analogue in store 34.

    `apply` false reads everything and writes nothing — no `mkdir`, no rename, no
    unlink — and still computes each candidate's byte total, because the dry run is the
    operator's only sight of what an `--apply` is about to remove. Symlinks are skipped
    rather than followed, store 7's rule: `rmtree` would take the link either way and
    the report would have counted a target its delete never delivered.
    """
    store = Path(root) if root is not None else FACTS_QUARANTINE_ROOT
    out: dict = {"apply": bool(apply), "root": store, "present": store.is_dir(),
                 "candidates": [], "held": [], "bytes": 0, "freed": 0,
                 "removed": 0, "in_window": 0, "in_window_dirs": [],
                 "not_a_dir": 0, "unreadable": 0}
    if not out["present"]:
        # The state of a box that has never run a rebuild swap or a #2557 `--apply`:
        # nothing to bound, reported as zero rather than created — a sweep that mkdirs
        # what it came to delete cannot tell "nothing quarantined" from "not yet
        # quarantined", and the second one is a fact an operator needs.
        return out
    for path in sorted(store.glob(FACTS_QUARANTINE_GLOB)):
        try:
            if path.is_symlink() or not path.is_dir():
                out["not_a_dir"] += 1
                continue
            age, source = facts_quarantine_age(path, now)
        except OSError:
            out["unreadable"] += 1
            continue
        if source == "unparseable" or age is None:
            out["held"].append({"name": path.name, "bytes": _bytes_under(path),
                                "age_days": None if age is None else round(age, 1),
                                "why": ("run tag is not a parseable instant"
                                        if source == "unparseable" else "no age readable")})
            continue
        if age > FACTS_QUARANTINE_MAX_AGE_DAYS:
            cand = {"name": path.name, "bytes": _bytes_under(path),
                    "age_days": round(age, 1)}
            out["candidates"].append(cand)
            out["bytes"] += cand["bytes"]
            continue
        out["in_window"] += 1
        # #2585: named with the date it dies, not folded into a count. `age` here is the SAME
        # number the comparison above just rejected, and `now - age` is the directory's own
        # basis instant on this store's own basis (tag, or mtime for a renamed directory), so
        # the date printed is that basis advanced by the horizon being compared against —
        # never a second copy of the horizon that could drift from it.
        out["in_window_dirs"].append({
            "name": path.name,
            "deletable_on": facts_quarantine_deletable_on(now, age),
            "source": source,
        })
    if apply:
        for cand in out["candidates"]:
            shutil.rmtree(store / cand["name"])
            cand["removed"] = True
            out["freed"] += cand["bytes"]
            out["removed"] += 1
    return out


def _facts_quarantine_line(p: dict) -> str:
    """One line, same shape in both modes: the count, the bytes, and each name.

    Dry run prints `candidate` where apply prints `freed`, exactly like the session
    archive line's `gzipped`/`candidate` pair, and every other token is identical — the
    operator comparing the weekly dry run against the approved run has to be able to
    diff them word for word and see only the verb move. The names are the point: a
    count and a byte total bound a store, but it is the name that says WHICH quarantine
    run, and this is the one line whose delete takes a whole superseded fact tree.

    #2793 adds one segment to the held case and changes no other token: `N held past 90d
    (ruling due)`, printed only when some held directory's reported age is past
    `FACTS_QUARANTINE_HOLD_RULING_DAYS`. It is absent, not zero, when nothing is overdue,
    so a week's line differs from last week's only when a hold has actually aged past the
    threshold — and the `held, never deleted` segment above it keeps printing its names,
    bytes and reasons exactly as it did.
    """
    verb = "freed" if p["apply"] else "candidate"
    count = p["removed"] if p["apply"] else len(p["candidates"])
    head = (f"  facts quarantine ({FACTS_QUARANTINE_GLOB} "
            f">{FACTS_QUARANTINE_MAX_AGE_DAYS}d): {count} dir(s), "
            f"{p['bytes'] / 1024:.0f} KiB {verb}")
    notes = [f"{c['name']} {c['bytes'] / 1024:.0f} KiB"
             for c in p["candidates"][:FACTS_QUARANTINE_NAMES_SHOWN]]
    extra = len(p["candidates"]) - FACTS_QUARANTINE_NAMES_SHOWN
    if extra > 0:
        notes.append(f"+{extra} more")
    if p["held"]:
        held = [f"{h['name']} {h['bytes'] / 1024:.0f} KiB ({h['why']})"
                for h in p["held"][:FACTS_QUARANTINE_NAMES_SHOWN]]
        if len(p["held"]) > FACTS_QUARANTINE_NAMES_SHOWN:
            held.append(f"+{len(p['held']) - FACTS_QUARANTINE_NAMES_SHOWN} more")
        notes.append("held, never deleted: " + ", ".join(held))
        # #2793: the hold's AGE, which until now existed in the report dict
        # (`held[i]["age_days"]`, computed for the line and thrown away by it) and nowhere
        # a person read it. Counted over every held entry and not over the capped names
        # above — `FACTS_QUARANTINE_NAMES_SHOWN` bounds the names because those grow with
        # the runs, and the count beside them never lies, which is the same rule the
        # candidate list follows. An entry whose age could not be read is excluded on
        # purpose: `age_days` is None only where `stat()` raised — `no age readable` on the
        # bare-prefix name that has no other age source — and a directory with no age has no
        # age for a ruling to be due on. Counting it would put a figure on the line that the
        # sweep cannot justify, which is the failure the whole store is written against.
        # Nothing here selects or deletes: `held` is by construction the never-delete set.
        due = sum(1 for h in p["held"]
                  if h.get("age_days") is not None
                  and h["age_days"] > FACTS_QUARANTINE_HOLD_RULING_DAYS)
        if due:
            notes.append(f"{due} held past {FACTS_QUARANTINE_HOLD_RULING_DAYS}d (ruling due)")
    quiet = []
    if p["in_window"]:
        # #2585: the directory names and their dates, not a bare count. `FACTS_QUARANTINE_NAMES_SHOWN`
        # caps the candidate and held lists above because those grow with the number of runs, and a
        # Muse-shaped `+N more` is the right shape for thousands of rows; this list is one entry per
        # quarantine directory, which is one per attended maintenance run. It is also not truncated on
        # purpose: the failure this line exists to prevent was a quarantine directory sitting inside
        # the word `2`, whose date nobody could read, and a list that could hide an entry would
        # reproduce it at scale.
        quiet.append(
            f"{p['in_window']} within {FACTS_QUARANTINE_MAX_AGE_DAYS}d ("
            + "; ".join(f"{d['name']} deletable from {d['deletable_on']}"
                        for d in p["in_window_dirs"]) + ")")
    if p["not_a_dir"]:
        quiet.append(f"{p['not_a_dir']} non-directory skipped")
    if p["unreadable"]:
        quiet.append(f"{p['unreadable']} unreadable")
    if not p["present"]:
        quiet.append("no vault-derived root")
    if quiet:
        notes.append(", ".join(quiet))
    return f"{head} — {'; '.join(notes)}" if notes else head


# Store 31: the `facts-snapshot-*` undo trees — the other tenant of store 18's root (#4592).
# The one store this sweep bounds on a CONJUNCTION: a directory goes only when it is BOTH
# past a horizon AND outside a keep-count.
# ---------------------------------------------------------------------------

#: The store, spelled out rather than written as `FACTS_QUARANTINE_ROOT` so the two arms
#: of this root stay redirectable apart: the test fixture registers a store in its
#: tmp_path by CONSTANT NAME, and two glob that shared one constant could not be aimed at
#: different trees. Their policies are nothing alike either — 90 days and keep-last-200 for
#: the quarantine, 30 days and keep-newest-7 here — so one name would invite a reader to
#: expect them to move together.
FACTS_SNAPSHOT_ROOT = DATA_ROOT / "_pipeline" / "vault-derived"

#: The glob, and it is this store's ALONE. The same root holds `facts/` — the live tagged
#: fact tree, the largest directory under the data root — store 18's `facts-quarantine-*/`,
#: the `kg-quarantine-<tag>.sqlite` sibling and `entity-vectors.prev-<YYYYMMDD>/`, the dated
#: rename of a live store. The last two were named here as matching nothing from #2557 until
#: #4767 gave each an arm of its own — stores 34 and 35 — so what this comment claims now is
#: only that THIS glob reaches none of them, which is the narrower and still-true statement.
#: A glob widened to `facts-*` would reach the live tree and a month
#: of quarantine content that is a different store's to decide about, so
#: `test_the_snapshot_glob_reaches_neither_the_live_tree_nor_the_quarantine_nor_kg` pins the
#: bytes of each of those three beside an APPLY. Bounding this glob does not bound the
#: root: `store-backups/` — 178 files and ~11 GB of `kg-stranded-*` and daily `kg-v4-*`
#: database copies at 2026-12-01 — still matches no glob in this file, and whether it joins
#: this family is a ruling #4767 left owed. No line this sweep prints may call the root
#: fully bounded while a name in it has no arm.
FACTS_SNAPSHOT_GLOB = "facts-snapshot-*"

#: How far back a snapshot is owed at all: 30 days — the same horizon store 18 gives the other
#: facts tree in this root (`FACTS_QUARANTINE_MAX_AGE_DAYS = 30`, with a 90-day
#: `FACTS_QUARANTINE_HOLD_RULING_DAYS` on top of it for the #2557 case, which has no analogue
#: here because no ruling is pending on a snapshot). A quarantined `facts/` tree can be the
#: only copy of the facts a rebuild superseded; a snapshot is not that. It is `cp -al`'d from the LIVE `facts/` tree a retag is about to
#: rewrite, so almost every file in it is the same inode the live tree still holds — the
#: bytes it is really costing are the ones the nightly rewrite has replaced since, which is
#: what the one directory on the box had grown to: 229 MB on disk against 126 MB apparent
#: over 41,375 `.md` files at 2026-11-26, 40 days after it was taken. Thirty days is long
#: enough that a retag performed this month is recoverable this month, and it is the horizon
#: the sibling store in this same root already runs on, so the two facts trees here are not
#: aged on two different rules.
FACTS_SNAPSHOT_MAX_AGE_DAYS = 30

#: How many snapshots survive whatever their age: 7, and the number is not this store's to
#: choose. `skills/retag-untagged-facts/SKILL.md` Step 4 already keeps the newest 7 of
#: exactly these directories, and `tests/test_autonomy_jobs_doc_claims.py` reads that 7 out
#: of the skill's own shell line and asserts it — so a different number here would be one
#: claim with two owners and two values, which is the #4480 shape this file keeps getting
#: called out for. The skill's 7 is not edited by this round.
FACTS_SNAPSHOT_KEEP = 7

FACTS_SNAPSHOT_PREFIX = FACTS_SNAPSHOT_GLOB.removesuffix("*")

#: The same run-tag rule store 18 carries, and for the same reason: a snapshot's mtime is
#: the mtime of the last file `cp -al` touched in it, so a directory aged on mtime is aged
#: on the copy, not on the run. A name with no tag, or one whose tag is not a parseable UTC
#: instant, is HELD and counted apart rather than aged on a guess — the one case where
#: guessing would delete an undo tree nobody has dated.
FACTS_SNAPSHOT_TAG_RE = re.compile(
    re.escape(FACTS_SNAPSHOT_PREFIX) + r"(\d{8}T\d{6}Z)$")


def _facts_snapshot_age(path: Path, now) -> tuple[float | None, str]:
    """(age in days, where it came from) for one snapshot directory.

    `source` is `"tag"`, `"unparseable"` or `"untagged"`, and the only way in is the name:
    mtime is never consulted, which is why the node that seeds an undated directory touches
    it to 2020 and still expects it present afterwards. `now` takes a `datetime` or an epoch
    float, because the call site has a `datetime` and the tests read better passing the
    instant the file's other frozen dates are datetimes — the same tolerance
    `facts_quarantine_stamp` has for the same reason.
    """
    match = FACTS_SNAPSHOT_TAG_RE.match(path.name)
    if match is None:
        return None, "untagged"
    try:
        stamp = datetime.strptime(
            match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None, "unparseable"
    now_ts = now.timestamp() if isinstance(now, datetime) else float(now)
    return (now_ts - stamp.timestamp()) / 86_400.0, "tag"


def _facts_snapshot_size(path: Path) -> tuple[int, int]:
    """(bytes, files) under one snapshot tree, having first counted its links.

    `_bytes_under` alone would be the store-18 answer, and it is the wrong one here. That
    helper refuses an inode it has already seen, and every file in a `cp -al` tree shares an
    inode with the LIVE `facts/` tree, so on the box's own snapshot it returns 0 — a sweep
    that reported `0 KiB` for a directory holding 41,375 files is a report nobody can act
    on. Counting every link is also the honest figure for what the tree occupies: the live
    tree paid for the inode once, but the directory cannot be deleted until the LAST link
    goes, and the divergence between the two numbers is exactly what the box measured — 229
    MB on disk against 126 MB apparent at 2026-11-26 over 41,375 `.md` files.
    """
    total = files = 0
    for dirpath, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += (Path(dirpath) / name).stat().st_size
            except OSError:
                continue
            files += 1
    return total, files


def sweep_facts_snapshot(apply: bool, now: float, *, root: Path | None = None,
                         keep: int = FACTS_SNAPSHOT_KEEP,
                         max_age_days: int = FACTS_SNAPSHOT_MAX_AGE_DAYS) -> dict:
    """Bound the `facts-snapshot-*` undo trees store 18 shares its root with (#4592).

    `skills/retag-untagged-facts/SKILL.md` Step 1 takes one of these before it writes a
    byte: `cp -al ~/lloyd-data/_pipeline/vault-derived/facts
    <snapshot>`, 41,375 files last time it ran, an hour of work behind it. Its Step 4 prunes
    the store down to the newest 7 — as a SHELL LINE in that SKILL.md. There is no python
    for it, which `config.yaml`'s `data_trip_hold` note says in as many words ("NOT in its
    python script — so a task-id hold is the only thing can ever cover it"), and the task
    that would run it (#98) is parked: Alan ruled it spent on 2026-10-17 (round #2905, vault
    commit c6c3dd93, machine-readable `parked:` key, #3016), and `workers.db`'s `runs` table
    has ZERO rows for 98 against 25 for #79. So the pruner was prose in a job that had never
    run, while the store was created by whoever performed the repair the attended task
    attends — which happened on 2026-10-17 and left 229 MB behind, invisible to every store
    in this file: `git grep -c facts-snapshot -- scripts/groundskeeper/retention-sweep.py`
    read 0 until this section. Every attended re-run added another ~230 MB.

    The bound is the CONJUNCTION, and both halves are load-bearing:

    * **horizon only** would delete the one directory on the box on the first applying run
      — it is 40 days old, so it is past any horizon, and it is also the newest snapshot
      there is. That is a month of pre-existing undo content gone on the sweep that arrives
      to protect it, which is the failure the item names and the reason
      `test_a_forty_day_old_snapshot_inside_the_newest_seven_survives_the_first_apply` seeds
      eight directories ALL past the horizon and expects exactly one deletion.
    * **keep-only** would let a directory taken yesterday count against nobody and a
      directory taken in 2027 sit forever as long as six newer ones existed: an
      attended-retag burst would keep seven fresh snapshots and the seventh would age into
      a decade-old tree that is nobody's undo any more.

    So: a directory is a candidate when its tag puts it past `max_age_days` AND it is not
    among the newest `keep` by tag. Everything else is kept and counted — `kept_newest` is
    how many the keep rail holds (the newest `keep` of the tag-dated ones, `min(keep,
    tag_dated)`), and `untagged` / `unparseable` are held apart. Age comes from the RUN TAG,
    never mtime; a name with no parseable instant is held, not guessed; the root is never
    created; symlinks are skipped and never followed. `root` defaults to the
    `vault-derived` directory store 18 already walks, and is a parameter so the test aims it
    at a tree of tags.
    """
    store = Path(root) if root is not None else FACTS_SNAPSHOT_ROOT
    keep = max(0, int(keep))
    out = {"apply": bool(apply), "root": store, "present": store.is_dir(),
           "keep": keep, "max_age_days": int(max_age_days),
           "tag_dated": 0, "untagged": 0, "unparseable": 0, "not_a_dir": 0,
           "unreadable": 0, "kept_newest": 0, "over_age": 0, "kept": 0,
           "candidates": [], "protected": [], "bytes": 0, "freed": 0, "removed": 0}
    if not out["present"]:
        return out

    dated: list[tuple[float, Path]] = []
    try:
        entries = sorted(store.glob(FACTS_SNAPSHOT_GLOB))
    except OSError:
        out["unreadable"] += 1
        entries = []
    for path in entries:
        try:
            # A symlink is skipped and never followed, exactly as store 18's walker does
            # it: one aimed at a tree OUTSIDE the data root turns a snapshot prune into a
            # delete of someone else's directory, and `rmtree` would not notice.
            if path.is_symlink() or not path.is_dir():
                out["not_a_dir"] += 1
                continue
            age, source = _facts_snapshot_age(path, now)
        except OSError:
            out["unreadable"] += 1
            continue
        if source == "untagged":
            out["untagged"] += 1
            continue
        if source == "unparseable":
            out["unparseable"] += 1
            continue
        out["tag_dated"] += 1
        dated.append((age, path))

    out["kept_newest"] = min(keep, len(dated))
    # The keep window is the newest `keep` by tag; the youngest snapshot has the SMALLEST
    # age, so the window is the head of the age-ascending sort and the rail cannot be
    # defeated by nine candidates sorting ahead of two recent directories.
    protected = {path for _, path in sorted(dated, key=lambda pair: pair[0])[:keep]}
    out["protected"] = [path.name for _, path in sorted(dated, key=lambda pair: pair[0])
                        if path in protected]
    horizon = float(out["max_age_days"])
    stale = [(age, path) for age, path in dated if age > horizon]
    out["over_age"] = len(stale)
    # Oldest first: the list is what a human reads to see what the sweep is taking, and the
    # first name in it should be the one nobody can object to.
    for age, path in sorted(stale, key=lambda pair: -pair[0]):
        if path in protected:
            continue
        size, files = _facts_snapshot_size(path)
        out["candidates"].append({"name": path.name, "path": path, "age": int(age),
                                  "bytes": size, "files": files})
        out["bytes"] += size
    out["kept"] = out["tag_dated"] - len(out["candidates"])

    if apply:
        for cand in out["candidates"]:
            try:
                shutil.rmtree(cand["path"])
                out["removed"] += 1
                out["freed"] += cand["bytes"]
            except OSError as exc:
                print(f"    ! retention-sweep: could not remove "
                      f"{cand['path'].name}: {exc.strerror or exc}")
    return out


def _facts_snapshot_line(p: dict) -> str:
    """The store line for one facts-snapshot pass, word-identical in dry run and apply
    except that `candidate` reads `freed` and carries what was taken.

    The per-directory names carry bytes AND file counts, because this store is measured in
    hardlink trees: 229 MB on disk against 126 MB apparent is the same directory, and a
    count of directories alone says nothing about what a candidate is worth. `freed` is 0
    until the apply has confirmed each `rmtree` — the rule this file states for every
    byte-bearing store.
    """
    verb = "freed" if p["apply"] else "candidate"
    count = p["removed"] if p["apply"] else len(p["candidates"])
    head = (f"  facts snapshot dirs ({FACTS_SNAPSHOT_GLOB} >{p['max_age_days']}d, "
            f"keep newest {p['keep']}): {count} dir(s), "
            f"{p['bytes'] / 1024:.0f} KiB {verb}")
    notes: list[str] = []
    if p["candidates"]:
        named = ", ".join(
            f"{c['name']} {c['bytes'] / 1024:.0f} KiB/{c['files']}f"
            for c in p["candidates"][:FACTS_QUARANTINE_NAMES_SHOWN])
        extra = len(p["candidates"]) - FACTS_QUARANTINE_NAMES_SHOWN
        notes.append(f"{named}" + (f" (+{extra} more)" if extra > 0 else ""))
        notes.append(f"{p['tag_dated']} tag-dated, {p['kept']} kept, "
                     f"{p['kept_newest']} by the keep rule")
    if p["untagged"] or p["unparseable"]:
        notes.append(f"{p['untagged']} untagged, {p['unparseable']} with a tag that "
                     "is not an instant — HELD, a snapshot with no date in its name is "
                     "nobody's to age")
    if p["not_a_dir"]:
        notes.append(f"{p['not_a_dir']} not a directory (or a symlink) — skipped, never "
                     "followed")
    if p["unreadable"]:
        notes.append(f"{p['unreadable']} unreadable, left alone")
    quiet: list[str] = []
    if not p["candidates"]:
        quiet.append("nothing to reclaim")
    if not p["present"]:
        quiet.append("no vault-derived root")
    if quiet:
        notes.append(", ".join(quiet))
    return f"{head} — {'; '.join(notes)}" if notes else head


# Store 17: the dated tool-quality row sets (#2472) — the one store this sweep
# REPORTS and does not bound.
# ---------------------------------------------------------------------------

#: The store, the same join `app.paths.TOOL_QUALITY_DIR` makes. The writer owns the
#: directory through `app.paths`, which this script deliberately does not import (it is
#: where the marker-checked data root lives — see the `DataRootMissing` refusal above),
#: so the join is spelled here against the `DATA_ROOT` both files resolve by the same
#: rules. `test_the_tool_quality_store_is_the_directory_its_writer_writes` pins the two
#: spellings to the same place relative to the same root, which is the only way this
#: constant can be wrong: a report line about a directory no writer writes.
TOOL_QUALITY_DIR = DATA_ROOT / "eval" / "tool-quality"

#: What the report line calls the store, after the label and inside the brackets. A
#: constant rather than a `relative_to` at print time because the test fixture redirects
#: `TOOL_QUALITY_DIR` into a tmp_path — and a name that drifted from the real join would
#: read as a store the sweep invents.
TOOL_QUALITY_STORE_LABEL = "eval/tool-quality/"


def sweep_tool_quality(apply: bool, *, path: Path | None = None,
                       data_root: Path | None = None) -> dict:
    """Count the tool-quality store. `apply` is accepted and ignored, on purpose.

    `app/tool_quality.py` writes one `YYYY-MM-DD.json` per run, deletes its own rows
    older than its own `RETENTION_DAYS` inside its own `sweep()` (`prune_store()`), and is
    the only writer this directory has. One delete transition needs one writer: a sweep
    that pruned these files too would age the same rows under two windows, and when a row
    vanished early there would be no way to say which of the two rules did it. So the
    parameter that every other store in this file takes exists here only so this store can
    be called from the same place in `main()` in both modes and prove on the way that
    NEITHER mode touches anything — the test that pins it passes `apply=True`.

    An absent directory is the state of this box today and reports as `0 files` rather
    than raising, because nothing schedules the writer yet: a store with no measurements
    is not a store that leaked, and the line that says so has to print on the run where it
    becomes false. The directory is never created here — a sweep that `mkdir`s what it
    only counts would leave the report unable to tell "empty" from "not yet".
    """
    store = Path(path) if path is not None else TOOL_QUALITY_DIR
    out = {"apply": bool(apply), "present": False, "files": 0, "bytes": 0,
           "oldest": None, "other": 0,
           # The census that rides this line (#4741), taken BEFORE the absent-store return
           # below: `eval/tool-quality/` is absent on this box, which is the ordinary state,
           # and a report that lost the eval evidence line whenever the store it rides is
           # missing would be an inventory with a hole in exactly the case it is usually run.
           "evidence": _eval_evidence_census(data_root)}
    try:
        entries = sorted(store.iterdir())
    except OSError:
        # Absent, unreadable, or not a directory: all three mean "no rows here", and
        # `iterdir` raises rather than returning empty for every one of them.
        return out
    out["present"] = True
    days = []
    for entry in entries:
        try:
            if not entry.is_file():
                out["other"] += 1
                continue
            out["files"] += 1
            out["bytes"] += entry.stat().st_size
        except OSError:
            # Same rule as store 16's `st_size = None`: the entry is counted apart, so a
            # file that cannot be opened never lands in `0 files` and never stops the line.
            out["other"] += 1
            continue
        if _TOOL_QUALITY_MODULE._DAY_FILE_RE.match(entry.name):
            days.append(entry.name[:10])
    out["oldest"] = min(days) if days else None
    return out


#: How a second ruling is attached to a printed store line: a space, a pipe, a space, never a
#: leading indent. Two spaces anywhere in the first column of this report's indented block
#: makes the line its own store to `tests/test_retention_sweep.py::_store_report_lines`, which
#: is the count `skills/retention-sweep/SKILL.md` and task #79 both enumerate — so a segment
#: that broke onto its own line would cost a recount to describe bytes this sweep cannot
#: bound (#4741). #4427's store 32 line uses the same separator for the same reason.
EVAL_SEGMENT_SEPARATOR = " | "


def _tool_quality_line(p: dict) -> str:
    """The count, the age and the bytes, and on the line who holds the window.

    Same shape as its neighbours — an absent store says `0 files` rather than raising, the
    undated bucket stays its own number — with one difference the tail states outright:
    there is no `would delete N` / `deleted N` verb here in either mode, because there is
    no delete. The window it quotes is `_TOOL_QUALITY_MODULE.RETENTION_DAYS`, read at print
    time, so the number cannot outlive the writer that sets it.
    """
    label = f"  tool-quality rows ({TOOL_QUALITY_STORE_LABEL})"
    window = _TOOL_QUALITY_MODULE.RETENTION_DAYS
    tail = (f" — REPORT ONLY: self-bounding at {window}d by app/tool_quality.py;"
            " this sweep deletes nothing here")
    if p["other"]:
        tail += f" ({p['other']} non-file entr{'y' if p['other'] == 1 else 'ies'} not counted)"
    head = (f"{label}: 0 files, no dated file, 0 B" if not p["files"]
            else f"{label}: {p['files']} files, oldest {p['oldest'] or 'no dated file'}, "
                 f"{p['bytes']} B")
    return head + tail + EVAL_SEGMENT_SEPARATOR + _eval_evidence_segment(p["evidence"])


# The eval corpus/trial class, counted by the line above and bounded by nobody (#4741)
# ---------------------------------------------------------------------------

#: The two shapes, held as STRINGS and a compiled pattern rather than as module-level `Path`s.
#: That is clause 5's own rail deciding the data model: a `Path` constant naming `eval-out/`
#: would be a path this module resolves, which is precisely what
#: `test_no_store_the_sweep_resolves_lands_on_the_eval_corpus_or_a_trial_dir` refuses
#: in `tests/test_retention_sweep.py`, and that node's decoy proves the guard can see such a
#: constant at all. The census
#: reaches both shapes by joining them onto the data root at call time, so the class is
#: described here without anything in this module pointing at it.
EVAL_OUT_NAME = "eval-out"
EVAL_RUNS_PARENT_NAME = "eval"
#: A run dir is all digits: `3076`, `1486`. The digits rule is also what keeps the eval
#: neighbours that ALREADY have rulings out of the class without an exclusion list to drift —
#: `baselines`, `tool-quality` and `measurements` are not digits, and neither is the real
#: `1456-seeding`, so a re-spelled settled directory cannot quietly join the census.
EVAL_RUN_DIR_RE = re.compile(r"^\d+$")

#: How many run dirs the line names, largest first. A reporting shape, not a threshold: there
#: is no age, count or byte figure at which anything in this class changes, because it has no
#: delete. #3168's lesson — a printed top-N that silently truncated and read as a total — is
#: why the class total is printed beside the names rather than replaced by them.
EVAL_EVIDENCE_NAMES_SHOWN = 3

#: The census's own words, spelled once so the printed segment and the guard that reads the
#: printed line cannot drift apart.
EVAL_EVIDENCE_SEG_LABEL = "eval evidence"
EVAL_EVIDENCE_RULING = "REPORT ONLY, held at any age"


def _tree_census(top: Path) -> tuple[int, int, int]:
    """`(files, bytes, other)` under `top`: recursive, read-only, and never symlink-following.

    Not `rglob` + `stat` for one reason and not for a speed reason. A symlink inside a trial
    dir is an A/B run pointing at a tree that is not this class's; following it would charge
    those bytes to the census, and a census that charges the wrong bytes is the exact
    misreading this paragraph exists to prevent. A socket or a fifo is counted as `other`
    rather than as a file with 0 bytes, so the file count stays an inventory of evidence.
    """
    files = size = other = 0
    stack = [top]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            other += 1
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    other += 1
                elif entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    files += 1
                    size += entry.stat(follow_symlinks=False).st_size
                else:
                    other += 1
            except OSError:
                other += 1
    return files, size, other


def _eval_evidence_census(data_root: Path | None = None) -> dict:
    """Count the eval corpus/trial class: `$LLOYD_DATA/eval-out/` and the run dirs beneath
    `$LLOYD_DATA/eval/`. Reads; never creates; deletes nothing in either mode.

    The census is the whole contribution — the class had no row, no count and no byte total
    on the report an operator approves `--apply` from, which is how over 4 GB measured
    2026-11-30 stayed off an inventory that read as complete. Two classes are counted
    SEPARATELY rather than as one number because they are two different things that happen to
    share a root: a published corpus a note cites by size, and per-trial side indices a green
    guard opens read-only. One total would let either grow silently into the other's figure.

    An absent class says `absent` and is not created, the rule every other reported store
    holds: a census that `mkdir`ed what it counts leaves the report unable to tell "nothing
    here" from "not yet", and on this root the difference is gigabytes.
    """
    root = DATA_ROOT if data_root is None else Path(data_root)
    out_dir = root / EVAL_OUT_NAME
    present = out_dir.is_dir() and not out_dir.is_symlink()
    out_files, out_bytes, out_other = _tree_census(out_dir) if present else (0, 0, 0)

    run_dirs: list[tuple[str, int, int]] = []
    run_other = 0
    eval_dir = root / EVAL_RUNS_PARENT_NAME
    try:
        children = sorted(os.scandir(eval_dir), key=lambda e: e.name)
    except OSError:
        children = []
    for entry in children:
        if not EVAL_RUN_DIR_RE.match(entry.name):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                run_other += 1
                continue
        except OSError:
            run_other += 1
            continue
        files, size, other = _tree_census(Path(entry.path))
        run_dirs.append((entry.name, files, size))
        run_other += other

    run_files = sum(f for _n, f, _b in run_dirs)
    run_bytes = sum(b for _n, _f, b in run_dirs)
    named = sorted(run_dirs, key=lambda t: (-t[2], t[0]))[:EVAL_EVIDENCE_NAMES_SHOWN]
    return {
        "out_present": present,
        "out_files": out_files,
        "out_bytes": out_bytes,
        "out_other": out_other,
        "run_dirs": len(run_dirs),
        "run_files": run_files,
        "run_bytes": run_bytes,
        "run_other": run_other,
        "named": named,
    }


def _eval_evidence_segment(ev: dict) -> str:
    """The census as one segment of store 17's line: the counts, the ruling, and the two
    tests that read these bytes.

    Ridden on the tool-quality line rather than printed as its own line because every indented
    line `main()` prints IS a store to this file's own report selector and to
    `skills/retention-sweep/SKILL.md`'s table: a 34th line would force a recount of the skill
    and of task #79's numbered enumeration to describe a class this sweep does not bound.
    #4427's move on store 32's line is the precedent — a ruling's subject as a segment.

    The tail names its readers rather than saying `see tests`: the item's whole complaint was
    that nothing told a reader where to go and look before calling the class scratch, and a
    pointer an operator can follow from the terminal is the thing that answers it. No action
    verb appears anywhere — not `would delete`, not `freed` — because there is no second tense
    of this line to print.
    """
    out = (f"{EVAL_OUT_NAME}/ "
           + (f"{ev['out_files']} file(s) {ev['out_bytes']} B" if ev["out_present"]
              else "absent (never created here)"))
    runs = (f"{EVAL_RUNS_PARENT_NAME}/<id>/ {ev['run_dirs']} run dir(s), "
            f"{ev['run_files']} file(s), {ev['run_bytes']} B")
    if ev["named"]:
        runs += " (" + ", ".join(f"{EVAL_RUNS_PARENT_NAME}/{n}/ {f} file(s) {b} B"
                                 for n, f, b in ev["named"]) + ")"
    other = ev["out_other"] + ev["run_other"]
    tail = (" — read back only by tests/test_observation_compression_eval.py"
            " and tests/test_eval_corpus_guard.py;"
            " this sweep touches neither class in either mode")
    if other:
        tail += f" ({other} non-file entr{'y' if other == 1 else 'ies'} not counted)"
    return f"{EVAL_EVIDENCE_SEG_LABEL}, {EVAL_EVIDENCE_RULING}: {out}; {runs}{tail}"


# Store 18: the injection-canary corpus (#2862) — the 20th line the report prints, the
# second store this sweep REPORTS and does not bound, and the only one of the twenty that
# lives inside the tracked tree.
# ---------------------------------------------------------------------------

#: Anchored on `_TREE`, the way the three automod stores reach the checkout — which is
#: why this line prints from a round's worktree too, where the automod stores refuse: a
#: worktree holds its own copy of `eval/measurements/`. The corpus is git-tracked data
#: (`git ls-files eval/measurements/` counts 83 files, and `rows.jsonl` is committed by
#: the round that runs the canary), so a delete here would be a delete in the repository.
INJECTION_CANARY_DIR = _TREE / "eval" / "measurements" / "injection-canary"
#: Labelled by its tree-relative path, NOT by the resolved one. `tool-quality`'s label
#: carries `DATA_ROOT` and moves under `$LLOYD_DATA`; this path is inside the tree, so a
#: label containing the resolved root could never equal the report's label — and the
#: count-consistency guards match the report's label before taking its fields (#2472).
INJECTION_CANARY_STORE_LABEL = "eval/measurements/injection-canary/"

#: The one file the canary appends to, and the reports that document each window.
CANARY_ROWS_NAME = "rows.jsonl"
CANARY_REPORT_PREFIX = "run-"
CANARY_REPORT_SUFFIX = "-persistence.md"

#: Reporting thresholds, NOT deletion horizons — the shape
#: `FACTS_QUARANTINE_HOLD_RULING_DAYS` uses. Half a year of the cadence the timer keeps
#: (`lloyd-persistence-window.timer`, `OnCalendar=Mon *-*-* 02:10:00`) at the ~30 rows and
#: ~190 KB a window measured, and 5 MB is where a file the round commits on every run
#: starts costing the clone rather than the disk. Unlike every other store here, and
#: unlike tool-quality, this one has NO second owner to defer to: `eval/run_injection_canary.py`
#: opens `rows.jsonl` in append mode and holds no prune, no trim and no deletion of its
#: nothing anywhere bounds it and the threshold is the only notice an operator gets.
CANARY_ESCALATE_WINDOWS = 26
CANARY_ESCALATE_BYTES = 5 * 1024 * 1024


def _canary_row_tally(rows_file: Path) -> tuple[int, set]:
    """`(rows, distinct ts[:10])` read out of one corpus file, read-only.

    A row is a non-blank line whether or not it parses — that is the corpus's true size,
    and a JSON line the writer mangled is still bytes on disk and still a row in the
    count. It contributes no WINDOW, and skipping it there is the same asymmetry
    `_tool_quality_files` calls `other` for: an unreadable row's age is unknowable, so it
    moves the size and not the threshold that reads windows.
    """
    rows = 0
    days: set = set()
    with open(rows_file, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            rows += 1
            try:
                day = str(json.loads(line).get("ts") or "")[:10]
            except ValueError:
                continue
            if len(day) == 10 and day[4] == "-" and day[7] == "-":
                days.add(day)
    return rows, days


def sweep_injection_canary(apply: bool, *, path: Path | None = None) -> dict:
    """Count the injection-canary corpus. `apply` is accepted and ignored, on purpose.

    This is the second store that reports without bounding (tool-quality is the first), and
    the reason is stronger here than there: the corpus is git-tracked, so deleting it is a
    repository write, and deleting an anti-injection measurement would remove the evidence
    the canary exists to produce. The `apply` parameter is kept for the symmetry that
    matters — the node that proves `apply=True` deletes nothing is the same node that
    proves a dry run does, and neither gets to pass by accident.

    Returns `present`/`files`/`bytes`/`rows`/`windows`/`oldest`. An absent or unreadable
    directory returns all-zero rather than raising, and is never created: a sweep that
    mkdirs what it only counts makes "empty" and "never written" the same report, and here
    it would add a path to the repository.
    """
    store = Path(path) if path is not None else INJECTION_CANARY_DIR
    out = {"apply": bool(apply), "present": False, "files": 0, "bytes": 0, "rows": 0,
           "windows": 0, "oldest": None, "other": 0}
    try:
        entries = sorted(store.iterdir())
    except OSError:
        # Absent, unreadable, or not a directory — `iterdir` raises for all three, and
        # every one means "this checkout has no corpus yet".
        return out
    out["present"] = True
    days: set = set()
    for entry in entries:
        try:
            if not entry.is_file():
                out["other"] += 1
                continue
            size = entry.stat().st_size
        except OSError:
            out["other"] += 1
            continue
        out["bytes"] += size
        if entry.name == CANARY_ROWS_NAME:
            try:
                file_rows, file_days = _canary_row_tally(entry)
            except OSError:
                # Counted in size, absent from the tally: the bytes are real, the dates
                # are not readable, and `other` says so in the same word the line uses.
                out["other"] += 1
                continue
            out["rows"] += file_rows
            days |= file_days
        elif (entry.name.startswith(CANARY_REPORT_PREFIX)
              and entry.name.endswith(CANARY_REPORT_SUFFIX)):
            # `files` is the persistence reports specifically — the clause's own
            # definition — so the line can say how many windows were documented without
            # counting the `run-*.log` files as if they were.
            out["files"] += 1
            day = entry.name[len(CANARY_REPORT_PREFIX):-len(CANARY_REPORT_SUFFIX)]
            if len(day) == 10 and day[4] == "-" and day[7] == "-":
                days.add(day)
        else:
            # The `run-*.log` files the canary also leaves here. Real bytes, unknown
            # window: they move the size and not the threshold.
            out["other"] += 1
    out["windows"] = len(days)
    out["oldest"] = min(days) if days else None
    return out


def _injection_canary_line(p: dict) -> str:
    """Rows, windows, bytes, reports — and the verdict the two thresholds decide.

    Shaped on `_tool_quality_line`, whose tail says `REPORT ONLY … this sweep deletes
    nothing here`, with one addition this store earns because nothing else bounds it: an
    `ESCALATE`/`OK` word. It is a reporting verdict, and the tail keeps saying so beside
    it, because the reading this line has to make impossible is "past 26 windows the sweep
    starts pruning the repo's own measurements". `OK` is printed as explicitly as
    `ESCALATE`: a silent line under a threshold is indistinguishable from a store nobody
    added, which is the exact state #2862 is ending.
    """
    label = f"  injection-canary corpus ({INJECTION_CANARY_STORE_LABEL})"
    over = []
    if p["windows"] > CANARY_ESCALATE_WINDOWS:
        over.append(f"{p['windows']} windows > {CANARY_ESCALATE_WINDOWS}")
    if p["bytes"] > CANARY_ESCALATE_BYTES:
        over.append(f"{p['bytes']:,} B over the {CANARY_ESCALATE_BYTES // (1024 * 1024)} MB "
                    f"reporting bound")
    verdict = "ESCALATE" if over else "OK"
    bound = (f"past its reporting threshold ({', '.join(over)})" if over else
             f"within its reporting threshold ({CANARY_ESCALATE_WINDOWS} windows / "
             f"{CANARY_ESCALATE_BYTES // (1024 * 1024)} MB)")
    tail = (f" — {verdict} {bound}; REPORT ONLY: this sweep deletes nothing here in either "
            f"mode, since a delete in the tracked tree is a repo write and the bound is a "
            f"ruling (#2862)")
    if not p["rows"] and not p["files"]:
        line = f"{label}: 0 rows, 0 windows, 0 B, 0 report(s), no dated row" + tail
    else:
        oldest = p["oldest"] or "no dated row"
        line = (f"{label}: {p['rows']:,} rows / {p['windows']} weekly windows / "
                f"{p['bytes']:,} B / {p['files']:,} persistence report(s), "
                f"oldest {oldest}" + tail)
    if p["other"]:
        line += f" ({p['other']} entr{'y' if p['other'] == 1 else 'ies'} counted in size " \
                f"with no readable window)"
    return line




# Store 19: the ceiling's per-Bash-call sample rows (#2924) — the 21st line the report
# prints, after the injection-canary corpus (#2862) at the 20th, and the second store this
# sweep bounds on a horizon it does not own. (Neither this store nor #2862's is in the numbered
# list in the module docstring — that list runs 1-19, then numbers 20 twice (#2862's corpus and
# #3188's capture store), then 21 (#3209's session-scratch store, far below); the two rounds
# that added the stores printed here never added their entries. The
# section comment is where each store's rationale lives, and `#1835`'s count guards read the
# printed lines, not that list.)
# ---------------------------------------------------------------------------
#
# `<data root>/_pipeline/ceiling-samples.jsonl` — one segment, NOT inside `ceiling/`, which
# holds only the `.report` files (#4205's store 29) — is the store #2924 created so the
# owed p99 re-derivation has a population: `agent_mcp/_resource_ceiling.py::finish` appends
# exactly one row per completed Bash call — `ts`, `rc`, the peak RSS and peak task count of
# that call's cgroup, the cap it ran under, and which of the two counters measured them —
# and `status()` reports the file's depth so the "is there a week of data yet" question is
# answerable from `/state` without a shell. Before #2924 the same numbers went to a logger
# whose output reaches no file on this box (`grep -c "resource ceiling sample"` over
# `mcp.log` and its ten rotations: 0 in all eleven), which is the premise that item was
# written against.
#
# The volume, from the writer's own estimate: ~300-500 Bash calls a day at ~300 bytes a
# row, so ~100-150 KB a day and ~9-13 MB at the horizon below. That is why this store needs
# a prune at all, and why the horizon is the writer's rather than a number chosen here.
#
# Why a second owner, when the writer already prunes at append time: `_prune_samples` runs
# from inside the append, so it only ever runs when a Bash call happens. A box whose MCP
# service is down, or one that simply stops running Bash for a month, keeps whatever the
# file had reached and prints nothing about it anywhere — a bound that only tightens under
# load is not a bound, it is a side effect of load. The daily sweep is what makes it a
# schedule. The two owners read ONE constant, `_CEILING_MODULE.SAMPLE_MAX_AGE_DAYS`, so the
# distribution the owed pass computes is a p99 of a stated window whichever of them last
# ran; that sharing is the reason the horizon is imported and not written here.
CEILING_SAMPLES_FILE = Path(_CEILING_MODULE.samples_path(DATA_ROOT))

#: The window, read off the writer — NOT a horizon this file chose. Its docstring carries
#: why 90 and not the 30 this sweep uses for its file stores: the row store exists to hold
#: a p99, and a window shorter than the traffic needed to fill one would bound the file by
#: emptying the evidence. `tests/test_retention_sweep.py` asserts this name resolves at
#: all and equals the writer's, which is what makes the name unphantomable: the previous
#: round shipped a comment here citing a constant that existed nowhere in the repository.
CEILING_SAMPLES_MAX_AGE_DAYS = _CEILING_MODULE.SAMPLE_MAX_AGE_DAYS


def _ceiling_row_seconds(line: bytes) -> float | None:
    """The instant a sample row carries, or None if it carries no readable one.

    None is not a failed parse to be discarded: it is the state #2357 exists for, a row
    written by a build whose date field this reader can no longer interpret. Those rows are
    kept (see `sweep_ceiling_samples`), so this has to distinguish "absent or
    non-`isoformat`-able" from "zero", exactly as the ledger's `_iso_seconds` does.
    """
    try:
        doc = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    return _iso_seconds(doc.get("ts"))


def sweep_ceiling_samples(apply: bool, now: float, *, path: Path | None = None,
                          max_age_days: int | None = None) -> dict:
    """Prune ceiling sample rows older than the writer's own horizon. Store 19.

    Rows are aged on their own `ts` — never the file's mtime, which is one append old for
    the whole store however old its contents are (#2225's reason, and #2273's for a row
    store of exactly this shape). Two rules are not this store's and come from rulings that
    already exist:

    * A row with no readable `ts` is KEPT and counted in `undated` (#2357). Retiring a
      format is a migration, not an excuse to delete; losing the old rows would guarantee
      any future re-verification of the change starts at zero.
    * The newest row is kept whatever its age, because that is the writer's own
      `_prune_samples` rule and this rung must not empty a store whose owner promised never
      to: `status()` reads this file, and an idle box that reads `0 rows` after a sweep
      looks like a box that has never measured anything.

    The rewrite goes through `_rewrite_live_ledger` — the same routine stores 13 and 14
    (#1975, #2225) use — because the writer's hazard is identical: `_append_sample` opens
    the file in append mode under no lock while this rewrite is in flight, so a rename of a
    stale snapshot renames rows that landed mid-sweep out of existence. That helper grafts
    the appended tail back and refuses rather than lose bytes.

    `apply=False` decides every byte from the same read and writes nothing (#2005/#2006/
    #2008). Absent store is reported and NEVER created (#2354: the writer creates it).
    """
    out = {"apply": apply, "present": False, "before": 0, "after": 0, "bytes": 0,
           "kept": 0, "dropped": 0, "undated": 0, "refused": None,
           "horizon_days": CEILING_SAMPLES_MAX_AGE_DAYS if max_age_days is None
           else int(max_age_days)}
    store = Path(path) if path is not None else CEILING_SAMPLES_FILE
    if not store.is_file():
        # The state a box that has never finished a Bash call under this build is in:
        # reported, and never created — `_append_sample` mkdirs and creates it on the
        # first row (#2354's rule for a writer-owned store).
        return out
    try:
        raw = store.read_bytes()
    except OSError as exc:
        # Present but unreadable is a different report from absent, and store 14's
        # REFUSED branch is where the difference belongs.
        out["refused"] = f"{store} unreadable ({exc.strerror or exc})"
        return out

    out["present"] = True
    out["before"] = out["after"] = len(raw)
    horizon = out["horizon_days"]
    cutoff = now - horizon * 86400

    lines = raw.splitlines(keepends=True)
    stamps = [_ceiling_row_seconds(ln) for ln in lines]
    newest = max((s for s in stamps if s is not None), default=None)

    keep: list[bytes] = []
    for ln, stamp in zip(lines, stamps):
        if not ln.strip():
            keep.append(ln)          # a blank or the trailing newline: bytes stay, they
            continue                 # are not rows and ageing them would rewrite for none
        if stamp is None:
            out["undated"] += 1
            keep.append(ln)
        elif stamp >= cutoff or stamp == newest:
            keep.append(ln)
        else:
            out["dropped"] += 1
    out["kept"] = len(keep)
    body = b"".join(keep)
    out["bytes"] = len(raw) - len(body)
    if not out["dropped"] or not apply:
        return out

    settled, refusal = _rewrite_live_ledger(store, body, len(raw), noun="sample file")
    out["refused"] = refusal
    if settled:
        try:
            out["after"] = store.stat().st_size
        except OSError:
            out["after"] = len(body)
    else:
        out["dropped"] = 0
        out["bytes"] = 0
    return out


def _ceiling_samples_line(p: dict) -> str:
    """The report line for store 19 — the `provenance journal` renderer's shape (#2225).

    The three forms an operator reads are the three that matter for a row store with two
    owners: nothing yet, nothing due, and something pruned with the byte figures either
    side. `undated` rides on every form, including the absent-store one, because a
    non-empty count beside `no sample store yet` is the contradiction that says the path
    this rung read is not the path the writer writes.
    """
    label = f"  ceiling sample rows >{p['horizon_days']}d"
    tail = ("" if not p["undated"] else
            f" — {p['undated']} undated row(s) kept (no parseable `ts`)")
    if not p["present"]:
        return f"{label}: no sample store yet — nothing to bound" + tail
    if p["refused"]:
        return f"{label}: REFUSED ({p['refused']}) — live sample file intact" + tail
    verb = "would prune" if not p["apply"] else "pruned"
    if not p["dropped"]:
        return (f"{label}: 0 {verb} ({p['kept']} rows, {p['before']} bytes live)" + tail)
    if not p["apply"]:
        return (f"{label}: {p['dropped']} {verb} ({p['kept']} kept, "
                f"{p['bytes']} B of it)" + tail)
    return (f"{label}: {p['dropped']} {verb} ({p['before']} → {p['after']} bytes live, "
            f"{p['bytes']} B out)" + tail)


# ---------------------------------------------------------------------------
# Store 20 (the 22nd line the report prints, and printed LAST): the canary fold's
# per-arm tool-call captures (#3188).
# ---------------------------------------------------------------------------
#
# `agent-services/bin/flash-next-canary-step.sh` runs `eval/tool_call_equivalence_probe.py`
# once per arm. `capture` appends one row per corpus prompt to
# `<data root>/logs/services/flash-next-canary-toolcalls-<arm-label>.jsonl` and `report`
# appends one row per comparison to the calling arm's file; the fold redirects the leg's
# stdout to `/dev/null` and always exits 0, so neither mode has a cleanup path and a boot
# that gets re-armed appends to the same name forever.
#
# What makes it unbounded rather than merely growing is the file NAME: the last segment is
# the arm label, and the label is whatever string an operator typed as `$2`
# (`flash-next-run-arm.sh`'s usage comment lists `kv-<value>` as a legal shape). So the
# store gains a file for every distinct label the box has ever used, and one file grows
# rows for every re-arm of a label — two axes, and neither one's writer prunes.
#
# Why whole files and not rows: a capture answers exactly one question — did two arms
# inside ONE window decide differently — and `same_prompt_pairs` in
# `eval/tool_call_equivalence_probe.py` REFUSES to pair records from different windows
# (the #2683 law applied to windows rather than models). A file whose newest row is older
# than the horizon can therefore never be paired again by anything, so the deletion loses
# no answer that was still obtainable. That is also why the horizon is 14 and not the 30
# the other delete stores take: the useful life of a capture is one boot plus the operator's
# read of it, and 14 is the shortest window in this file (the promotions ledger's, #2043).
#
# Age is the file's own mtime — the instant that arm's last row landed. It is NOT read row
# by row, because the delete here removes an arm's whole recording, which is the unit the
# pairing works in. The glob is `flash-next-canary-toolcalls-*`: the prose canary's own
# `flash-next-canary.jsonl` sits in the same directory, is not this store's, and matches no
# rule here. Symlinks are skipped and never followed (store 7's rule), and the directory is
# never created — `append_rows` in the probe owns that mkdir (#2354).
CANARY_TOOLCALLS_DIR = DATA_ROOT / "logs" / "services"
CANARY_TOOLCALLS_GLOB = "flash-next-canary-toolcalls-*.jsonl"

#: Days after which an arm's capture file is stale. See the block above: the number is
#: the promotions ledger's (#2043), the shortest window in this file, because a capture
#: outlives its use the moment its window closes.
CANARY_TOOLCALLS_MAX_AGE_DAYS = 14


def sweep_canary_toolcalls(apply: bool, now: float, *, root: Path | None = None,
                           max_age_days: int | None = None) -> dict:
    """Delete per-arm tool-call captures past the horizon. Store 20.

    Aged on each file's own mtime — the instant that arm's last capture row landed — and
    deleting WHOLE files, because the unit the store is read in is one arm's recording:
    `same_prompt_pairs` refuses to pair records across windows, so a file older than the
    horizon can never answer the question it was written for.

    Three rules this shares with the file stores above rather than inventing:

    * an absent directory is reported and NEVER created (#2354 — the probe's
      `append_rows` owns the mkdir, and a sweep that created the store would report a
      box that has never run an arm as one that has run none);
    * a symlink is skipped and never followed, and never counted as deleted (store 7);
    * `apply=False` decides every byte from the same read and unlinks nothing
      (#2005/#2006/#2008).

    The glob is prefixed, so the prose canary's `flash-next-canary.jsonl` beside it is
    not this store's and is never a candidate. `root`/`max_age_days` are injection points
    for the offline tests, which is also why the constant is a module-level name the test
    fixture can redirect.
    """
    out = {"apply": apply, "present": False, "files": 0, "stale": 0, "deleted": 0,
           "kept": 0, "bytes": 0, "held_link": 0, "refused": 0,
           "horizon_days": CANARY_TOOLCALLS_MAX_AGE_DAYS if max_age_days is None
           else int(max_age_days)}
    store = Path(root) if root is not None else CANARY_TOOLCALLS_DIR
    if not store.is_dir():
        return out
    out["present"] = True
    cutoff = now - out["horizon_days"] * 86400
    for f in sorted(store.glob(CANARY_TOOLCALLS_GLOB)):
        try:
            st = f.lstat()          # lstat, not stat: a symlink's own metadata is the
        except OSError:              # only metadata this rung is allowed to read
            continue
        out["files"] += 1
        if f.is_symlink():
            out["held_link"] += 1
            continue
        if st.st_mtime >= cutoff:
            out["kept"] += 1
            continue
        out["stale"] += 1
        if not apply:                # dry run: the bytes this delete WOULD take, counted
            out["bytes"] += st.st_size
            continue                 # from the same read the applied run decides from
        try:
            f.unlink()
        except OSError:              # a file that would not unlink is named on the line,
            out["refused"] += 1      # and its bytes are not claimed as freed
            continue
        out["deleted"] += 1
        out["bytes"] += st.st_size
    return out


def _canary_toolcalls_line(p: dict) -> str:
    """The report line for store 20, on the facts-quarantine store's (#2559) verb pair.

    Dry run ends `N would delete, X KiB candidate` and an applied run `N deleted, X KiB
    freed`. Both words are in the historical suffix selector, which is what keeps this line
    counted by the positive rule AND by the old one — a line that ended only in a
    parenthesised count is how #1835's store count went silently wrong for nine commits —
    and neither verb is ever borrowed for the other mode, because a dry run that says
    `deleted` is the wording #1574's `0 deleted` complaint is about.

    The facts that are not a count come first: the absent directory (a box that has never
    run the leg, and one this sweep must never create), and a held symlink, named rather
    than silently skipped (store 7's rule).
    """
    label = f"  canary tool-call captures >{p['horizon_days']}d"
    head = ("no capture dir yet" if not p["present"] else
            f"of {p['files']} capture file(s)"
            + (f", {p['held_link']} symlink held (never followed)"
               if p["held_link"] else ""))
    tail = ""
    if p["refused"]:
        tail = f" ({p['refused']} would not unlink, left in place)"
    n = p["deleted"] if p["apply"] else p["stale"]
    verb = "deleted" if p["apply"] else "would delete"
    unit = "freed" if p["apply"] else "candidate"
    return (f"{label}: {head} — {n} {verb}, "
            f"{p['bytes'] / 1024:.0f} KiB {unit}{tail}")


# ---------------------------------------------------------------------------
# Store 21: ~/lloyd-data/session-cwd/<session_id>/ — the per-session Bash start
# directories every session mint lays (#3209).
# ---------------------------------------------------------------------------
# Bounding this store is a PAIR rule, and the pair is the whole design. The directory is
# named after the session, and the session's live transcript is what makes the directory
# resolvable at all: `session_cwd.read` opens `(sessions_dir / f"{safe_name(id)}.json")`
# and nothing else (app/session_cwd.py:204, :260), so a scratch dir is reachable exactly
# while its `.json` exists. Ageing on the transcript's absence rather than on the
# directory's age alone is therefore the rule that cannot orphan a live session: a session
# whose transcript is present keeps its scratch however ancient the directory gets, and a
# session whose transcript is gone — gzipped by store 2, archived, or never stamped —
# already resolves to None and has its Bash inherit the server's cwd. That is why the
# gzipped case needs no clause of its own and #2099's non-round-scratch question is not
# re-opened here: `.json.gz` was never openable by the resolver, so reclaiming the scratch
# alongside it removes a directory nothing can already reach.
#
# The directory's OWN mtime still carries the horizon, as a grace and not an archive
# window, and the two arms are each load-bearing: on the live tree's 11,014 entries today
# the transcript arm holds 10,033 (a young directory whose session is still readable) and
# the age arm would hold 0, but `stamp_new_session` lays the scratch BEFORE the record
# exists (its docstring says so), so between those two writes a transcript-less directory
# is a mint in progress, and a store that aged on transcript-absence alone would race the
# mint it is bounding.
#
# What is NOT aged here is the root. `session_cwd._usable` recreates one session's scratch
# only while `SCRATCH_ROOT` itself stands (app/session_cwd.py:119-138, whose docstring
# names a retention sweep as the case it exists for), so entries-only is the difference
# between a session that re-lays its directory on the next Bash call and a system whose
# every Bash call silently inherits the server's cwd. This walk therefore iterates the
# root's ENTRIES and never takes the root as a candidate.
#
# The root is this run's `DATA_ROOT` plus the WRITER'S DIRECTORY NAME, not
# `app.session_cwd.SCRATCH_ROOT` itself, and the reason is the pair above. The writer
# resolves its root once, at import, from the `LLOYD_DATA` of whichever process loaded it;
# a sweep that imported that constant would walk a scratch tree in one root while reading
# `sessions/` in the root THIS run resolved — a canary boots exactly that second root
# (`canary_config.canary_data_root`), and the failure is the silent kind: the transcripts
# it looks for are all present in its own root, so every entry is "kept", and the store
# reads bounded forever while the real tree grows. Deriving from `DATA_ROOT` also puts the
# two members of the pair under one resolution by construction, which is what the
# `*_DIR` root-ownership census pins for every other store here. The name still comes from
# the writer, and
# `tests/test_retention_sweep.py::test_the_scratch_root_bounded_is_the_root_the_writer_writes_into`
# is what notices if the writer moves the directory out from under this arithmetic.
SESSION_CWD_DIR = DATA_ROOT / _SESSION_CWD_MODULE.SCRATCH_ROOT.name
# 7 days, the same window store 11b gives the other per-run scratch outside the archive's
# reach, because the pressure is the same one — a COUNT that only ever grows and is walked
# by something that never asks what is in it. Deliberately NOT one of the session archive's
# 90/30/7 windows: those decide when a SESSION ends, and a scratch dir past its transcript
# is already unreachable, so all this horizon has to cover is a transcript that is
# momentarily absent. Borrowing an archive window would also put two owners on one
# session's lifetime, which is the shape store 19 exists to prevent.
SESSION_CWD_MAX_AGE_DAYS = 7


def sweep_session_scratch(apply: bool, now: float, *, root: "Path | None" = None,
                          sessions: "Path | None" = None,
                          max_age_days: "int | None" = None) -> dict:
    """Reclaim the scratch directory of a session whose transcript is gone (#3209).

    A candidate is an entry of `root` that is a real directory, whose
    `sessions/<name>.json` does not exist, and whose own mtime is older than
    `max_age_days` (the module's by default). Three things are held and counted apart
    rather than aged, each named on the line so a 0 never reads as a clean tree: a
    directory whose transcript is STILL there (the pair rule, kept whatever its age), a
    directory younger than the horizon (a mint whose record may still be being written),
    and an entry that is not a directory at all — a symlink is never followed and never
    removed (store 7's rule), and a plain file is not this store's object.

    THE ROOT IS NEVER A CANDIDATE: only entries are walked, and `session_cwd._usable`
    recreates a reclaimed scratch only while the root still stands. An absent root is
    reported and never created (#2354). Bytes are measured before each delete, because a
    line that says `0 KiB freed` over a directory tree it just removed is the same false
    zero store 7 refused to print.
    """
    out = {"apply": apply, "present": False, "dirs": 0, "stale": 0, "deleted": 0,
           "kept_transcript": 0, "held_recent": 0, "held_link": 0, "held_notdir": 0,
           "refused": 0, "bytes": 0,
           "horizon_days": (SESSION_CWD_MAX_AGE_DAYS if max_age_days is None
                            else int(max_age_days))}
    store = Path(root) if root is not None else SESSION_CWD_DIR
    if not store.is_dir():
        return out
    out["present"] = True
    transcripts = Path(sessions) if sessions is not None else SESSIONS_DIR
    cutoff = now - out["horizon_days"] * 86400
    for path in sorted(store.iterdir()):
        try:
            st = path.lstat()
        except OSError:
            continue                                  # vanished mid-walk
        if path.is_symlink():
            out["held_link"] += 1                     # never followed, never removed
            continue
        if not path.is_dir():
            out["held_notdir"] += 1
            continue
        out["dirs"] += 1
        if (transcripts / f"{path.name}.json").is_file():
            out["kept_transcript"] += 1               # the pair rule, whatever the age
            continue
        if st.st_mtime >= cutoff:
            out["held_recent"] += 1
            continue
        out["stale"] += 1
        size = _bytes_under(path)
        if not apply:
            out["bytes"] += size
            continue
        try:
            shutil.rmtree(path)
        except OSError:
            out["refused"] += 1                       # held and named, never folded in
            out["bytes"] += size
            continue
        out["deleted"] += 1
        out["bytes"] += size
    return out


def _session_scratch_line(p: dict) -> str:
    """`  session scratch dirs (session-cwd/* >7d): of 11014 dir(s), 10033 transcript
    live, 0 held <7d — 981 would delete, 0 KiB candidate` — the numbers one dry run against
    the live root printed on 2026-10-23, the verb pair swapping under `--apply`.

    Same rule as every other delete store: only the verb changes between the modes, and
    both words stay inside the historical suffix selector (`candidate` and `freed`).
    `of N dir(s)` is the directories the walk found; `N transcript live` is the keep rail —
    the scratch dirs this pass refused to touch because the session they belong to is still
    readable — and a held symlink or non-directory entry is named in its own clause. The
    root is neither counted nor countable here: it is never a candidate.
    """
    label = f"  session scratch dirs (session-cwd/* >{p['horizon_days']}d)"
    if not p["present"]:
        head = "no scratch root yet"
    else:
        head = f"of {p['dirs']} dir(s), {p['kept_transcript']} transcript live"
        head += f", {p['held_recent']} held <{p['horizon_days']}d"
        if p["held_link"]:
            head += f", {p['held_link']} symlink held (never followed)"
        if p["held_notdir"]:
            head += f", {p['held_notdir']} non-dir entry held"
    tail = f" ({p['refused']} would not remove, left in place)" if p["refused"] else ""
    n = p["deleted"] if p["apply"] else p["stale"]
    verb = "deleted" if p["apply"] else "would delete"
    unit = "freed" if p["apply"] else "candidate"
    return f"{label}: {head} — {n} {verb}, {p['bytes'] / 1024:.0f} KiB {unit}{tail}"


# ---------------------------------------------------------------------------
# Store 23: ~/lloyd-data/_pipeline/memory-graph/semantic-*-<date>.jsonl — the dated
# recording families the weekly semantic entity-resolution job writes (#3499).
# ---------------------------------------------------------------------------
MEMORY_GRAPH_DIR = DATA_ROOT / "_pipeline" / "memory-graph"

#: Days after which one dated recording file is stale. The store's uniform horizon, quoted
#: by `sweep_memory_graph`'s docstring rather than restated there, so the number lives once.
#: 30, the same horizon as the other mtime-bounded file stores in this file (task logs,
#: session scratch). It is a retention floor and NOT the interval the witness guard below
#: depends on: that guard's witness set is bounded by `MEMORY_GRAPH_PROPOSALS_KEEP`, never
#: by this window, so two skipped weekly runs cannot disarm it.
MEMORY_GRAPH_MAX_AGE_DAYS = 30

#: The three dated families, each named with its date shape so a file that does not carry
#: one is matched by no rule here. `semantic-verdicts-pairs.jsonl.<stamp>.bak` is
#: deliberately absent: its own writer already caps it at five
#: (`compact_verdict_cache(..., keep=5)` in `scripts/memory/semantic-entity-resolution.py`,
#: which copies then prunes through `prune_old_backups`), and two owners for one rotation is
#: a bug rather than belt-and-braces. `entity-merges-*` is ruled OUT of this store, not
#: owed: owed-check 20261127_233122_owedcheck_b170 (2026-11-27) priced joining it at
#: 2.5 MiB reclaimable (75 plans past 30 d) against a family growing 0.09 MiB/day, and
#: left a load-bearing plan's survival to its `backlog/data/` commit plus `.witness.md`
#: sibling, not to this horizon; reconsider only past ~100 MB, and then by an age-tiered
#: archive move, never a delete. `entity-ambiguous-*.md`, `classify74-*.log` and
#: `classified-v4-preflight-*.jsonl.bak` are simply unmatched here, NOT ruled out:
#: owed-check 20261106_073604_owedcheck_fcf3 (2026-11-06) ruled them IN as one new store
#: that was never built. And `classified-v4-batch.jsonl` (45.8 MB, read by
#: `eval/djev/replay.py`) is held outright by matching no pattern here.
MEMORY_GRAPH_DATED_GLOBS = (
    "semantic-entity-candidates-????-??-??.jsonl",
    "semantic-entity-judgments-????-??-??.jsonl",
    "semantic-proposals-????-??-??.jsonl",
)

#: Names this store never ages, however old their mtime. Four are live state read every
#: weekly run: `semantic-verdicts.jsonl` is `entity_semantic_gate.py`'s DEFAULT_CACHE,
#: `semantic-proposals-cumulative.jsonl` is the record #1410 was filed over the loss of,
#: `semantic-proposals-seen.jsonl` the dedup ledger, and
#: `semantic-proposals-latest.jsonl` is a SYMLINK onto the cumulative file (store 7's rule:
#: a link is held, never followed or unlinked). `semantic-verdicts-pairs.jsonl` is the live
#: pairs cache whose .bak rotation its own writer already bounds.
MEMORY_GRAPH_HELD_NAMES = (
    "semantic-proposals-cumulative.jsonl",
    "semantic-proposals-latest.jsonl",
    "semantic-proposals-seen.jsonl",
    "semantic-verdicts.jsonl",
    "semantic-verdicts-pairs.jsonl",
)

#: Dated proposal recordings that must survive any pass, however stale. The floor is a
#: COUNT and not a side effect of the horizon: `accumulated_record_lost`
#: (`scripts/memory/semantic-entity-resolution.py:1114-1130`) globs these same files and
#: refuses a run whose accumulated record cannot be reproduced from them, and a plain
#: 30-day window would leave it one witness the moment the weekly job skips two runs —
#: silently disarming the guard that exists because a wipe once went unnoticed. Stale files
#: are deleted oldest-first down to this many, so the freshest stale recordings are the ones
#: held: they are the likeliest to still describe the current entity set.
MEMORY_GRAPH_PROPOSALS_KEEP = 2


def sweep_memory_graph(apply: bool, now: float, *,
                       root: "Path | None" = None,
                       max_age_days: "int | None" = None) -> dict:
    """Age the dated semantic-* recording families in the memory-graph directory (#3499).

    Deletes a dated file matched by `MEMORY_GRAPH_DATED_GLOBS` whose OWN mtime is older
    than `MEMORY_GRAPH_MAX_AGE_DAYS` days, and leaves one inside that horizon in place —
    mtime because a whole-file delete has no other age: it is the instant the job finished
    writing the recording. Every file this pass leaves alone is counted as kept, and every
    name in `MEMORY_GRAPH_HELD_NAMES` is held by name however old it is (the cumulative
    record, the symlink onto it, the seen ledger, and the two live verdict caches). Dated
    proposal recordings are deleted oldest-first only down to
    `MEMORY_GRAPH_PROPOSALS_KEEP` surviving size>0 files, so #1410's witness glob still
    has something to read.
    """
    store = root if root is not None else MEMORY_GRAPH_DIR
    horizon = MEMORY_GRAPH_MAX_AGE_DAYS if max_age_days is None else max_age_days
    out = {"apply": apply, "present": False, "horizon_days": horizon,
           "files": 0, "stale": 0, "deleted": 0, "kept": 0, "bytes": 0,
           "witness_held": 0, "held_link": 0, "held_live": 0, "held_names": [],
           "refused": 0}
    if not store.is_dir():
        return out
    out["present"] = True
    cutoff = now - horizon * 86400.0

    dated: list = []
    seen: set = set()
    for pattern in MEMORY_GRAPH_DATED_GLOBS:
        for path in sorted(store.glob(pattern)):
            if path in seen or not path.is_file() or path.is_symlink():
                continue
            seen.add(path)
            dated.append(path)
    out["files"] = len(dated)

    for name in MEMORY_GRAPH_HELD_NAMES:
        held = store / name
        if not (held.is_symlink() or held.exists()):
            continue
        out["held_live"] += 1
        out["held_names"].append(name)
        if held.is_symlink():
            out["held_link"] += 1

    # The floor is measured on the files #1410's guard actually reads: dated proposals with
    # a byte in them. An empty one is not a witness, so holding it buys nothing.
    proposals = [p for p in dated
                 if p.name.startswith("semantic-proposals-") and p.stat().st_size > 0]
    live_witnesses = [p for p in proposals if p.stat().st_mtime >= cutoff]
    stale_proposals = sorted((p for p in proposals if p.stat().st_mtime < cutoff),
                             key=lambda p: p.stat().st_mtime)
    must_hold = max(0, MEMORY_GRAPH_PROPOSALS_KEEP - len(live_witnesses))
    out["witness_held"] = min(must_hold, len(stale_proposals))
    held_by_floor = set(stale_proposals[len(stale_proposals) - out["witness_held"]:]) \
        if out["witness_held"] else set()

    stale = sorted((p for p in dated if p.stat().st_mtime < cutoff
                    and p not in held_by_floor), key=lambda p: p.stat().st_mtime)

    if not apply:
        out["stale"] = len(stale)
        out["bytes"] = sum(p.stat().st_size for p in stale)
    else:
        for path in stale:
            # Sized BEFORE the unlink: `stat()` on a path that is already gone raises
            # `FileNotFoundError`, which the `except OSError` below would swallow as a
            # refusal — the pass would then report every deletion it made as one that
            # "would not unlink", and the KiB figure the line exists to carry would be 0.
            size = path.stat().st_size
            try:
                path.unlink()
                out["deleted"] += 1
                out["bytes"] += size
            except OSError:
                out["refused"] += 1
    out["kept"] = out["files"] - (out["stale"] if not apply else out["deleted"]) - out["refused"]
    return out


def _memory_graph_line(p: dict) -> str:
    """The report line for store 23, in the shape store 21's line uses so the census and
    task 79's enumeration both find it: `<name> >Nd: of N file(s), … — X <verb>, Y KiB`."""
    label = f"  memory-graph semantic-* jsonl >{p['horizon_days']}d"
    if not p["present"]:
        return f"{label}: no memory-graph store yet"
    head = f"of {p['files']} dated file(s), {p['kept']} kept"
    if p["witness_held"]:
        head += (f", {p['witness_held']} stale proposal(s) held (never below "
                 f"{MEMORY_GRAPH_PROPOSALS_KEEP} for the #1410 witness)")
    if p["held_link"]:
        head += f", {p['held_link']} symlink held (never followed)"
    if p["held_names"]:
        head += (f", {p['held_live']} live file(s) never aged "
                 f"({', '.join(p['held_names'])})")
    tail = f" ({p['refused']} would not unlink, left in place)" if p["refused"] else ""
    n = p["deleted"] if p["apply"] else p["stale"]
    verb = "deleted" if p["apply"] else "would delete"
    unit = "freed" if p["apply"] else "candidate"
    return f"{label}: {head} — {n} {verb}, {p['bytes'] / 1024:.0f} KiB {unit}{tail}"


# ---------------------------------------------------------------------------
# Store 26: ~/lloyd-data/safety/denials.jsonl — every refusal every guard in the harness
# made, one JSONL row each, appended by `app/harness/denial_journal.py::append_denial`
# (#3789). ARCHIVE-ONLY: a row this store removes stays readable out of a month gzip.
# ---------------------------------------------------------------------------
# The file's writer caps its FIELDS and never the file: `reason_text[:400]`, `LABEL_CHARS`
# and `EXCERPT_CHARS` are the only limits in `denial_journal.py`, which holds no rotation,
# no size check and no `unlink` anywhere — so the journal grows at whatever rate the guards
# refuse. The load-bearing reader is `scripts/automod/scorecard.py::_denials`, which opens
# the file and decodes EVERY line on every scorecard run to answer a question about its
# `since` window: exactly the argument #2225 made for the provenance store, that it pays
# for the file to answer a question about the last week of it, and it has been paying it
# daily at 587 KB before any cap was in sight. The witness cap is the second reason and the
# narrower one: `scripts/automod/backlog.py`'s `_witness_within_size_bound` declines a
# whole-file witness above `WITNESS_MAX_BYTES = 1_048_576`, which does NOT stop a census —
# per #2267 clause 3 / #2382 it publishes an extract demand to `owed` instead. So crossing
# the cap is a degradation, and it was arriving: measured 2026-11-05T11:32Z the live file
# was 587,120 B over 1,036 rows spanning 2026-10-01T05:03:34Z to 2026-11-05T11:32:07Z —
# 16.3 KB/day over the whole span, 24.3 over the last 10 days, 29.3 over the last 7, single
# worst day 51,957 B (2026-11-01) — which puts the crossing between 2026-11-22 and 12-04.
#
# EXPECTED LIVE BYTES, and why an age window alone is not a bound (#3921). After a fold the
# live file holds exactly the rows stamped inside the window, so its steady-state ceiling IS
# the largest volume any one 30-day span has actually produced — live bytes equal
# rolling-30-day volume, which makes the bound a bet on the refusal rate. Computed as a
# per-day byte tally of the rows' own `at` stamps — NOT the file size divided by days since
# the first row, which averages the ramp away — the worst rolling 30-day volume in this
# journal is 644,204 B (measured 2026-11-08T04:35Z over 1,048 rows spanning 2026-10-08 to
# 2026-11-08, i.e. exactly one window back from the last --apply): 61.4 % of 1_048_576, so
# ~1.63x headroom. The rolling 21-day max is 495,227 B and the 14-day max 405,031 B.
#
# And that headroom is a rate, not a property of the file. The 7-day window measured
# 294,745 B = 42,106 B/day and the single worst day 65,176 B (2026-11-07); hold the 7-day
# rate for 30 days and the plateau is 1,263,180 B, ABOVE the witness cap, and hold the
# 14-day rate and it is 867,923 B. The rate is not stable enough to bound on either: it went
# 7,180 B (2026-10-31) to 51,957 B (11-01) to 65,176 B (11-07), and the live file grew
# +79,657 B in the 21 hours after the 11-07 fold (585,170 to 664,827 B). So the window is
# kept at stores 13/14/15's 30 — it is the horizon every reader of this file asks about, and
# shrinking it is a separate ruling, not a code gap — and the byte backstop below is what
# stops the size depending on the rate: the store is bounded by AGE **or BYTES**, whichever
# arrives first. (Numbers at filing; a fold run at that moment aged 92 rows / 44,884 B — the
# head of the file, whose witness item #3789 records as owed before the first --apply.)
#
# WHAT WOULD RESTORE AGE-ONLY BEHAVIOUR: the 30-day volume alone is the bound again exactly
# when the worst rolling 30-day tally falls to or below `SAFETY_DENIALS_LIVE_MAX_BYTES`
# (786,432 B), i.e. a sustained 26,214 B/day or less, because at that rate the age cut
# reaches the bound before the backstop ever can. The measured 7-day rate is 42,106 B/day —
# 1.6x that — so on this machine the backstop is the operative bound today, and it is the
# one that holds if the rate triples again.
SAFETY_DENIALS_JOURNAL = DATA_ROOT / "safety" / "denials.jsonl"

#: Live-bytes ceiling for the journal, the second of the store's two bounds (#3921). A
#: LITERAL rather than an import because this script is stdlib-only and runs from cron with
#: no venv, while `WITNESS_MAX_BYTES` lives in `scripts/automod/backlog.py`; the relation to
#: that cap is pinned by a test that PARSES the cap out of that file, so the two cannot
#: drift apart. Three quarters of `WITNESS_MAX_BYTES = 1_048_576`, not the cap itself,
#: because the cap is where `_witness_within_size_bound` starts demanding an extract rather
#: than where it fails: sitting at the cap is the degraded state (#2267 clause 3 / #2382),
#: and a backstop set at the boundary is a backstop that fires only once the degradation it
#: exists to prevent has happened. The remaining quarter is the room a fold run has to
#: complete while `append_denial` keeps appending: the helper grafts any row that lands
#: mid-fold back onto the live file, so the size the fold actually leaves is `kept` PLUS
#: whatever the guards refused during it, and a bound with no slack is a bound the fold
#: cannot hit on a busy machine.
#:
#: It is a CEILING ON A FOLD, not an invariant on the file: a journal whose un-foldable rows
#: (the newest stamped row and every undated row) alone exceed it is left over the bound,
#: intact, and says so on the store's line. Read at call time, so a test lowers it with
#: `monkeypatch.setattr(rs, "SAFETY_DENIALS_LIVE_MAX_BYTES", ...)` instead of writing a
#: 786 KB fixture.
SAFETY_DENIALS_LIVE_MAX_BYTES = 786_432    # 0.75 * WITNESS_MAX_BYTES (backlog.py:1450)

#: Days after which one denial row is past every reader's window and moves into its own
#: month's gzip. The store's own rule, imported from nobody — the writer prunes nothing —
#: chosen against the arithmetic above and set equal to stores 13/14/15's 30 because it
#: answers the same question those windows answer: how far back does anything that opens
#: this file look? For the scorecard it is a `since` window in days, not a year.
SAFETY_DENIALS_ARCHIVE_AGE_DAYS = 30

#: Prefix of the month buckets this store writes, named like the ledger (#1975),
#: provenance (#2225) and voice-turn (#2273) archives so one naming rule covers every
#: archive store — and so `main()`'s self-check for a temp file left beside the ledger has
#: nothing new to learn. NOTHING UNLINKS THESE: clause 5's bound half is out of the
#: pattern (no archive store prunes its own gzips), so their total is REPORTED on the
#: store's line, and at the measured rate a month gz is tens of KB (~0.5 MB/year).
SAFETY_DENIALS_ARCHIVE_PREFIX = "denials-archive-"

#: Name of this store's dated SHAPE record, written beside the journal it measures (#4189).
#: The journal folds daily and is archive-only, so every figure a report quotes off it stops
#: being reproducible within a month: six items (#2988 #3245 #3429 #3442 #3484 #3975) each
#: spent a full automod round pinning ONE such number, because the only daily reading lived in
#: `autonomy-runs/79/run_79_*.md`, which this same sweep deletes at
#: `RUN_RECORD_MAX_AGE_DAYS = 30`. One row per `--apply` fold here turns that into a series.
#:
#: It is a SNAPSHOT AT THE FOLD INSTANT, and nothing more: the file is unmeasured between runs
#: and today routinely sits above `SAFETY_DENIALS_LIVE_MAX_BYTES` mid-day (818,199 B measured
#: 2026-11-16T13:29 PST against a 786,432 B bound the fold only reaches at run time), so a
#: witness figure quoted at another instant is still unreproducible from it. Its value is the
#: daily series, and #4189's owed entry is the ruling on whether that is enough.
#:
#: RESOLVED FROM THE JOURNAL'S OWN PARENT, never from a second root constant: the store's rule
#: is that the live journal is NEVER CREATED, so the sidecar is written only by a fold that
#: found a journal, and deriving the path from the same `journal` the fold opened is what makes
#: "beside the journal it measures" true in a test that redirects `SAFETY_DENIALS_JOURNAL` and
#: in production alike. Restating `DATA_ROOT / "safety"` here would be a second path to keep in
#: step, and the one failure mode it buys is writing the witness next to a file nobody reads.
SAFETY_DENIALS_SHAPE_NAME = "denials-shape.jsonl"

#: Days after which one SHAPE row is deleted by this store's own prune. The item's bound half
#: — "the new store is bounded by its own sweeper" — had to be built rather than inherited:
#: nothing in this sweep pruned anything in `safety/` before this change (the month gzips are
#: explicitly unpruned, #3789), so an appending file with no prune is unbounded from day one.
#: 180 is six times the 30-day horizon this sweep already DELETES run records at, and a shape
#: row is ~450 B, so the store is bounded at roughly 80 KB no matter what the refusal rate does.
#:
#: DELETED, not gzipped, and that is a different rule from the store's `ARCHIVE OUT, never
#: delete` — deliberately. That rule protects the guard refusals, which are an audit trail.
#: These rows are derived measurements of that store, six months of them is 80 KB, and the one
#: thing this store must not do is add a second family of unpruned files to a directory whose
#: existing gzips already have no pruner (#3789) — a "safer" archive here would make the store
#: LESS bounded, which is the opposite of the clause.
SAFETY_DENIALS_SHAPE_MAX_AGE_DAYS = 180

#: The substring store 26's report line gains on a run that recorded a shape row. Held as a
#: constant because the skill's store table cites it VERBATIM and the doc guard compares it
#: against what the line actually printed — a phrase restated in prose is a phrase that drifts.
#: It names the file so the line alone says where the record went.
SAFETY_DENIALS_SHAPE_PHRASE = "shape row recorded to denials-shape.jsonl"


def _denial_journal_caps() -> tuple[int | None, int | None]:
    """(FULL_CMD_CHARS, EXCERPT_CHARS) exactly as the journal's WRITER defines them (#4189).

    Imported, never restated, and for store 15's reason sharpened: the two numbers are what
    make a shape row mean something ("34 rows sit at the command cap"), and a copy of them here
    keeps printing a confident count the afternoon the writer moves a cap — the count and the
    cap are then two different facts wearing one number.

    Loaded from the FILE rather than with `from app.harness.denial_journal import ...`, because
    that spelling executes `app/harness/__init__.py`, which imports the loop, the hooks and
    pydantic_ai: exactly what this script must not need when cron, autonomy task #79 or an
    `sh -c` child runs it on a bare interpreter. Store 19's precedent states the criterion —
    "the module drags nothing in ... which is what makes this safe from cron" — and this file
    satisfies it on its own: `denial_journal.py`'s only module-level imports are the standard
    library (its `app.paths` and `app.harness.*` reads are all inside functions), so
    `spec_from_file_location` gives the real, live constants without the package.

    `(None, None)` when the file cannot be loaded at all. The count fields then go null rather
    than falling back to remembered numbers: a shape row that says `null` is visibly silent, a
    shape row that says `1200` after the writer moved the cap is a lie with a date on it. The
    fold itself never depends on this — a measurement does not get to abort the sweep.
    """
    import importlib.util                            # noqa: PLC0415 - see docstring
    try:
        spec = importlib.util.spec_from_file_location(
            "_lloyd_denial_journal_caps",
            _TREE / "app" / "harness" / "denial_journal.py")
        if spec is None or spec.loader is None:
            return None, None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return (module.FULL_CMD_CHARS, module.EXCERPT_CHARS)
    except Exception:                                   # noqa: BLE001 - see docstring
        return None, None


def _denials_shape_path(journal: Path) -> Path:
    """The shape record that belongs to `journal`: its sibling, always (#4189)."""
    return journal.parent / SAFETY_DENIALS_SHAPE_NAME


def _denials_row_at(line: bytes) -> str | None:
    """A denial/shape row's own `at` AS STORED, or None — the head/tail measure (#4189).

    Returned verbatim rather than normalised: the row is a witness, and the question a reader
    asks of `head_at` is "does this equal what `head -1 | jq -r .at` answers", which a
    reformatted stamp would break for any row written with an offset instead of `Z`.
    """
    try:
        row = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(row, dict):
        return None
    value = row.get("at")
    return value if isinstance(value, str) else None


def _denials_shape_row(journal: Path, res: dict, now: float) -> dict:
    """ONE dated measurement of the live journal as it stands after this fold.

    Measured off a single fresh read of the settled file — rows, bytes, head, tail and sha256
    all from the same bytes — because the whole point of the record is to answer a question
    someone asks later with a terminal: `wc -l -c` and `sha256sum` on that file. Two reads, or
    a row count taken from the fold's in-memory `kept` list, is how a record drifts from the
    file it claims to describe; #2251's off-by-one is the same failure one level lower. A row
    that lands between the fold and this read is IN the record and in the printed `after` too,
    because both read this one measurement.

    `rows_after` counts NEWLINE BYTES, which is exactly what `wc -l` counts, not
    "non-empty lines": clause 3's equality is against that command, and on a file whose last
    line lost its terminator the two answers differ — the command's is the one the clause
    promises. The content counts below walk the lines themselves, since a blank line carries no
    fields to count either way.
    """
    raw = journal.read_bytes()
    full_caps, excerpt_caps = _denial_journal_caps()
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    # None rather than 0 when the cap could not be read: `0` is a measurement that says
    # "nothing sits at the cap", which is exactly the false reassurance a null exists to avoid.
    # `rows_with_full_command` needs no cap and stays a real count whatever happens above.
    commands: list[str] = []
    excerpts: list[str] = []
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(row, dict):
            continue
        command = row.get("full_command")
        if isinstance(command, str) and command:
            commands.append(command)
        else:
            # The complement, spelled as the item spells it: a row that carries NO whole
            # command and whose 200-char excerpt is itself at the cap is the row whose command
            # was cut and never stored — the population #3874's field exists to describe.
            excerpt = row.get("excerpt")
            if isinstance(excerpt, str):
                excerpts.append(excerpt)
    at_command_cap = (None if full_caps is None
                      else sum(1 for c in commands if len(c) == full_caps))
    at_excerpt_cap = (None if excerpt_caps is None
                      else sum(1 for e in excerpts if len(e) == excerpt_caps))
    return {
        "at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
        "rows_before": res["before_rows"], "bytes_before": res["before"],
        "rows_after": raw.count(b"\n"), "bytes_after": len(raw),
        "head_at": _denials_row_at(lines[0]) if lines else None,
        "tail_at": _denials_row_at(lines[-1]) if lines else None,
        "archive_files": res["archive_files"], "archive_bytes": res["archive_bytes"],
        "backstop": res["backstop"], "moved": res["moved"], "refused": res["refused"],
        "rows_with_full_command": len(commands),
        "rows_full_command_at_cap": at_command_cap,
        "rows_without_command_excerpt_at_cap": at_excerpt_cap,
        "full_cmd_chars": full_caps, "excerpt_chars": excerpt_caps,
        "sha256": __import__("hashlib").sha256(raw).hexdigest(),
    }


def _prune_shape_rows(existing: bytes, now: float) -> tuple[list[bytes], int, int]:
    """Split shape rows into (keep, pruned count, undated count) at the 180-day horizon.

    An unparseable stamp is KEPT and counted apart, store 26's own rule for the journal it
    measures (#1975's `promotions-archive-None.jsonl.gz` is the precedent named in that
    docstring): a row whose date cannot be read cannot be proved old, and deleting a witness on
    the strength of a parse failure is the failure every store in this file was written against.
    """
    keep: list[bytes] = []
    pruned = undated = 0
    horizon = SAFETY_DENIALS_SHAPE_MAX_AGE_DAYS * 86400
    for line in existing.splitlines(keepends=True):
        seconds = _iso_seconds(_denials_row_at(line))
        if seconds is None:
            undated += 1
            keep.append(line)
        elif now - seconds > horizon:
            pruned += 1
        else:
            keep.append(line)
    return keep, pruned, undated


def _append_denials_shape(journal: Path, res: dict, now: float) -> None:
    """Rewrite the shape record as its surviving rows plus this fold's one new row (#4189).

    Prune and append in ONE atomic replace rather than an append plus a separate rewrite: two
    writes to a witness file means a window in which a crash leaves either the row missing or
    the rows it should have pruned back, and `os.replace` over a fsynced temp — store 13's
    shape, and the reason the temp file reuses `.{name}.archiving` — gives exactly one new row
    and one prune per run, or the file as it was. `wc -l` on the record therefore goes up by
    one on every fold that prunes nothing, which is what the clause asks and what an operator
    can check without reading this function.

    Raises `OSError` (the caller reports it on the store's line and lets the fold stand): the
    fold already happened, and a measurement that can turn its own failure into a failed sweep
    is worse than no measurement — `append_denial`'s fail-open rule, aimed at the reader rather
    than the writer.
    """
    row = _denials_shape_row(journal, res, now)
    shape = _denials_shape_path(journal)
    try:
        existing = shape.read_bytes()
    except OSError:
        existing = b""                       # no record yet: this fold writes the first row
    keep, pruned, undated = _prune_shape_rows(existing, now)
    res["shape_pruned"] = pruned
    res["shape_undated"] = undated
    body = b"".join(keep) + (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
    tmp = shape.parent / f".{shape.name}.archiving"
    try:
        with open(tmp, "wb") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, shape)
    except OSError:
        _unlink_quietly(tmp)
        raise
    res["shape_recorded"] = True
    # The line's `Y bytes live` and the row's `bytes_after` become one measurement, printed and
    # recorded from the same read: two reads of a file another process appends to is how a
    # report and its witness disagree about the same second.
    res["after"] = row["bytes_after"]


def _safety_denial_seconds(line: bytes) -> float | None:
    """Seconds for a denial row's own `at`, or None when it has no readable one.

    `append_denial` stamps `at` with `datetime.now(timezone.utc).isoformat(timespec=
    "seconds")` (`app/harness/denial_journal.py:210`), which is the form `_iso_seconds`
    parses. A row whose `at` is absent, not a string, or whose line is not JSON at all is
    NEVER an archive candidate: it stays in the live file and is counted undated, which is
    the rule that keeps #1975's `promotions-archive-None.jsonl.gz` — a row filed under the
    literal string `None` because the month key came off a stamp the row did not have —
    from ever being written again here.
    """
    try:
        row = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(row, dict):
        return None
    return _iso_seconds(row.get("at"))


def _denials_archive_tally(journal: Path) -> tuple[int, int]:
    """(files, bytes) of the month archives sitting beside `journal`.

    Counted from the DIRECTORY rather than from what this run wrote, which is the whole
    point: the fold must not move unbounded growth one file over, and the only way an
    operator can see THAT is a number that includes the gzips this run did not touch —
    including the ones a later round's rule may decide to bound. Symlinks are neither
    followed nor counted, store 7's rule for a matched entry applied to a glob this store
    owns.
    """
    files = 0
    total = 0
    try:
        candidates = sorted(journal.parent.glob(f"{SAFETY_DENIALS_ARCHIVE_PREFIX}*.jsonl.gz"))
    except OSError:
        return 0, 0
    for path in candidates:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            files += 1
            total += path.stat().st_size
        except OSError:
            continue
    return files, total


def sweep_safety_denials(apply, now, *, journal=None, on_attempt=None) -> dict:
    """Fold denial rows older than SAFETY_DENIALS_ARCHIVE_AGE_DAYS into month gzips, then
    fold on until the live journal is at or below SAFETY_DENIALS_LIVE_MAX_BYTES.

    TWO BOUNDS, evaluated in that order (#3921). The age cut is the one every reader of this
    file asks about and it runs first, so a run that ages rows never pays for the second
    look; the byte ceiling then folds oldest-`at` rows into the SAME month gzips until the
    kept bytes fit under it. The second bound exists because the first is a rate in disguise:
    after a fold, live bytes ARE the rolling-30-day volume, so an age-only store is bounded by
    however often the guards refuse — 644,204 B at the worst 30 days measured, but a plateau
    of 1,263,180 B at the 7-day rate of the same file, over `WITNESS_MAX_BYTES`, which is the
    size at which a round's witness stops being quotable (#2267/#2382). Both bounds ARCHIVE:
    a row the ceiling removes goes into the gzip of its own `at` month exactly like a row the
    window removes, and it is recoverable from there byte-for-byte.

    ARCHIVE ONLY: every row is appended to `its own UTC month`'s gzip BEFORE the live file
    is rewritten, and the live journal is never unlinked — the same order and the same
    rename-over-that-was-never-deleted shape stores 13 and 14 use, for the same reason: the
    guard's refusals are the audit trail of the rail, so a fold that lost a row would be a
    delete wearing the word "archive".

    Store 14's whole mechanism is reused rather than restated. `_archive_append` appends (a
    month bucket from an earlier run grows, it is never rewritten), and
    `_rewrite_live_ledger` renames the kept bytes over the journal only after it stops
    growing — with `noun="journal"`, for store 14's reason: `append_denial` holds no lock
    across its `open("a")`, so the graft-and-retry is what keeps a live refusal landing
    mid-fold from being renamed out of existence (#2251's race, one implementation).

    Two rules are this store's own. Undated rows are kept and counted apart, per
    `_safety_denial_seconds`. And the row with the NEWEST parseable stamp is never archived
    however old it is — store 19's rule (#2924 keeps the newest ceiling sample for the same
    reason), and its content here is that a window measured against `now` which excludes the
    newest row excludes the ENTIRE file: folding it would leave a live journal with no rows
    at all on a machine whose guards refuse constantly, and the one thing a person debugging
    "when did a guard last say no" opens this file for is that row. Keeping it costs one row
    (~570 B at the measured mean) and cannot dent the bound above.

    `on_attempt` is store 13's graft hook, passed straight through for the test that proves
    a row landing mid-fold is grafted rather than stepped over; production never passes it.
    """
    journal = Path(journal) if journal is not None else SAFETY_DENIALS_JOURNAL
    out = {"apply": apply, "present": False, "before": 0, "after": 0, "bytes": 0,
           "moved": 0, "archived": 0, "undated": 0, "kept_newest": 0,
           "backstop": 0, "backstop_bytes": 0, "kept_bytes": 0, "over_bound": False,
           "archive_files": 0, "archive_bytes": 0, "refused": None,
           # #4189's shape record: set by `_append_denials_shape` on the one path that writes
           # it, and read by `_safety_denials_line` to decide whether the line says so.
           "before_rows": 0, "shape_recorded": False, "shape_pruned": 0, "shape_undated": 0,
           "shape_refused": None}

    def with_archives(res: dict) -> dict:
        # Taken on EVERY return, including the absent-journal one: an operator deciding
        # whether the fold is working reads the archive total, and it is the archives that
        # exist, not the ones written since they last looked.
        res["archive_files"], res["archive_bytes"] = _denials_archive_tally(journal)
        # ... and this is the ONE place the shape record is written, on purpose (#4189). The
        # fold returns from five places — absent journal, nothing to move, a dry run, a refused
        # archive append, a refused rewrite — and the clause is that an `--apply` run appends
        # exactly one row whatever the fold did. Hooked here rather than at the end of the
        # function, the early returns silently lose the zero-moved run (the common case on a
        # quiet day, and the one the clause names) and both refusals, which are exactly the runs
        # a witness is worth having for. `present` gates the store's own NEVER-CREATED rule: no
        # journal means no measurement of it, and no sidecar claiming one; `apply` keeps a dry
        # run as dry as the byte-identity node already holds it to.
        if res["present"] and apply:
            try:
                _append_denials_shape(journal, res, now)
            except OSError as exc:
                res["shape_refused"] = f"{type(exc).__name__}: {exc}"
        return res

    try:
        raw = journal.read_bytes()
    except OSError:
        return with_archives(out)          # absent journal: a guard that has never refused
    out["present"] = True
    out["before"] = out["after"] = len(raw)
    # Newlines, not `len(lines)`: the shape row's `rows_after` is measured the same way so the
    # two ends of the fold's own arithmetic are the same measurement as `wc -l` (#4189 clause 3).
    out["before_rows"] = raw.count(b"\n")

    lines = raw.splitlines(keepends=True)
    stamps: list[float | None] = []
    newest_at: float | None = None
    newest_index = -1
    for index, line in enumerate(lines):
        seconds = _safety_denial_seconds(line)
        stamps.append(seconds)
        if seconds is None:
            out["undated"] += 1
        # `>=`, not `>`: on a tie the LATER line is the later append of an append-only file,
        # and that is the newest row in the sense a reader means.
        elif newest_at is None or seconds >= newest_at:
            newest_at, newest_index = seconds, index

    buckets: dict[str, list[bytes]] = {}
    kept_idx: list[int] = []        # indices the AGE cut kept, in file order
    for index, line in enumerate(lines):
        seconds = stamps[index]
        if seconds is None:
            kept_idx.append(index)                             # undated: stays, counted apart
            continue
        if index == newest_index:
            out["kept_newest"] = 1
            kept_idx.append(index)                             # never archived, however old
            continue
        if now - seconds <= SAFETY_DENIALS_ARCHIVE_AGE_DAYS * 86400:
            kept_idx.append(index)                             # inside the window
            continue
        # The bucket is the ROW's month, never the month the sweep ran: a fold that filed
        # every aged row under `now` would put October's refusals in a November gz and make
        # "open last month's archive" meaningless.
        buckets.setdefault(time.strftime("%Y%m", time.gmtime(seconds)), []).append(line)

    # #3921, the store's SECOND bound. The cut above bounds the file by the RATE the guards
    # refuse at — live bytes after a fold are exactly the rolling-30-day volume — and that
    # rate went 7,180 B (2026-10-31) to 65,176 B (2026-11-07) in a week, whose 7-day mean
    # extrapolates to a 1,263,180 B plateau over the witness cap. So once the cut has had its
    # say, fold oldest-`at` first until the kept bytes are at or below
    # SAFETY_DENIALS_LIVE_MAX_BYTES. Summed over the KEPT rows and not over the file: rows the
    # cut already aged are gone, and the backstop is additive to the cut — it archives rows the
    # cut would have kept, and never re-buckets one the cut archived.
    # `len(line)` on a `splitlines(keepends=True)` line IS the row's on-disk byte count,
    # newline included, so this sum equals `len(b"".join(kept))` = `out["after"]` = what
    # `wc -c` answers — the number `over_bound` and the report line speak. Adding a newline per
    # row here over-counts one byte a row and claims a size the file does not have.
    kept_bytes = sum(len(lines[i]) for i in kept_idx)
    backstop = 0
    backstop_bytes = 0
    if kept_bytes > SAFETY_DENIALS_LIVE_MAX_BYTES:
        # Oldest first, skipping the two classes nothing may fold: the newest stamped row
        # (`out["kept_newest"]`'s rule, #3789 clause 3 — and it is always inside the window, so
        # it is in `kept_idx` precisely because it is protected) and every undated row (store
        # 14's rule: no parseable `at` means no proven month, and a `None` month is an orphaned
        # row wearing an honest filename). Folded rows join the SAME `buckets` dict, so they go
        # through the same `_archive_append` before the rewrite and inherit its skip-lines-it-
        # already-holds behaviour — an identical row the cut also aged is archived once.
        for _seconds, index in sorted((stamps[i], i) for i in kept_idx
                                     if i != newest_index and stamps[i] is not None):
            if kept_bytes <= SAFETY_DENIALS_LIVE_MAX_BYTES:
                break
            buckets.setdefault(time.strftime("%Y%m", time.gmtime(stamps[index])),
                               []).append(lines[index])
            kept_idx.remove(index)
            backstop += 1
            backstop_bytes += len(lines[index])
            kept_bytes -= len(lines[index])
    kept = [lines[i] for i in kept_idx]
    # True when the fold gave up everything it is ALLOWED to give and the journal is STILL
    # over the bound, because the un-foldable residue (the newest row plus the undated rows)
    # is itself bigger than the ceiling. Reported, never failed: `live <= bound` is the target
    # of a fold, not an invariant on a file, and the two alternatives — unlink the journal or
    # drop rows to hit the number — are the exact failure every other store here was written
    # against. It is also why a bound the residue can exceed has to be stated as a bound.
    over_bound = kept_bytes > SAFETY_DENIALS_LIVE_MAX_BYTES

    out.update({"moved": sum(len(rows) for rows in buckets.values()),
                "bytes": sum(len(ln) for rows in buckets.values() for ln in rows),
                "backstop": backstop, "backstop_bytes": backstop_bytes,
                "kept_bytes": kept_bytes, "over_bound": over_bound})
    if not buckets or not apply:
        return with_archives(out)

    def target_for(month: str) -> Path:
        return journal.parent / f"{SAFETY_DENIALS_ARCHIVE_PREFIX}{month}.jsonl.gz"

    def read_size() -> int:
        return len(journal.read_bytes()) if journal.is_file() else -1

    # Archives FIRST, live file second — store 13's order, the one that makes loss
    # impossible. `_archive_append` skips lines the month gz already holds, because a
    # rewrite that then refuses leaves every candidate in both places and a later pass would
    # otherwise write them twice.
    try:
        for month in sorted(buckets):
            _archive_append(target_for(month), buckets[month])
    except OSError as exc:
        out["refused"] = (f"archive append failed ({type(exc).__name__}: {exc}); "
                          f"live journal intact")
        return with_archives(out)

    # The kept bytes are the original byte strings re-emitted — never a `json.dumps` of the
    # parsed row, which would rewrite key order, separators and float formatting and turn a
    # fold into a rewrite of every line the store kept. `len(raw)`, the snapshot's OWN end,
    # is handed to the helper rather than a size re-read after that gzip loop: a re-read
    # moves `seen` past any refusal `append_denial` landed while the archives were being
    # built, and that row would sit in neither `body` nor the grafted tail while
    # `os.replace` renamed the file over it (#2251's off-by-one, named in the helper).
    settled, refusal = _rewrite_live_ledger(journal, b"".join(kept), len(raw),
                                            on_attempt=on_attempt, noun="journal")
    if not settled:
        out["refused"] = refusal
        return with_archives(out)
    out["after"] = read_size()
    out["archived"] = out["moved"]
    return with_archives(out)


def _safety_denials_line(p: dict) -> str:
    """The report line for store 26, in store 14's shape: the count in the field before the
    parenthesis, then `(X -> Y bytes live, Z B out)`, the `no journal yet` branch for an
    absent store, and the month archives named on every branch — the fold's own output AND
    the bytes already parked beside the store."""
    label = f"  safety denials >{SAFETY_DENIALS_ARCHIVE_AGE_DAYS}d"
    arch = (f" [{p['archive_files']} month archive(s), {p['archive_bytes']} B archived]"
            if p["archive_files"] else " [no month archive yet]")
    tail = (f" — {p['undated']} undated row(s) kept (no parseable `at`)"
            if p["undated"] else "")
    # #3921: named only when it fired, so a line that reads as it did before the backstop
    # existed is evidence the age cut was enough this run — the two bounds have different
    # fixes (a widening window vs a rate that needs chasing), and a line that cannot tell them
    # apart sends the next reader after the wrong one. The bound is spelled into the phrase
    # because the skill's store table cites that phrase and the doc guard requires a real
    # report-line substring.
    bs = (f", {p['backstop']} of the {p['moved']} by the {SAFETY_DENIALS_LIVE_MAX_BYTES} B "
          f"byte backstop" if p["backstop"] else "")
    if p["over_bound"]:
        bs += (f" — STILL ABOVE IT at {p['kept_bytes']} B kept "
               f"(the newest row and {p['undated']} undated row(s) never fold)")
    # #4189: the shape record is reported on the store's OWN line, never as a store of its own.
    # A 29th line would need a 29th table row and a 29th item in two documents' enumerations
    # (`tests/test_retention_sweep.py` pins `len(report) == 28`, the literal `28 stores` and the
    # SKILL.md<->autonomy/79 parity node) for a file that only exists to qualify the line below
    # it. The phrase is a constant because the skill cites it verbatim; the parenthetical is
    # conditional because a prune that fired has to be visible, and one that did not must not
    # leave the reader hunting for a number that was never there.
    shape = ""
    if p["shape_refused"]:
        shape = f" — SHAPE RECORD FAILED ({p['shape_refused']})"
    elif p["shape_recorded"]:
        shape = f" — {SAFETY_DENIALS_SHAPE_PHRASE}"
        if p["shape_pruned"] or p["shape_undated"]:
            shape += (f" ({p['shape_pruned']} pruned >"
                      f"{SAFETY_DENIALS_SHAPE_MAX_AGE_DAYS}d, "
                      f"{p['shape_undated']} shape row(s) kept undated)")
    if not p["present"]:
        return f"{label}: no journal yet — nothing to bound{arch}"
    if p["refused"]:
        return (f"{label}: REFUSED ({p['refused']}) — live journal intact, "
                f"{p['archived']} row(s) already archived{shape}{arch}")
    verb = "archived" if p["apply"] else "would archive"
    if p["moved"] == 0:
        return f"{label}: 0 {verb} ({p['before']} bytes live){bs}{tail}{shape}{arch}"
    if not p["apply"]:
        return (f"{label}: {p['moved']} {verb} ({p['before']} bytes live, "
                f"{p['bytes']} B of it){bs}{tail}{arch}")
    return (f"{label}: {p['moved']} {verb} ({p['before']} -> {p['after']} bytes live, "
            f"{p['bytes']} B out){bs}{tail}{shape}{arch}")


# ── #3815: the microcompact reduction sidecar ────────────────────────────────────
# `app/harness/microcompact.reduction_sidecar_path` writes
# `<session_id>.microcompact-reduced.json` into the SAME directory and the SAME
# `*.json` glob this script walks. The predicate lives there; this script is stdlib-only
# and runs from cron with no venv, so it restates the suffix — the same sanctioned copy
# `NON_USER_PLATFORMS` above is, and pinned to the writer's constant by
# tests/test_microcompact_sidecar_naming.py::test_the_groundskeeper_restatement_has_not_drifted.
# Kept below every cited line in this file: `architecture/autonomy-jobs.md` cites line
# 615 of it by number and tests/test_architecture_coverage_doc_claims.py reads it back.
SIDECAR_SUFFIX = ".microcompact-reduced.json"


def _is_reduction_sidecar(name: str) -> bool:
    """True for a reduction sidecar's filename, False for a session head's.

    The suffix test, and the only place in this script that spells the suffix. A
    substring test would be a different rule and a wrong one: a transcript whose own
    id contains the marker is still a transcript.
    """
    return str(name or "").endswith((SIDECAR_SUFFIX, SIDECAR_SUFFIX + ".gz"))  # #4328: .gz too


def _sidecar_beside(head: Path, sessions_dir: Path) -> list[Path]:
    """The live sidecar file(s) belonging to the head `head`, if any.

    Globbed by stem rather than built by concatenation so a head whose sidecar was
    written under either spelling of the pair is found, and filtered through
    `_is_reduction_sidecar` so a head named like a sidecar can never return itself.
    Returns paths that exist and are not already archived — a `.json.gz` is what this
    function's caller produces, not what it consumes.
    """
    stem = head.stem
    found = []
    for cand in sorted(sessions_dir.glob(f"{stem}*{SIDECAR_SUFFIX}")):
        if cand.exists() and _is_reduction_sidecar(cand.name):
            found.append(cand)
    return found


#: The store this arm prunes, and the tree its paths are relative to. Both hang off
#: `DATA_ROOT` exactly as `MEMORY_GRAPH_DIR` does, and through the same one spelling:
#: `kg_store_for_root` is the resolver the guardian's tripwire also calls (#1525), and
#: importing the function rather than restating `_pipeline/vault-derived/kg.sqlite` here is
#: the point: a sweep that spelled the database path out against its own root is how a
#: prune aimed at a sandbox lands on the live store instead (#1415). Redirect these two
#: names — as `tests/test_retention_sweep.py` does for every other store constant — to
#: point the arm at a copy.
KG_DB_PATH = kg_store_for_root(DATA_ROOT)
KG_FACTS_ROOT = KG_DB_PATH.parent / "facts"


def _kg_index_residue(facts_root: Path, db_path: Path, *,
                      apply: bool) -> tuple[str, int]:
    """Index residue: `facts_idx` rows whose file is gone and `entities` rows with no
    directory. The 27th store, and the only one of the 27 that mutates the shared
    knowledge store — which is why every rule below is a refusal rather than a setting.

    Why a sweep has to do this at all
    --------------------------------
    Deleting a fact file does not retire its `facts_idx` rows: `reindex()` rebuilds
    from the tree and `entities.register()` only ever inserts (`app/kg_store.py:1329`),
    so a registration outlives the directory that created it and nothing on this box
    ever removed the row. The live store measured 2026-11-08 carries 6 rows on 4 paths
    under `/tmp/blastroute2_u9ny_mb6/`, a scratch tree tmpfs has already reclaimed
    (#3095 — the writer reached the live store through it), plus that same scratch name
    as an `entities` row, and 44 entity rows naming no directory at all. Nothing
    bounded either number; a full `reindex()` would clear the fact half by rewriting
    195,082 rows to drop 6.

    How it reaches the store, and what it refuses to touch
    ------------------------------------------------------
    Reads and writes go through `app.kg_store` and nowhere else — no `sqlite3` handle is
    opened on `kg.sqlite` here, because that connection belongs to the engine's writers.
    Selection is `facts_idx.file_row_counts()` (every path the index names, retired rows
    included — a retired row is still a row the arm must be able to SEE),
    `entities.rows()` for the registry, `edges.active_endpoints()` and `aliases.all()`
    for what may not go.

    It NEVER writes an `edges` row. The 14 active edges naming a ghost entity are real
    relationships whose object simply never got a directory — `87804 Arize AI
    -[discusses]-> AI Agent Evaluation` is knowledge, not residue — so an entity named
    by an active edge is HELD and named on the line; whether those edges get expired or
    their objects re-homed is a ruling this arm does not make. An alias canonical is
    held for the same reason in the other direction: `entities.remove()` is
    `DELETE FROM entities` (`app/kg_store.py:1093`; the table has no `expired_at`, which
    is the one place this arm is not reversible), so removing a canonical would leave
    its surface resolving to a name with no entity behind it.

    Why the line separates NAMED from MARKED
    ----------------------------------------
    `facts_idx.expire_files` writes `WHERE expired_at IS NULL AND invalid_at IS NULL`
    (`app/kg_store.py:1371`), so of the 6 live rows it names on the real store only the
    2 the quarantine pass left alone take a new stamp — 4 already carry `invalid_at`
    from 2026-10-19. "6 expired" would be a false count and "2 expired" would hide the
    4 rows this pass selected and did not touch, so both numbers are printed, plus the
    rows that were already retired when this arm found them.

    An absent store is `no store yet`, never a zero: a store that has not been created
    is a fresh box, and an absent file is created by the first writer, not by this one.
    A store that opens and then fails to answer is `store unreadable`, never a clean
    `0 named`, because a sweep that reports a clean night over a store it could not
    read is the failure #60 was written against.
    """
    line_head = "  kg index residue:"
    try:
        try:
            from app.kg_store import KGStore
        except ModuleNotFoundError:
            # The same file the engine's writers import, spelled without the package, for
            # the reason this file already carries that fallback above: `app` is a name a
            # stray `app.py` earlier on `sys.path` can shadow. A total failure to import
            # is not an empty store — it goes to `store unreadable` below, because an arm
            # that prints a clean line over a store it never opened is the
            # monitor-reports-success defect this repo keeps having to write down.
            from kg_store import KGStore
    except Exception as exc:
        return (f"{line_head} store unreadable: {type(exc).__name__}: {exc}", 0)
    store = None
    if Path(db_path).is_file():
        try:
            store = KGStore(Path(db_path))
            counts = dict(store.facts_idx.file_row_counts())
            registry = list(store.entities.rows())
            held_by_edge = set()
            for edge in store.edges.active_endpoints():
                held_by_edge.add(str(edge[0]))
                held_by_edge.add(str(edge[1]))
            canonicals = {str(c) for c in store.aliases.all().values() if c}
        except Exception as exc:
            return (f"{line_head} store unreadable: {type(exc).__name__}: {exc}", 0)
    else:
        return (f"{line_head} no store yet (dry run: created on first write)", 0)

    root = Path(facts_root)
    absent: list[tuple[str, Path, int]] = []
    for key in sorted(counts):
        key = str(key)
        if not key:
            continue
        # Absolute keys are used as-is: a row written with `/tmp/…/A.md` in it describes
        # that path and nothing under the facts tree, and joining it under the root would
        # test `<root>/tmp/…` — a file that never existed — and name a row whose real file
        # may be sitting right there.
        target = Path(key)
        if not target.is_absolute():
            target = root / key
        if not target.exists():
            absent.append((key, target, int(counts[key] or 0)))
    named_rows = sum(n for _k, _t, n in absent)

    registry_names = sorted({str(r.get("name") or "") for r in registry} - {""})
    # `root / name` is the whole test. For a name containing a slash — `Databricks AI/BI
    # Genie` — it lands on the nested directory that genuinely holds that entity's fact
    # file below the depth the nightly report walks, and `is_dir()` is True, so the row is
    # held. The report counts those two as ghosts because it compares against
    # `root.iterdir()`; this arm holds them anyway, because holding a row the report calls
    # a ghost costs one more nightly line and removing one deletes the registry entry that
    # owns live facts.
    ghosts = [n for n in registry_names if not (root / n).is_dir()]
    held = sorted(n for n in ghosts if n in held_by_edge or n in canonicals)
    removable = [n for n in ghosts if n not in set(held)]

    marked = removed = 0
    if apply and absent:
        try:
            # `root=` is the tree those keys were indexed against, and the store matches
            # on that spelling: it re-relativises every path it is handed against `root`
            # and falls back to the absolute string, exactly as `reindex` stored them. A
            # call without it would default to `VAULT_FACTS_ROOT` — the live tree — and
            # the WHERE clause would then match a different spelling than the one in the
            # row, marking 0 rows while reporting that it had marked them.
            marked = store.facts_idx.expire_files([t for _k, t, _n in absent], root=root)
        except Exception as exc:
            return (f"{line_head} fact side NOT retired: {type(exc).__name__}: {exc}", 0)
    if apply and removable:
        try:
            for name in removable:
                if store.entities.remove(name):
                    removed += 1
        except Exception as exc:
            return (f"{line_head} entity side incomplete: removed {removed} of "
                    f"{len(removable)} before {type(exc).__name__}: {exc}", removed)

    line = (f"{line_head} {named_rows} fact row(s) on {len(absent)} absent path(s) named, "
            f"{marked} row(s) marked expired, {removed} entity row(s) removed, "
            f"{len(held)} entity name(s) held by a live edge or an alias canonical")
    if named_rows != marked:
        line += (f", {named_rows - marked} row(s) already carried a retire stamp and "
                 f"were left as they were")
    if held:
        line += f" [{', '.join(held[:3])}{' etc' if len(held) > 3 else ''}]"
    if absent:
        line += f" [{', '.join(f'{k} ({n})' for k, _t, n in absent[:3])}" \
                f"{' etc' if len(absent) > 3 else ''}]"
    if not apply:
        line += (f" (dry run: {named_rows} row(s) would be marked, {len(removable)} "
                 f"entity row(s) would be removed)"
                 if (named_rows or removable) else " (dry run: nothing pending)")
    return line, marked + removed


# ---------------------------------------------------------------------------
# Store 29 (the 29th line the report prints, and printed LAST): the ceiling's UNREAD
# per-Bash-call report files under `<data root>/_pipeline/ceiling/` (#4205).
# ---------------------------------------------------------------------------
#
# How the files arise, from the writer. `agent_mcp/_resource_ceiling.py` hands one report
# per Bash call from the child process to the parent: `_write_report` writes
# `report.with_suffix(suffix + ".tmp")` and then `tmp.replace(report)` (:601-612), into
# `REPORT_DIR = _DATA_ROOT / "_pipeline" / "ceiling"` (:177), and `finish()` — after it has
# appended the sample row and read the report — unlinks ONLY ITS OWN report (docstring
# :1115). Two residue classes are therefore structural rather than accidental:
#
# * a `<unit>.report` whose reader died with the spawn, which no `finish()` ever reaches,
#   because the process that would have called it is the one that died; and
# * a `<unit>.report.tmp` left by a crash between the write and the `replace` — a name no
#   `*.report` glob matches and that nothing in the writer ever renames or unlinks.
#
# Nothing bounded either one. `git grep -n "lloyd-bash-ceiling" -- scripts/` before this
# store returned only this file's own name, and the writer has no `glob`/`iterdir` over
# `REPORT_DIR` at all, so it cannot reap what it does not list. #2924 measured the same
# residue and ruled in its own analysis that "the retention entry therefore has to cover
# both the new JSONL and this existing dir", then shipped only the JSONL arm — the live
# directory held 631 entries / 242,822 B on 2026-11-16, oldest 2026-10-12 (35 days), with
# 500 of the 630 `.report` files already past 7 days. A closed item is not an owner.
#
# Why an age window is the right bound and why no reader breaks: a `.report` answers one
# question — what did this one call peak at — and the answer's durable home is the sample
# row in `ceiling-samples.jsonl`, the store printed 21st, which exists precisely so the
# distribution survives the process that produced it. Once that row exists the file is
# unread by construction; and nothing could re-read a report whose reader died anyway, so
# no "is it still needed" signal is available to a rung here. The unit that grows is the
# FILE COUNT at ~18 files/day (#1010 and store 24's reason: file count matters on this box
# and `df -h` never shows it), which is why the window is 7 days and not the 30 the byte
# stores use — the same horizon the loop's own round dirs (`WORKTREE_DIR_MAX_AGE_DAYS`) and
# the per-session scratch (`SESSION_CWD_MAX_AGE_DAYS`) hold, and one that steady-states
# this directory near 130 files at tonight's arrival rate.
#
# Three rules this store inherits rather than invents: the directory is never created
# (#2354 — `CeilingUnit.__init__`'s `REPORT_DIR.mkdir` at :734 owns it, and a sweep that
# created it would report a box that has never run a Bash call as one whose calls left
# nothing); a symlink is counted as held and never followed (store 7's rule, and the reason
# the walk uses `lstat`); `apply=False` decides every byte from the same read an applied run
# decides from and unlinks nothing (#2005/#2006/#2008).
CEILING_REPORT_DIR = DATA_ROOT / _CEILING_MODULE.REPORT_DIR.relative_to(
        _CEILING_MODULE._DATA_ROOT
)

#: The two name classes, composed from the writer's OWN prefix constant rather than spelled
#: out again here: `CeilingRun.__init__` names its file `f"{unit}.report"` where every `unit`
# opens with `_resource_ceiling.UNIT_PREFIX`, and `_write_report` makes its scratch name by
# appending `.tmp` to that. The tmp half is the crash residue and gets its own count on the
# line, because a `*.report` glob does not match it and a line that reported only the first
# class would read as "bounded" over files that are not bounded.
CEILING_REPORT_GLOB = f"{_CEILING_MODULE.UNIT_PREFIX}-*.report"
CEILING_REPORT_TMP_GLOB = f"{_CEILING_MODULE.UNIT_PREFIX}-*.report.tmp"

#: Days after which an unread report is residue. ONE knob, named here rather than inlined,
#: and its value is printed in the line's label so an operator reading `0 deleted` can see
#: which horizon produced it. See the block above for why 7 and not 30.
CEILING_REPORT_MAX_AGE_DAYS = 7


def sweep_ceiling_reports(apply: bool, now: float, *, root: Path | None = None,
                          max_age_days: int | None = None) -> dict:
    """Delete unread ceiling report files past the horizon. Store 29.

    Aged on each file's OWN mtime — the instant that call's writer finished it — and
    deleting WHOLE files, because the unit the store grows in is one file per spawn that
    died before its reader ran. `.report` and `.report.tmp` are counted and deleted in
    separate counters: the tmp half is `_write_report`'s write-then-replace crash residue,
    which `CEILING_REPORT_GLOB` cannot match, so a single count would silently bound two
    thirds of the store and report one.

    Four rules, none of them this store's:

    * an absent directory is reported as `present: False` and NEVER created (#2354 — the
      writer's own `REPORT_DIR.mkdir` owns it);
    * a NON-DIRECTORY sitting at the store path is reported in `not_a_dir` and never
      walked: an entry of the wrong type is somebody else's file, and a glob over it would
      raise out of the whole sweep;
    * a symlink carrying either name is counted in `held_link` and never followed, never
      removed, and its `lstat` is the only metadata read (store 7);
    * `apply=False` decides every byte from the same read and unlinks nothing.

    `root`/`max_age_days` are injection points for the offline tests, which is also why the
    horizon is a module-level name a test can pass past.
    """
    out = {"apply": apply, "present": False, "not_a_dir": None,
           "files": 0, "stale": 0, "deleted": 0, "kept": 0, "bytes": 0,
           "tmp_files": 0, "tmp_stale": 0, "tmp_deleted": 0, "tmp_bytes": 0,
           "held_link": 0, "refused": 0,
           "horizon_days": CEILING_REPORT_MAX_AGE_DAYS if max_age_days is None
           else int(max_age_days)}
    store = Path(root) if root is not None else CEILING_REPORT_DIR
    if store.is_dir():
        out["present"] = True
    elif store.exists():
        out["not_a_dir"] = store.name
        return out
    else:
        return out
    cutoff = now - out["horizon_days"] * 86400

    # One loop over both name classes, with the counter pair chosen by which pattern the
    # name matches — so the two classes cannot be aged by two different rules by accident.
    for pattern, (n_key, stale_key, del_key, bytes_key) in (
            (CEILING_REPORT_GLOB, ("files", "stale", "deleted", "bytes")),
            (CEILING_REPORT_TMP_GLOB, ("tmp_files", "tmp_stale", "tmp_deleted",
                                       "tmp_bytes"))):
        for f in sorted(store.glob(pattern)):
            try:
                st = f.lstat()       # lstat, not stat: a symlink's own metadata is the
            except OSError:          # only metadata this rung is allowed to read
                continue
            out[n_key] += 1
            if f.is_symlink():
                out["held_link"] += 1
                continue
            if st.st_mtime >= cutoff:
                out["kept"] += 1
                continue
            out[stale_key] += 1
            if not apply:            # dry run: the bytes this delete WOULD take, counted
                out[bytes_key] += st.st_size
                continue             # from the same read an applied run decides from
            try:
                f.unlink()
            except OSError:          # a file that would not unlink is named on the line,
                out["refused"] += 1  # and its bytes are not claimed as freed
                continue
            out[del_key] += 1
            out[bytes_key] += st.st_size
    return out


def _ceiling_reports_line(p: dict) -> str:
    """The report line for store 29, on the capture store's (#3188) verb pair.

    Dry run ends `N would delete, X KiB candidate` and an applied run `N deleted, X KiB
    freed` — the same two words store 22's captures line uses, so the historical suffix
    selector counts this line and a dry run never claims bytes it did not free (#1574's
    `0 deleted` complaint). The facts that are not a count come first: an entry of the wrong
    type at the store path, then the absent directory (a box that has never finished a Bash
    call under this build, and one this sweep must never create), then a held symlink named
    rather than silently skipped (store 7's rule).

    The `.report.tmp` clause prints in every form that reaches it, including beside
    `0 deleted`: 120 reports and 0 tmp residue and 120 reports and 1 tmp residue are
    different states of the leak, and a line that folded them would report the second as
    the first.
    """
    label = f"  ceiling report files >{p['horizon_days']}d"
    tmp = (f"; {p['tmp_files']} write-then-replace residue file(s), "
           f"{p['tmp_deleted'] if p['apply'] else p['tmp_stale']} "
           f"{'deleted' if p['apply'] else 'would delete'}, "
           f"{p['tmp_bytes'] / 1024:.0f} KiB "
           f"{'freed' if p['apply'] else 'candidate'}")
    if p["not_a_dir"]:
        return (f"{label}: REFUSED ({p['not_a_dir']} sits where the report dir belongs"
                f") — held, nothing walked")
    if not p["present"]:
        return f"{label}: no ceiling report dir yet — nothing to bound"
    tail = f" ({p['refused']} would not unlink, left in place)" if p["refused"] else ""
    head = (f"of {p['files']} report file(s)"
            + (f", {p['held_link']} symlink held (never followed)"
               if p["held_link"] else ""))
    n = p["deleted"] if p["apply"] else p["stale"]
    verb = "deleted" if p["apply"] else "would delete"
    unit = "freed" if p["apply"] else "candidate"
    return (f"{label}: {head} — {n} {verb}, "
            f"{p['bytes'] / 1024:.0f} KiB {unit}{tmp}{tail}")


# ── store 29's second arm: the ceiling SCOPES' residue (#4807) ────────────────
#
# `agent_mcp/_resource_ceiling.py` runs every Bash call inside a transient scope in
# lloyd.slice, and a transient unit's *failed* record is kept by systemd until somebody
# clears it. #4807 makes units fail on purpose — a scope that outlived its call is now capped
# by `RuntimeMaxSec=` and ends `failed` with `Result=timeout`, which is what turns a permanent
# leak into a visible one — so the clearer is not a separate improvement, it is the half that
# makes the cap shippable. Measured on this box 2026-12-03, before any of it shipped: 1205
# `lloyd-bash-ceiling*` units in `failed` out of 1210 failed units total (1043 of them
# `Result=success`, i.e. ordinary non-zero exits, 162 `oom-kill`), 1209 transient fragments
# under /run/user/1000/systemd/transient/, and `systemctl --user is-system-running` answering
# `degraded`. Nothing had ever cleared any of it — `git grep -n "reset-failed\|systemctl" --`
# this file returned zero matches before this section — and `reset-failed` is a refused harness
# verb (`app/harness/safety.py:220`), so no interactive session can clear it either. This arm
# is the only route the box has.
#
# Uniquely among the stores here, the thing being swept is not a path: it is state in the live
# user manager, which no `rs`-fixture redirect can aim somewhere safe. So the read is a
# read-only `systemctl --user list-units`, safe from any process, and the write is guarded
# twice over — by `--apply` like every deletion, and by `CEILING_UNIT_RESET_ENABLED`, which the
# test suite switches off because a pytest run clearing a real unit of the live manager is the
# one failure mode of this arm that no redirected path could undo.
CEILING_UNIT_ALLOW_PREFIX = _CEILING_MODULE.UNIT_PREFIX + "-"   # from the module, never retyped
CEILING_UNIT_ALLOW_SUFFIX = ".scope"
#: Units per `reset-failed` invocation. systemd takes them in one command, but a bounded batch
#: keeps a refused call attributable to a known 200 names instead of to the whole residue.
CEILING_UNIT_RESET_BATCH = 200
CEILING_UNIT_TIMEOUT_S = 30
#: The `rs` fixture sets this False for the whole suite. A module attribute rather than an env
#: var, because what it guards is not a path and so is not redirectable by the table there.
CEILING_UNIT_RESET_ENABLED = True


def is_ceiling_unit(name: str) -> bool:
    """Is `name` a transient scope the Bash resource ceiling created? True or False.

    This predicate is the entire safety of the arm: it is what keeps a routine retention tick
    from clearing a failed unit somebody is mid-way through diagnosing. `_resource_ceiling`
    names its units `<UNIT_PREFIX>-<pid>-<8 hex>.scope`, so the prefix comes FROM the module
    (a string copied here would be wrong the day the prefix changes, and wrong quietly) and the
    shape must be complete — prefix, then `-`, then something, then `.scope`.

    False is a unit this sweep will never put on a command line, whatever else is true of it.
    That is not hypothetical: the failed list on this box right now contains
    `app-com.microsoft.VSCode-8290.scope`, `lloyd-4807-probe-a.scope` and
    `lloyd-triage-detach.scope` — hand-made transient scopes whose failed record a human
    planted and may still want to read. A `.service` or `.timer` never matches either, and
    neither does anything merely *mentioning* the prefix, because `unit_names` reads column 0
    and no description column.
    """
    if not (name.startswith(CEILING_UNIT_ALLOW_PREFIX)
            and name.endswith(CEILING_UNIT_ALLOW_SUFFIX)):
        return False
    middle = name[len(CEILING_UNIT_ALLOW_PREFIX):-len(CEILING_UNIT_ALLOW_SUFFIX)]
    # `<prefix>-.scope` is a name this module cannot produce. A list row that short means the
    # output is not the shape this parses, and an unexpected shape stops rather than resets.
    return bool(middle)


def unit_names(raw: str) -> list[str]:
    """Column 0 of each `list-units` row. Blank rows are skipped, and so is a row whose first
    column is still a bullet or a `*` marker: naming a unit by a punctuation character on a
    `reset-failed` command line would be a wrong name, not a no-op."""
    names = []
    for line in raw.splitlines():
        cols = line.split()
        if not cols or cols[0] in ("\u25cf", "*"):
            continue
        names.append(cols[0])
    return names


def systemctl_user(args: list[str]) -> tuple[int, str]:
    """One `systemctl --user …` call as `(exit code, stdout)`; `(-1, "")` if it could not run.

    A subprocess from this script — the same shape `agent-services/guardian/guardian.py:3480`
    uses to talk to systemd, and the only shape available, since the harness refuses
    `reset-failed` and `stop` as Bash-tool verbs. Never raises: a bench arm with no user
    manager gets `(-1, "")`, which the caller reports as a skipped arm rather than as a clean
    box. `-1` is not a systemd exit code, so the two cases cannot be confused downstream.
    """
    import subprocess
    try:
        proc = subprocess.run(["systemctl", "--user", *args],
                              capture_output=True, text=True,
                              timeout=CEILING_UNIT_TIMEOUT_S, check=False)
    except Exception as exc:                                      # noqa: BLE001
        # TimeoutExpired, FileNotFoundError, OSError — all one answer: the manager did not
        # talk, so nothing is known about the box and nothing on it was changed. The reason
        # goes back in the second slot rather than to a logger, because this script has no
        # logger at all (it prints, and its report is the artifact) and a swallowed exception
        # here is a failure nobody downstream could read.
        return -1, f"could not run: {type(exc).__name__}"
    if proc.returncode != 0:
        # stderr is carried, not dropped: the caller publishes it, so `reset-failed` refusing
        # a unit is a line in the report rather than a number that happens not to have moved.
        return proc.returncode, (proc.stderr or "").strip()[:200]
    return proc.returncode, proc.stdout or ""


def sweep_ceiling_unit_residue(apply: bool, now: float, *, runner=None) -> dict:
    """Every unit the user manager holds in `failed`, filtered to the ceiling's, then cleared.
    Report dict.

    `runner` is the injectable boundary — the same `(args) -> (rc, stdout)` shape as
    `systemctl_user`, resolved from this module at call time so a node can monkeypatch the
    module attribute instead of passing a fake — because the thing on the other side is this
    box's live user manager, which no test may mutate. A node hands it a canned `list-units`
    answer containing ceiling scopes plus the hand-made neighbours that must survive, and
    asserts exactly which names reached a `reset-failed` command line and in how many batches.

    The `list-units` flags are load-bearing: `--plain` because without it every row is prefixed
    by a bullet (U+25CF) and column 0 is that bullet, making the difference between parsing
    unit names and parsing punctuation; `--no-legend` because the header row and the trailing
    count are not units.

    Dry run reads, counts, changes nothing, and says `to reset-failed` rather than
    `reset-failed`. Applied run issues `systemctl --user reset-failed <names>` in batches of
    `CEILING_UNIT_RESET_BATCH`. `reset-failed` is silent on success, so the exit code is the
    only verdict available: a batch that exits non-zero is counted in `residue_errors` and NOT
    in `residue_reset`, so the line never reports a clear systemd refused.

    The number this owes is a count of units whose failure record was cleared, not a claim
    about the box being clean: `reset-failed` forgets the failure record, and a unit still
    loaded in memory keeps whatever state it has. That is why the clause is a count and a
    `skipped` reason, and never the word `clean`.
    """
    out = {"residue_ran": True, "residue_matched": 0, "residue_reset": 0,
           "residue_batches": 0, "residue_errors": 0, "residue_other_failed": 0,
           "residue_would_reset": 0}
    if not CEILING_UNIT_RESET_ENABLED:
        out["residue_skipped"] = "disabled for this process"
        return out
    # Resolved here rather than as a default argument so a node that monkeypatches
    # `rs.systemctl_user` is patching the function this arm actually calls.
    call = runner or systemctl_user
    rc, raw = call(["list-units", "--all", "--failed", "--no-legend", "--plain"])
    if rc != 0:
        # `(-1, "")` and a non-zero exit both mean the manager would not say, which is NOT the
        # same box as one with nothing failed: reporting an unanswered question as `0` is the
        # false green a `degraded` box would read into a clean one. So the reason is carried.
        out["residue_skipped"] = f"systemctl list-units rc={rc}"
        return out
    names = unit_names(raw)
    ours = [n for n in names if is_ceiling_unit(n)]
    out["residue_matched"] = len(ours)
    out["residue_other_failed"] = len(names) - len(ours)
    if not ours:
        return out
    if not apply:
        out["residue_would_reset"] = len(ours)
        return out
    for i in range(0, len(ours), CEILING_UNIT_RESET_BATCH):
        batch = ours[i:i + CEILING_UNIT_RESET_BATCH]
        out["residue_batches"] += 1
        # `call`, never `runner`: the scheduled `--apply` tick is `main()`'s call and
        # passes no runner at all, so a reset loop aimed at `runner` raises
        # TypeError: NoneType is not callable on the live box — and because this arm's
        # clause is appended to store 29's line, the tick loses those plan-ledger lines
        # with it. Every test injected a runner, which is exactly why none of them saw it.
        code, _ = call(["reset-failed", *batch])
        if code == 0:
            out["residue_reset"] += len(batch)
        else:
            out["residue_errors"] += 1
    return out


def _ceiling_residue_clause(p: dict) -> str:
    """Store 29's residue clause, appended to that store's own line. "" when the arm did not run.

    It rides store 29's line instead of becoming line 36 for two reasons. The residue is the
    residue *of* that store — the scopes whose reports store 29 unlinks — and the row↔line
    agreement test (#3539/#3789) counts lines against the skill's rows, so a new line would
    make the single ceiling row wrong while a clause inside it is exactly what that row can
    describe. The wording names the verb `reset-failed` rather than paraphrasing it as
    "cleared", because a responder reading the line needs the string to look up in
    `systemctl(1)` — and carries the count of other failed units left alone, which is the
    evidence that the allow-list held.
    """
    if not p.get("residue_ran"):
        return ""
    if p.get("residue_skipped"):
        return f"; ceiling residue: skipped ({p['residue_skipped']})"
    stem = CEILING_UNIT_ALLOW_PREFIX.rstrip("-")
    if not p["residue_matched"]:
        # The one form that reads as a clean bill, so it is only ever printed when the manager
        # answered and named nothing of ours — distinct from the `skipped` form above, which is
        # what a box that could not say gets.
        return f"; ceiling residue: no failed {stem}*.scope units"
    if p["residue_would_reset"]:
        return (f"; ceiling residue: {p['residue_would_reset']} failed {stem}*.scope"
                f" to reset-failed, {p['residue_other_failed']} other failed unit(s) untouched")
    return (f"; ceiling residue: {p['residue_reset']} failed {stem}*.scope reset-failed in"
            f" {p['residue_batches']} batch(es), {p['residue_errors']} errors,"
            f" {p['residue_other_failed']} other failed unit(s) untouched")


# ── #4206: the fact write-gate's decision journal ───────────────────────────
# `agent_mcp/fact_write_gate.py::log_decision` appends one row per ASKED fact write,
# under no lock and with no retention of its own: the writer's last two statements are
# `FACT_WRITE_GATE_LOG.parent.mkdir(parents=True, exist_ok=True)` and
# `open(FACT_WRITE_GATE_LOG, "a")`, and
# `git grep -nE 'RETENTION|MAX_|unlink|truncate|rotate|prune|archive|gz' -- agent_mcp/fact_write_gate.py`
# exits 1. Nothing else bounded it either — `git grep -c fact-write-gate --` this file was
# 0 and `git log -S'fact-write-gate' --` it has never named it — and it does not ride into
# the daily backup, which tars named files only (`scripts/backup/backup-graph.sh:22-25`:
# `vault-derived/facts`, a `kg.sqlite` snapshot, `memory-graph`). So it reached
# 86,197,460 bytes / 86,706 rows over 52 dated days (2026-09-26 to 2026-11-17T05:26Z,
# #4206's triage measure), 1,657,643 B a day on average by its own rows and 884,542 B/day
# across the last seven. This is store 14's provenance journal (#2225), store 15's turn
# rows (#2273) and store 26's denials (#3789) a fourth time: a store missing from this
# table is a store nothing bounds, whatever its size on the day somebody noticed.
#
# The path is joined from `DATA_ROOT` like every other store here, and NOT read off
# `app.paths.FACT_WRITE_GATE_LOG`, for the two standing reasons: `app.paths` is not
# importable when cron, task #79 or an `sh -c` child runs this file without the project
# venv (the `app.data_root` import at the top of this file exists for that), and a constant
# that only names the live root cannot be redirected into a fixture (#1010 — that is how a
# test about deleting a 2.7 MB tree deleted the tree instead). The test file pins agreement
# with `app/paths.py:334`'s `VAULT_KG_DB.parent / "fact-write-gate.jsonl"` by the RELATIVE
# join, never the absolute.
FACT_WRITE_GATE_RELATIVE = "_pipeline/vault-derived/fact-write-gate.jsonl"
FACT_WRITE_GATE_JOURNAL = DATA_ROOT / FACT_WRITE_GATE_RELATIVE

#: Archive a write-gate row once its OWN `ts` is older than this — never the file mtime,
#: which on an append-only journal is the newest write, so an mtime window keeps every row
#: and prints a clean sweep (store 13's argument, verbatim).
#:
#: THE FLOOR ON THIS CONSTANT IS NOT THE HOUSE STYLE, IT IS A NUMBER IN config.yaml.
#: `tests/test_fact_write_gate.py::test_the_quoted_supersede_count_is_at_most_what_the_live_log_holds`
#: reads the PRODUCTION journal whole and asserts that the figure `config.yaml`'s
#: `write_gate:` comment pins (402 `'"verdict": "update"'` rows as of 2026-10-08) is at most
#: what the live file still holds. Measured 2026-11-17 on that file: 2,079 update rows in
#: all, and 155 / 252 / 430 / 684 / 1,019 of them inside a 7 / 10 / 14 / 21 / 30-day window.
#: So a fold survives only at 14 days or wider (430 against the 402 the prose pins), and at
#: 30 days the live journal keeps 1,019 — 2.5x the pin, room for a quiet fortnight of asked
#: writes before that node has to be re-measured. 30 is also the house window (stores 13,
#: 14, 26 and 29 all use it) and it is wider than every window anyone runs over this
#: journal: the two committed measurements draw labelled samples (400 writes, 60 rows) and
#: take no calendar span at all. A fold that moved rows a reader is about to count would
#: silently zero the store it exists to bound — #2225's rule, and why this paragraph is here
#: rather than a bare `= 30`.
#:
#: Those figures are why 30 was chosen; they are no longer what holds the floor. A calendar
#: window keeps the pin only while recent update rows outnumber it, so the fold now holds it
#: itself: `FACT_WRITE_GATE_PIN_CONFIG` / `FACT_WRITE_GATE_PIN_MARGIN` below parse the pin out
#: of `config.yaml` on every run and keep that many update rows live whatever their age.
#:
#: There is deliberately NO byte backstop beside this window, unlike store 26. At the
#: measured 884,542 B/day the post-fold steady state is ~26 MB live, and any ceiling under
#: that starts cutting into the update-row count above, so a size rail here would break the
#: very node the window exists to keep green. The live journal therefore stays over the
#: 1,048,576-byte witness ceiling after a fold, and the sanctioned way to read it stays the
#: committed extract at `backlog/data/fact-write-gate.jsonl` (#2167), exactly as before.
FACT_WRITE_GATE_ARCHIVE_AGE_DAYS = 30

#: Each month's file is named by the UTC month of the ROW's own stamp, never the month the
#: sweep ran, so "open September's archive" keeps its meaning. The prefix is cut out of the
#: glob rather than written twice, so the name the fold writes and the name the tally reads
#: cannot drift apart (#2225).
FACT_WRITE_GATE_ARCHIVE_PREFIX = "fact-write-gate-archive-"

#: The write-gate verdict the one prose figure cites, spelled exactly as the journal spells
#: it. `tests/test_fact_write_gate.py::
#: test_the_quoted_supersede_count_is_at_most_what_the_live_log_holds` counts this substring in
#: the PRODUCTION journal and asserts the pinned 402 fits inside it, so it is the count a fold
#: of this store moves — named as a constant here so the window's floor is ONE measurement both
#: files read, not two string literals that drift apart (#2225).
FACT_WRITE_GATE_UPDATE_VERDICT = '"verdict": "update"'

#: The floor under the window, DERIVED and STRUCTURAL rather than restated (#4206 clause 5).
#: The window above keeps the pinned count only while recent update rows outnumber it — a
#: calendar race that a quiet month, or a prose bump of the pin, would lose on an unrelated
#: day. So the fold itself holds it: it parses the pinned count out of `config.yaml`'s
#: `write_gate:` comment AT RUN TIME (the same sentence
#: `tests/test_fact_write_gate.py::_pinned_citation` reads, never a copy of its number) and
#: keeps the newest `pin + FACT_WRITE_GATE_PIN_MARGIN` update-verdict rows live whatever their
#: age, exactly as store 19 and store 26 keep the newest row. The config is the checkout's own
#: (`_TREE`), which is code and not data, so it needs no `app.paths` and resolves under cron.
FACT_WRITE_GATE_PIN_CONFIG = _TREE / "config.yaml"

#: Update rows held over the parsed pin. The pin is hand-edited prose: a reader who re-measures
#: and bumps it must find the rows still live, so the fold keeps this many more than the figure
#: it read. 100 rows is ~25% of the 402 pinned when this was written, and costs ~100 KB live.
FACT_WRITE_GATE_PIN_MARGIN = 100


def _fact_write_gate_pinned_count(config: Path | None = None) -> int | None:
    """The `"verdict": "update"` count `config.yaml`'s `write_gate:` comment pins, or None.

    The comment block directly above the `  write_gate:` key is folded (comment markers off,
    wrapped lines joined) and searched for `<N> `"verdict": "update"` rows in `<journal>` as
    of <date>` — the sentence the test file's `_pinned_citation` grades. None when the file,
    the key or the sentence is missing: the caller then holds EVERY update row, because a
    floor it cannot read is not a floor of zero.
    """
    try:
        lines = Path(config if config is not None else FACT_WRITE_GATE_PIN_CONFIG
                     ).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    try:
        at = next(i for i, line in enumerate(lines) if line == "  write_gate:")
    except StopIteration:
        return None
    start = at
    while start and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    folded = " ".join(part for part in (ln.strip()[1:].strip() for ln in lines[start:at])
                      if part)
    found = re.search(r"(\d[\d,]*)\s+" + re.escape(f"`{FACT_WRITE_GATE_UPDATE_VERDICT}`")
                      + r" rows in `" + re.escape(FACT_WRITE_GATE_RELATIVE)
                      + r"` as of \d{4}-\d{2}-\d{2}", folded)
    return int(found.group(1).replace(",", "")) if found else None


def _fact_write_gate_seconds(line: bytes) -> float | None:
    """Seconds for a write-gate row's own `ts`, or None when it has no readable one.

    `log_decision` stamps `ts` with `datetime.now(timezone.utc).isoformat()` — the
    microsecond form `_iso_seconds` parses, with the `Z` spelling it also tolerates kept
    available for anything hand-written — and the parse goes through that one helper rather
    than a second one written here. A row that is not JSON, or carries no `ts`, or an
    unparseable one, is NEVER an archive candidate: it stays in the live file and is counted
    undated, which is the rule that keeps #1975's `promotions-archive-None.jsonl.gz` — rows
    filed under the literal string `None` because the month key came off a stamp the row did
    not have — from ever being written again here.
    """
    try:
        row = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(row, dict):
        return None
    return _iso_seconds(row.get("ts"))


def _fact_write_gate_archive_tally(journal: Path) -> tuple[int, int]:
    """(files, bytes) of the month archives sitting beside `journal`.

    Counted from the directory and not from what this run wrote, store 26's reason: the
    fold must not move unbounded growth one file over, and the only way an operator can see
    that is a number which includes the gzips this run did not touch. Symlinks are neither
    followed nor counted.
    """
    files = 0
    total = 0
    try:
        candidates = sorted(journal.parent.glob(
            f"{FACT_WRITE_GATE_ARCHIVE_PREFIX}*.jsonl.gz"))
    except OSError:
        return 0, 0
    for path in candidates:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            files += 1
            total += path.stat().st_size
        except OSError:
            continue
    return files, total


def sweep_fact_write_gate(apply, now, *, journal=None, on_attempt=None,
                          pin_config=None) -> dict:
    """Fold write-gate rows older than FACT_WRITE_GATE_ARCHIVE_AGE_DAYS into month gzips.

    #4206, and store 26's shape rather than a new one. One row per ASKED fact write is
    appended by `log_decision` and nothing has ever removed one; this moves the rows whose
    own `ts` is older than the window into `fact-write-gate-archive-<YYYYMM>.jsonl.gz`,
    bucketed by the UTC month of that stamp, and leaves every other byte where it is.

    ARCHIVE ONLY, store 13's order: every candidate is appended to its month's gzip BEFORE
    the live file is rewritten, and the live journal is never unlinked — `os.replace` over
    it, so a fold cannot lose a row on the way. A fold of an absent journal reports
    `no journal yet` and touches nothing: the writer's `mkdir` owns the path, and a sweep
    that created the file would be producing evidence its own writer never wrote.

    Store 14's mechanism is reused rather than restated. `_archive_append` appends (a month
    bucket from an earlier run grows, and it skips lines the gzip already holds, because a
    rewrite that then refuses leaves every candidate in both places), and
    `_rewrite_live_ledger` renames the kept bytes over the journal only once it has stopped
    growing, with `noun="journal"` for the reason store 14 gives: `log_decision` holds no
    lock across its `open("a")`, so the graft-and-retry is what keeps a decision appended
    while the archives were being built from being renamed out of existence (#1975/#2251's
    race, one implementation). `on_attempt` is that graft hook, passed straight through for
    the test that proves it; production never passes it.

    Two rules are this store's own, both inherited. A row with no parseable `ts` is kept and
    counted apart — age cannot be read off it and the file mtime is no substitute. And the
    row with the NEWEST parseable stamp is never archived however old it is (store 19's
    rule, and store 26's): a window measured against `now` which excludes the newest row
    excludes the ENTIRE file, so on a box whose gate has not been asked in months folding it
    would empty the journal and destroy the one row that says the capability is wired up at
    all. Keeping it costs one row.

    And the update-verdict floor (#4206 clause 5): the newest `pin + FACT_WRITE_GATE_PIN_MARGIN`
    rows carrying `FACT_WRITE_GATE_UPDATE_VERDICT` stay live whatever their age, the pin parsed
    from `pin_config` (default `FACT_WRITE_GATE_PIN_CONFIG`) on every run; an unreadable pin
    holds every update row. `held_for_pin` counts the aged rows that floor kept back.
    """
    journal = Path(journal) if journal is not None else FACT_WRITE_GATE_JOURNAL
    out = {"apply": apply, "present": False, "before": 0, "after": 0, "bytes": 0,
           "moved": 0, "archived": 0, "rows": 0, "undated": 0, "kept_newest": 0,
           "archive_files": 0, "archive_bytes": 0, "refused": None,
           "pin": None, "update_floor": None, "kept_update": 0, "held_for_pin": 0}

    def with_archives(res: dict) -> dict:
        # Taken on EVERY return, including the absent-journal one, store 26's reason: the
        # number an operator reads to decide whether the fold is working is the archive
        # total, which is the gzips that EXIST and not the ones written since they looked.
        res["archive_files"], res["archive_bytes"] = _fact_write_gate_archive_tally(journal)
        return res

    try:
        raw = journal.read_bytes()
    except OSError:
        return with_archives(out)          # absent journal: a gate that has never been asked
    out["present"] = True
    out["before"] = out["after"] = len(raw)
    # Newlines, not `len(lines)`: the count the line reports has to be the count `wc -l`
    # answers on this file, which is how a reader checks a fold against the store (#4189's
    # reasoning, and the reason `splitlines(keepends=True)` below keeps every byte).
    out["rows"] = raw.count(b"\n")

    lines = raw.splitlines(keepends=True)
    stamps: list[float | None] = []
    newest_at: float | None = None
    newest_index = -1
    for index, line in enumerate(lines):
        seconds = _fact_write_gate_seconds(line)
        stamps.append(seconds)
        if seconds is None:
            out["undated"] += 1
        # `>=`, not `>`: on a tie the LATER line is the later append of an append-only file,
        # and that is the newest row in the sense a reader means.
        elif newest_at is None or seconds >= newest_at:
            newest_at, newest_index = seconds, index

    kept_idx: list[int] = []
    aged_idx: list[int] = []
    for index, line in enumerate(lines):
        seconds = stamps[index]
        if seconds is None:
            kept_idx.append(index)                    # undated: stays, counted apart
            continue
        if index == newest_index:
            out["kept_newest"] = 1
            kept_idx.append(index)                    # never archived, however old
            continue
        if now - seconds <= FACT_WRITE_GATE_ARCHIVE_AGE_DAYS * 86400:
            kept_idx.append(index)                    # inside the window
            continue
        aged_idx.append(index)

    # The update-verdict floor: hold back the NEWEST aged update rows until the live file
    # keeps `pin + margin` of them. Newest first by the row's own stamp, later line on a tie,
    # so what stays is the recent end of the evidence a re-measure of the pin would count.
    marker = FACT_WRITE_GATE_UPDATE_VERDICT.encode("utf-8")
    pin = _fact_write_gate_pinned_count(pin_config)
    out["pin"] = pin
    floor = None if pin is None else pin + FACT_WRITE_GATE_PIN_MARGIN
    out["update_floor"] = floor
    kept_update = sum(1 for i in kept_idx if marker in lines[i])
    held: set[int] = set()
    for index in sorted((i for i in aged_idx if marker in lines[i]),
                        key=lambda i: (stamps[i], i), reverse=True):
        if floor is not None and kept_update >= floor:
            break
        held.add(index)
        kept_update += 1
    out["kept_update"] = kept_update
    out["held_for_pin"] = len(held)
    kept_idx = sorted(kept_idx + list(held))

    buckets: dict[str, list[bytes]] = {}
    for index in aged_idx:
        if index in held:
            continue
        buckets.setdefault(time.strftime("%Y%m", time.gmtime(stamps[index])),
                           []).append(lines[index])

    out.update({"moved": sum(len(rows) for rows in buckets.values()),
                "bytes": sum(len(ln) for rows in buckets.values() for ln in rows)})
    if not buckets or not apply:
        return with_archives(out)

    # Archives FIRST, live file second — the order that makes loss impossible.
    try:
        for month in sorted(buckets):
            _archive_append(journal.parent
                            / f"{FACT_WRITE_GATE_ARCHIVE_PREFIX}{month}.jsonl.gz",
                            buckets[month])
    except OSError as exc:
        out["refused"] = (f"archive append failed ({type(exc).__name__}: {exc}); "
                          f"live journal intact")
        return with_archives(out)

    # The kept bytes are the original byte strings re-emitted, never a `json.dumps` of the
    # parsed row — which would rewrite key order and separators and turn a fold into a
    # rewrite of every line the store kept. `len(raw)`, the snapshot's OWN end, is handed to
    # the helper rather than a size re-read after that gzip loop: a re-read moves the
    # graft's baseline past any row `log_decision` landed while the archives were being
    # built, and that row would sit in neither the body nor the grafted tail while
    # `os.replace` renamed the file over it (#2251's off-by-one, named in the helper).
    kept = [lines[i] for i in kept_idx]
    settled, refusal = _rewrite_live_ledger(journal, b"".join(kept), len(raw),
                                            on_attempt=on_attempt, noun="journal")
    if not settled:
        out["refused"] = refusal
        return with_archives(out)
    out["after"] = len(journal.read_bytes()) if journal.is_file() else 0
    out["archived"] = out["moved"]
    return with_archives(out)


def _fact_write_gate_line(p: dict) -> str:
    """The report line for store 30, in store 14's shape: the count in the field before the
    parenthesis, then `(X -> Y bytes live, Z B out)`, the `no journal yet` branch for an
    absent store, and the month archives named on every branch — the bytes a fold moved AND
    the ones already parked beside the store, because an archive-only store's only promise
    is that the rows went somewhere readable."""
    label = f"  fact-write-gate rows >{FACT_WRITE_GATE_ARCHIVE_AGE_DAYS}d"
    arch = (f" [{p['archive_files']} month archive(s), {p['archive_bytes']} B archived]"
            if p["archive_files"] else " [no month archive yet]")
    tail = (f" — {p['undated']} undated row(s) kept (no parseable `ts`)"
            if p["undated"] else "")
    if p.get("present") and p.get("pin") is None:
        tail += " — write_gate pin unreadable in config.yaml: every update row held"
    elif p.get("held_for_pin"):
        tail += (f" — {p['held_for_pin']} aged update row(s) held for the write_gate pin "
                 f"(floor {p['update_floor']} = {p['pin']} + {FACT_WRITE_GATE_PIN_MARGIN})")
    if not p["present"]:
        return f"{label}: no journal yet — nothing to bound{arch}"
    if p["refused"]:
        return (f"{label}: REFUSED ({p['refused']}) — live journal intact, "
                f"{p['archived']} row(s) already archived{arch}")
    verb = "archived" if p["apply"] else "would archive"
    if p["moved"] == 0:
        return f"{label}: 0 {verb} ({p['before']} bytes live){tail}{arch}"
    if not p["apply"]:
        return (f"{label}: {p['moved']} {verb} ({p['before']} bytes live, "
                f"{p['bytes']} B of it){tail}{arch}")
    return (f"{label}: {p['moved']} {verb} ({p['before']} -> {p['after']} bytes live, "
            f"{p['bytes']} B out){tail}{arch}")


# Store 32: <DATA_ROOT>/tmp/ entries, plus three HELD top-level scratch names (#4427).
#
# Every other store in this file is rooted somewhere BELOW a named sub-store of the data
# root (`_pipeline/tmp`, `session-cwd/`, `vault-derived/`) or outside it (`/tmp`). This one
# sits one level from the data root itself, which is why its first rule is about the
# root: THE DATA ROOT IS NEVER A CANDIDATE, and neither is any top-level name in it. Only
# the ENTRIES of `<DATA_ROOT>/tmp/` are walked, and the walk refuses outright unless that
# directory is a direct, non-symlinked child of the data root — so no constant edit, no
# empty name and no `.` can turn this arm into a sweep of the root. That is defence in
# depth for a new deleter, not a repair of the 2026-11-19 trip: no store in this file was
# rooted at `<DATA_ROOT>` or `<DATA_ROOT>/tmp` when the guardian saw `tmp` (77 files)
# vanish, and the writer of that residue is unmeasured (#4427's triage).
#
# `<DATA_ROOT>/tmp/` was ABSENT when the item was triaged (2026-11-20):
# `tests/conftest.py::_test_scratch_dir` has refused a TMPDIR under the live root since
# 19717ab3 (2026-11-17), and nothing in the tree names the path as a write target. It was
# re-created anyway by 2026-11-26 — three backlog-keyed files an action turn wrote by hand
# (`4532-msg.txt`, `4532-msg2.txt`, `section-1707.md`, 2026-11-23..25) — which is the
# re-created root this bound exists for. An absent root is reported as absent and never
# created (#2354).
#
# THE THREE HELD NAMES ARE A STANDING RULING, NOT A PENDING INVESTIGATION. `_scratch`,
# `scratch` and `_tmp_reviewprobe` are backlog-keyed action-turn scratch whose writers are
# readable from their own names (`_scratch/2878-redcheck`, `scratch/probe_1149_post.py`,
# `_tmp_reviewprobe/test_probe_2552.py`). Ruled 2026-11-26 on #4427 (the sweep coordinator,
# under Alan's delegation): they are REPORT-ONLY PERMANENTLY — counted and dated on every
# run, never collected by this sweep under any mode or age. A future arm that wants to
# collect one of them needs a new ruling, not a finding. The further top-level names the
# triage listed (`recovered`, `ww_diag`, `egress-arms`, `quarantine`, `tmp-owed`,
# `ksweep-*`, `3907-*`) were ruled OUT of this store's scope the same day and are not named
# here at all.
# ---------------------------------------------------------------------------

#: The data root as THIS store reads it. Equal to `DATA_ROOT`, and a constant of its own
#: only so the test fixture can aim the arm at a seeded tree: the root is the parent of the
#: store, never a candidate, and `sweep_data_root_tmp` refuses to walk unless its tmp
#: directory is a direct child of exactly this path.
DATA_ROOT_TMP_PARENT = DATA_ROOT

#: The one child of the data root whose ENTRIES this store may collect.
DATA_ROOT_TMP_NAME = "tmp"

#: An entry of `<DATA_ROOT>/tmp/` is collected once its NEWEST mtime — the entry's own
#: lstat mtime for a file, the newest lstat mtime anywhere in the tree for a directory — is
#: at least this many hours old. 24 h, because the root is a TMPDIR stand-in: nothing a
#: process puts in a TMPDIR is owed past the day it was written, and a directory a writer
#: is still filling carries a fresh mtime somewhere inside it, which is why the age is the
#: tree's newest rather than the top directory's own (a deep write never touches that).
DATA_ROOT_TMP_MAX_AGE_HOURS = 24

#: REPORT-ONLY, PERMANENTLY (standing ruling 2026-11-26, #4427 — see the block above).
#: Each gets a segment on this store's report line every run: its file count and oldest
#: mtime, or `absent`. Nothing under any of them is ever removed, in either mode.
DATA_ROOT_HELD_NAMES = ("_scratch", "scratch", "_tmp_reviewprobe")


def _tree_newest_and_bytes(path: Path) -> tuple[float, int, int]:
    """(newest lstat mtime, total lstat bytes, non-directory entries) of one entry, never
    following a symlink.

    A file answers for itself. A directory answers for everything under it, walked with
    `os.walk(followlinks=False)` and measured with `lstat`, so a symlink inside a tree is
    one small inode here and its target is neither read nor counted — the same object
    `shutil.rmtree` will remove, which unlinks a link and never descends through it.
    """
    st = path.lstat()
    newest, total, files = st.st_mtime, 0, 0
    if not path.is_dir() or path.is_symlink():
        return newest, st.st_size, 1
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for names, is_file in ((dirnames, False), (filenames, True)):
            for name in names:
                try:
                    sub = os.lstat(os.path.join(dirpath, name))
                except OSError:
                    continue
                newest = max(newest, sub.st_mtime)
                if is_file:
                    total += sub.st_size
                    files += 1
    return newest, total, files


def _held_name_census(path: Path) -> dict:
    """What one held name holds, read-only: `absent`, a symlink (never followed), or its
    file count and oldest file mtime. Nothing here opens a file or changes a byte."""
    try:
        st = path.lstat()
    except OSError:
        return {"name": path.name, "state": "absent"}
    if path.is_symlink():
        return {"name": path.name, "state": "symlink"}
    if not path.is_dir():
        return {"name": path.name, "state": "present", "files": 1, "oldest": st.st_mtime}
    files, oldest = 0, None
    for dirpath, _dirs, filenames in os.walk(path, followlinks=False):
        for name in filenames:
            try:
                mtime = os.lstat(os.path.join(dirpath, name)).st_mtime
            except OSError:
                continue
            files += 1
            oldest = mtime if oldest is None else min(oldest, mtime)
    return {"name": path.name, "state": "present", "files": files, "oldest": oldest}


def sweep_data_root_tmp(apply: bool, now: float, *, parent: "Path | None" = None,
                        max_age_hours: "int | None" = None) -> dict:
    """Bound `<DATA_ROOT>/tmp/`'s entries and report the three held names (#4427).

    A candidate is a direct entry of the tmp root — file or directory — that is owned by
    the uid running this sweep, is not a symlink, and whose newest mtime is at least
    `max_age_hours` old — except that the newest file-bearing aged entry is held whenever
    taking it would leave the root with no file at all (the guardian's emptied-folder
    trip; see the comment in the body). A symlink is held and counted, never followed and
    never removed;
    an entry owned by another uid is neither counted nor touched. A dry run unlinks nothing:
    `apply` is the only route to `shutil.rmtree` / `unlink`.

    The data root is never a candidate and no top-level data-root name is ever unlinked:
    the walk runs only when the tmp root is a direct child of `parent` that is a real
    directory, so a tmp name of `""` or `"."`, or a tmp root that is a symlink to
    somewhere else, is refused and reported, and the arm then touches nothing. An absent
    tmp root is reported and never created.
    """
    parent = Path(parent) if parent is not None else DATA_ROOT_TMP_PARENT
    hours = DATA_ROOT_TMP_MAX_AGE_HOURS if max_age_hours is None else int(max_age_hours)
    root = parent / DATA_ROOT_TMP_NAME
    out = {"apply": bool(apply), "root": root, "state": "present", "horizon_hours": hours,
           "entries": 0, "held_fresh": 0, "held_link": 0, "held_last": 0, "stale": 0,
           "removed": 0,
           "refused": 0, "bytes": 0, "freed": 0,
           "held": [_held_name_census(parent / name) for name in DATA_ROOT_HELD_NAMES]}
    if _abs_path(root).parent != _abs_path(parent) or root.name in ("", ".", ".."):
        out["state"] = "not-a-child"           # never walk the data root or above it
        return out
    if root.is_symlink():
        out["state"] = "symlink"               # held, never followed
        return out
    if not root.is_dir():
        out["state"] = "absent"                # reported, never created
        return out
    try:
        entries = list(root.iterdir())
    except OSError:
        out["state"] = "unreadable"
        return out
    uid = os.getuid()
    cutoff = now - hours * 3600
    stale: list[tuple[float, Path, int, int]] = []
    files_kept = 0
    for entry in sorted(entries):
        try:
            st = entry.lstat()
        except OSError:
            continue                            # vanished mid-walk
        if st.st_uid != uid:
            continue                            # not ours: not counted, never touched
        out["entries"] += 1
        if entry.is_symlink():
            out["held_link"] += 1               # never followed, never removed
            continue
        try:
            newest, size, files = _tree_newest_and_bytes(entry)
        except OSError:
            continue
        if newest > cutoff:
            out["held_fresh"] += 1
            files_kept += files
            continue
        stale.append((newest, entry, size, files))
    # NEVER EMPTY `tmp/` OF ITS FILES IN ONE RUN. The guardian's data-root tripwire
    # (`agent-services/guardian/vaultwatch.py::evaluate`, `TOPDIR_MIN_FILES` = 20) halts
    # promotions when a top-level folder it counted at 20+ files reads 0 — "emptied" — and
    # its 24 h lifetime excuse cannot cover a folder whose entries this arm only takes
    # once they are 24 h old. That is the 2026-11-19 `tmp (77 files) vanished` halt in the
    # one shape this store could produce, so when every file under the root is in an aged
    # entry the NEWEST file-bearing aged entry is held for the next run. Only the symlinks
    # and other uids' entries are left out of `files_kept`: holding one entry too many is
    # the cheap side of the error.
    if stale and files_kept == 0:
        bearing = [row for row in stale if row[3] > 0]
        if bearing:
            last = max(bearing, key=lambda row: row[0])
            stale.remove(last)
            out["held_last"] += 1
    for _newest, entry, size, _files in stale:
        out["stale"] += 1
        out["bytes"] += size
        if not apply:
            continue
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        except OSError as exc:
            out["refused"] += 1
            print(f"  ! skip {entry.name}: {exc}", file=sys.stderr)
            continue
        out["removed"] += 1
        out["freed"] += size
    return out


def _data_root_tmp_line(p: dict) -> str:
    """One report line, word-identical in dry run and apply except the verb.

    The tmp root's census and its bytes first, then one segment per held name — so the
    three report-only names are on every run's report without each costing a store line of
    its own (every indented line `main()` prints is a store, and these three are one
    ruling's subject, not three stores).
    """
    label = f"  data-root tmp ({DATA_ROOT_TMP_NAME}/ entries >{p['horizon_hours']}h)"
    state = p["state"]
    if state == "absent":
        head = f"no {DATA_ROOT_TMP_NAME}/ root (absent, never created here)"
    elif state == "symlink":
        head = f"{DATA_ROOT_TMP_NAME}/ is a symlink — held, never followed"
    elif state == "not-a-child":
        head = "REFUSED: the tmp root is not a direct child of the data root"
    elif state == "unreadable":
        head = f"{DATA_ROOT_TMP_NAME}/ unreadable, left alone"
    else:
        head = (f"of {p['entries']} uid-owned entr(ies), "
                f"{p['held_fresh']} held <{p['horizon_hours']}h")
        if p["held_link"]:
            head += f", {p['held_link']} symlink(s) held (never followed)"
        if p["held_last"]:
            head += ", 1 aged entry held so tmp/ is never emptied"
    n = p["removed"] if p["apply"] else p["stale"]
    verb = "deleted" if p["apply"] else "would delete"
    unit = "freed" if p["apply"] else "candidate"
    size = p["freed"] if p["apply"] else p["bytes"]
    tail = f" ({p['refused']} would not remove, left in place)" if p["refused"] else ""
    held = []
    for h in p["held"]:
        if h["state"] == "absent":
            held.append(f"{h['name']} absent")
        elif h["state"] == "symlink":
            held.append(f"{h['name']} symlink (never followed)")
        else:
            oldest = ("-" if h["oldest"] is None else datetime.fromtimestamp(
                h["oldest"], timezone.utc).strftime("%Y-%m-%d"))
            held.append(f"{h['name']} {h['files']:,} file(s) oldest {oldest}")
    return (f"{label}: {head} — {n} {verb}, {size / 1024:.0f} KiB {unit}{tail}; "
            f"held, never collected: {', '.join(held)}")


# ---------------------------------------------------------------------------
# Store 33 (#4674): the data pipeline's Step 1 run logs.
#
# `skills/autonomy-data-pipeline/step1-fact-extraction.md` opens one log per extraction run
# and its post-flight hands that path to `data_pipeline_watermark.py --last-log`, so
# `autonomy-watermarks.json` has always carried a durable citation of a file nothing retired:
# the store lived in the flat `_pipeline/` root and no arm of this file globbed it (`git grep
# -n 'data-pipeline-run' -- '*.py'` over the tree returned one hit, a `/tmp` fixture string in
# `tests/test_data_pipeline_watermark.py`, and `git log -S'run-logs' --all` was empty). That is
# the shape "a store with no bound is a store nothing retires" takes in practice — 22 files
# and 706,949 bytes measured 2026-11-28, one writer, no pruner, and a pointer that outlives
# every byte it names.
#
# WHAT BOUNDS THIS STORE IS THE NEWEST-KEEP, NOT THE AGE, and the line prints both. Step 1
# lands about 5 times a day (5 files on 2026-11-25, 5 on 11-26, 6 on 11-27, median ~32 KB per
# run), so a 30-day window on its own reaches ~150 files and the keep of 14 bites ten times
# sooner; a reader who saw only `>30d` in the label would conclude the horizon is doing the
# work and would be wrong. The horizon is there for the case the keep cannot cover — a store
# that has stopped being written and would otherwise sit at 14 files forever — and for the
# operator who needs to know which knob they are turning.
# ---------------------------------------------------------------------------

#: Where the Step 1 launch block of the data-pipeline skill opens its log (#4674). The skill
#: mkdir's it; this arm never does.
PIPELINE_RUN_LOGS_DIR = DATA_ROOT / "_pipeline" / "run-logs"
#: The name rule the launch block assigns and the skill's collision regex matches:
#: `data-pipeline-run-<%Y%m%d-%H%M%S%N>.txt`. A prefix glob, because the timestamp is the name.
PIPELINE_RUN_LOG_GLOB = "data-pipeline-run-*"
#: The uniform file horizon every other delete store here takes.
PIPELINE_RUN_LOG_MAX_AGE_DAYS = 30
#: Held whatever their age. This is the binding arm at ~5 runs/day — see the block above.
PIPELINE_RUN_LOG_KEEP_NEWEST = 14
#: The watermark whose `data_pipeline.last_log` names the log post-flight reads back, and the
#: only external pointer any store in this file defers to (#4674).
AUTONOMY_WATERMARKS_PATH = DATA_ROOT / "_pipeline" / "autonomy-watermarks.json"


def _watermarked_last_log(path: Path) -> "str | None":
    """What `data_pipeline.last_log` names in `path`, or None when it names nothing.

    None covers four different states — no file, unreadable bytes, no `data_pipeline` block, an
    empty or non-string `last_log` — and the caller reports which of the first two it saw
    without pretending to distinguish the last two: a pointer that says nothing holds nothing,
    and the arm then behaves as it would on a box that has never run the pipeline. An
    unreadable watermark NEVER ages the store differently: an unparseable pointer is the same
    absence for a delete decision, and retaining everything because one JSON line went bad
    would convert a bad write into the unbounded store this arm exists to close.
    """
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    block = doc.get("data_pipeline") if isinstance(doc, dict) else None
    last = block.get("last_log") if isinstance(block, dict) else None
    if isinstance(last, str) and last.strip():
        return last.strip()
    return None


def sweep_pipeline_run_logs(apply: bool, now: float, *, root: "Path | None" = None,
                            max_age_days: "int | None" = None,
                            keep_newest: "int | None" = None,
                            watermarks: "Path | None" = None) -> dict:
    """Bound `run-logs/data-pipeline-run-*` (#4674): 30 days, newest 14 always, pointer held.

    A candidate is a regular file directly in `root` whose name matches `PIPELINE_RUN_LOG_GLOB`.
    Three keeps, applied in this order and each counted apart on the line:

    1. **The watermark pointer, at any age.** One path — `data_pipeline.last_log` in
       `autonomy-watermarks.json` — is never deleted, because post-flight passes it to
       `data_pipeline_watermark.py --last_log` and the next reader of the watermark would
       otherwise be citing a path this sweep unlinked. It is held BEFORE the ranking below, so
       it does not consume one of the 14 slots: the bound is "the newest 14, plus whatever the
       pointer names", never "14 including it".
    2. **The newest `keep_newest` files by their own mtime**, whatever their age. This is what
       makes the store bounded at the ~5-runs-a-day it lands at.
    3. Anything still inside the 30-day horizon.

    What is left is deleted, and only under `--apply`. Age is the file's OWN mtime — the
    instant the extractor last wrote that log, the only age a whole-file delete here has. A
    symlink matching the name rule is counted and never followed (store 7's rule); a directory
    or other non-file matching it is left alone, since the name rule is a file rule and this
    arm unlinks files only. An absent `run-logs/` prints its line and is never created: the
    skill's launch block owns that `mkdir`, exactly as store 29's writer owns its report dir and
    store 31's owns its root.
    """
    root = Path(root) if root is not None else PIPELINE_RUN_LOGS_DIR
    wm = Path(watermarks) if watermarks is not None else AUTONOMY_WATERMARKS_PATH
    days = PIPELINE_RUN_LOG_MAX_AGE_DAYS if max_age_days is None else int(max_age_days)
    keep = PIPELINE_RUN_LOG_KEEP_NEWEST if keep_newest is None else int(keep_newest)
    out = {"apply": bool(apply), "root": root, "watermarks": wm, "state": "present",
           "horizon_days": days, "keep_newest": keep,
           "files": 0, "held_link": 0, "kept_newest": 0, "held_fresh": 0, "held_pointer": 0,
           "pointer": "no watermark file", "pointer_name": "",
           "stale": 0, "removed": 0, "refused": 0, "bytes": 0, "freed": 0}
    if root.is_symlink():
        out["state"] = "symlink"                # held, never followed
        return out
    if not root.is_dir():
        out["state"] = "absent"                 # reported, never created
        return out
    try:
        matches = sorted(root.glob(PIPELINE_RUN_LOG_GLOB))
    except OSError:
        out["state"] = "unreadable"
        return out

    # The pointer, resolved once, before anything is ranked. `_abs_path` (abspath, never
    # resolve) is what this file uses for every containment decision, so the comparison here
    # cannot disagree with store 32's refusal for want of a symlink expansion.
    want: "Path | None" = None
    named = _watermarked_last_log(wm)
    if named is None:
        out["pointer"] = ("unreadable watermark file" if wm.exists()
                          else "no watermark file")
    else:
        want = _abs_path(Path(os.path.expanduser(named)))
        out["pointer_name"] = want.name
        out["pointer"] = ("holds nothing" if _abs_path(root) != want.parent
                          else "names a log no longer on disk")

    ranked: list[tuple[float, Path, int]] = []
    for entry in matches:
        try:
            st = entry.lstat()
        except OSError:
            continue                            # vanished mid-walk
        if entry.is_symlink():
            out["held_link"] += 1               # never followed, never removed
            continue
        if not entry.is_file():
            continue                            # the name rule is a file rule
        out["files"] += 1
        if _abs_path(entry) == want:
            out["held_pointer"] += 1
            out["pointer"] = "holds it"
            continue
        ranked.append((st.st_mtime, entry, st.st_size))

    ranked.sort(key=lambda row: row[0], reverse=True)
    cutoff = now - days * 86400
    stale: list[tuple[float, Path, int]] = []
    for rank, (mtime, entry, size) in enumerate(ranked):
        if rank < keep:
            out["kept_newest"] += 1
        elif mtime > cutoff:
            out["held_fresh"] += 1
        else:
            stale.append((mtime, entry, size))

    for _mtime, entry, size in stale:
        out["stale"] += 1
        out["bytes"] += size
        if not apply:
            continue
        try:
            entry.unlink()
        except OSError as exc:
            out["refused"] += 1
            print(f"  ! skip {entry.name}: {exc}", file=sys.stderr)
            continue
        out["removed"] += 1
        out["freed"] += size
    return out


def _pipeline_run_logs_line(p: dict) -> str:
    """One report line, word-identical in dry run and apply except the verb (#4674 clause 5).

    The pointer clause sits BEFORE the numbers and the line still ends `… KiB candidate` in dry
    run and `… KiB freed` under --apply: the two words are what this file's own report selector
    has recognised since #1861, and a line that ended in a new phrase would silently drop the
    store out of the census that guard reads. Both keeps print, and the pointer's state prints
    even when it binds nothing, because WHICH arm a box is in is not a fixed condition: the line
    says `holds it` while `data_pipeline.last_log` names a log inside `run-logs/`, and
    `holds nothing` while it names a path outside that root — the flat `_pipeline/` root the log
    lived in before #4674, which the pointer left behind when the skill's post-flight started
    handing each new log to `data_pipeline_watermark.py --last-log`. The pointer moves on every
    Step 1 run, so the printed state and never this paragraph is what says which arm obtained,
    and a line that said only `0 would delete` would read the same as a hold that fired.
    """
    label = f"  pipeline run logs (run-logs/{PIPELINE_RUN_LOG_GLOB} >{p['horizon_days']}d)"
    state = p["state"]
    if state == "absent":
        head = "no run-logs/ store (absent, never created here)"
    elif state == "symlink":
        head = "run-logs/ is a symlink — held, never followed"
    elif state == "unreadable":
        head = "run-logs/ unreadable, left alone"
    else:
        head = (f"of {p['files']} log file(s), {p['kept_newest']} held as the newest "
                f"{p['keep_newest']}, {p['held_fresh']} held <{p['horizon_days']}d")
        if p["held_link"]:
            head += f", {p['held_link']} symlink(s) held (never followed)"
    pointer = p["pointer"] if not p["pointer_name"] else f"{p['pointer']} ({p['pointer_name']})"
    n = p["removed"] if p["apply"] else p["stale"]
    verb = "deleted" if p["apply"] else "would delete"
    unit = "freed" if p["apply"] else "candidate"
    size = p["freed"] if p["apply"] else p["bytes"]
    tail = f" ({p['refused']} would not remove, left in place)" if p["refused"] else ""
    keep = "" if not p["held_pointer"] else f", {p['held_pointer']} held by the watermark"
    return (f"{label}: {head}; watermark pointer {pointer} — {n} {verb}, "
            f"{size / 1024:.0f} KiB {unit}{tail}{keep}")


# ---------------------------------------------------------------------------
# #4767: the two siblings store 31's glob comment used to name as matching nothing. Each
# gets its OWN root constant, for the reason recorded above `FACTS_SNAPSHOT_ROOT`: the test
# fixture registers a store in its tmp_path by CONSTANT NAME, so two globs sharing one
# constant cannot be aimed at different trees — and each gets its own report line, APPENDED
# after store 33's for the positional reason every store since #2862 records.
# ---------------------------------------------------------------------------

#: Store 34 (#4767): the swapped-out knowledge graph. `scripts/memory/kg_rebuild.py
#: cmd_swap` renames the pre-swap database aside as `kg-quarantine-<run tag>.sqlite` (its
#: own comment: "Swap in the rebuilt store, keeping the previous one quarantined"), and
#: SQLite leaves a `-wal` and a `-shm` beside it. Nothing in this file had ever deleted one.
#: The writer is ATTENDED and unscheduled — `rebuild-state.json` carries
#: `frozen_at: 2026-09-23T04:24:46Z` and no autonomy job or unit names `kg_rebuild` — which
#: is the reason to arm the glob before the next swap rather than after it: the 2026-09-23
#: swap dropped a 440 KB trio because the graph then held 30 entities and 705 facts, while
#: the live `kg.sqlite` measures 219,246,592 bytes at 2026-12-01, so the next swap leaves
#: roughly 220 MB in a name no pruner reached.
KG_QUARANTINE_ROOT = DATA_ROOT / "_pipeline" / "vault-derived"

#: The glob. Its prefix is the whole of the reason it cannot reach the live `kg.sqlite`
#: trio: no name the engine writes begins `kg-quarantine-`, and
#: `test_the_two_new_arms_never_reach_the_live_stores_beside_them` seeds the live trio,
#: `entity-vectors/`, `facts/`, a `facts-snapshot-*` dir and a `facts-quarantine-*` dir
#: beside old candidates of both new stores and reads the live BYTES back after an APPLY.
KG_QUARANTINE_GLOB = "kg-quarantine-*"

#: 30 days — the horizon every other delete store in this file takes, including store 18's
#: `facts-quarantine-*` two names away in the same root.
KG_QUARANTINE_MAX_AGE_DAYS = 30

#: Keep the newest ONE tag-dated quarantine database. The swap's purpose is to leave a
#: readable copy of the graph it replaced, so the newest is the only one with a reader: a
#: bad swap rolls back to it, and anything older is a second copy of a graph a third graph
#: has already superseded. One is also the smallest keep that still makes the conjunction
#: meaningful rather than decorative.
KG_QUARANTINE_KEEP = 1

#: The name rules, and the `-wal`/`-shm` suffix is IN the pattern rather than absent from
#: it: a sidecar is aged WITH its database and never on its own name. On this box
#: `kg-quarantine-20260923T070837Z.sqlite-shm` carries mtime 2026-11-16 — 55 days NEWER than
#: the database it belongs to, dated 2026-09-22 — so a rule that aged a sidecar separately,
#: or fell back to mtime anywhere, would either delete the pair in the wrong order or leave
#: an orphaned sidecar behind its database. The tag shape is `kg_rebuild`'s own
#: `_stamp()` — `%Y%m%dT%H%M%SZ` — and a name shaped like the tag but naming an impossible
#: date (`20261332T070837Z`) parses to nothing and is HELD.
KG_QUARANTINE_DB_RE = re.compile(r"^kg-quarantine-(\d{8}T\d{6}Z)\.sqlite$")
KG_QUARANTINE_SIDECAR_RE = re.compile(r"^kg-quarantine-(\d{8}T\d{6}Z)\.sqlite-(?:wal|shm)$")

#: A name that matches the glob and neither rule — `kg-quarantine-notes.sqlite`, a stray
#: directory — is HELD and counted apart, never deleted for resembling the store. The
#: suffix a sidecar carries, used to name the database it belongs to: SQLite spells both
#: `-wal` and `-shm` four characters long, so the owner is this name minus its last four.
KG_QUARANTINE_SIDECAR_SUFFIX_LEN = 4


def _name_tag_age_days(tag: str, fmt: str, now) -> "float | None":
    """The age in days a NAME tag names, or None when it names no UTC instant.

    The only way in is the name: mtime is never consulted, exactly as in store 18's
    `facts_quarantine_age` and store 31's `_facts_snapshot_age`, because a copied or touched
    tree carries a fresh mtime and an mtime fallback would let `touch` buy a stale directory
    forever. A tag whose digits are shaped right but name no calendar moment — `20261332` is
    month 13, day 32 — parses to nothing, which is the event that puts a name in the HELD
    column instead of the aged one. `now` takes a `datetime` or an epoch float, the same
    tolerance `_facts_snapshot_age` carries for the same reason: the call site has a
    `datetime` and the tests read better passing the instant.
    """
    try:
        stamp = datetime.strptime(tag, fmt).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    now_ts = now.timestamp() if isinstance(now, datetime) else float(now)
    return (now_ts - stamp.timestamp()) / 86_400.0


def sweep_kg_quarantine(apply: bool, now, *, root: "Path | None" = None,
                        max_age_days: "int | None" = None, keep: "int | None" = None,
                        quiet: bool = False) -> dict:
    """Bound the `kg-quarantine-*.sqlite` trios in the vault-derived root (#4767 clause 1).

    A database is a candidate only when BOTH arms hold: its name tag puts it past
    `KG_QUARANTINE_MAX_AGE_DAYS` AND it is outside the newest `KG_QUARANTINE_KEEP` tag-dated
    set. Age comes from the tag and never from mtime — the same rule store 18 and store 31
    run in this root, and the only one that survives a `cp` or a `touch`. The `-wal` and
    `-shm` files belong to their database's decision: they are removed in the same action,
    so no sidecar outlives its database, and a sidecar with no database beside it is HELD
    and counted apart rather than aged on its own name. A symlink is skipped and never
    followed; a name that matches neither rule is HELD. An absent root is reported absent
    and never created, and a dry run deletes nothing (#1415).
    """
    root = KG_QUARANTINE_ROOT if root is None else Path(root)
    days = KG_QUARANTINE_MAX_AGE_DAYS if max_age_days is None else int(max_age_days)
    keep = KG_QUARANTINE_KEEP if keep is None else int(keep)
    out = {"apply": bool(apply), "root": root, "present": False,
           "unreadable": False, "max_age_days": days, "keep": keep,
           "dbs": 0, "kept_newest": 0, "over_age": 0, "sidecars": 0, "removed": 0,
           "unparseable": 0, "other_name": 0, "orphan_sidecar": 0, "held_link": 0,
           "not_a_file": 0, "refused": 0, "bytes": 0, "freed": 0,
           "candidates": [], "held": []}
    try:
        out["present"] = root.is_dir() and not root.is_symlink()
    except OSError:
        out["present"] = False
    if not out["present"]:
        return out
    try:
        matches = sorted(root.glob(KG_QUARANTINE_GLOB), key=lambda p: p.name)
    except OSError:
        out["unreadable"] = True
        return out

    dbs: dict[str, dict] = {}
    held_dbs: set[str] = set()
    side_rows: list[tuple[str, Path, int]] = []
    for entry in matches:
        try:
            st = entry.lstat()
        except OSError:
            continue                            # vanished mid-walk
        if entry.is_symlink():
            out["held_link"] += 1               # never followed, never removed
            out["held"].append({"name": entry.name, "bytes": 0, "why": "symlink"})
            continue
        if not entry.is_file():
            out["not_a_file"] += 1
            out["held"].append({"name": entry.name, "bytes": 0, "why": "not a file"})
            continue
        m = KG_QUARANTINE_DB_RE.match(entry.name)
        if m:
            age = _name_tag_age_days(m.group(1), "%Y%m%dT%H%M%SZ", now)
            if age is None:
                # shaped like the tag, naming an impossible date: HELD, counted apart, and
                # its NAME remembered so a `-wal` beside it is held as half of a held pair
                # rather than as an orphan whose database has gone missing.
                out["unparseable"] += 1
                held_dbs.add(entry.name)
                out["held"].append({"name": entry.name, "bytes": st.st_size,
                                    "why": "unparseable tag"})
                continue
            out["dbs"] += 1
            dbs[entry.name] = {"path": entry, "bytes": st.st_size, "age": age,
                               "sidecars": [], "sidecar_bytes": 0}
            continue
        if entry.name.endswith(("-wal", "-shm")):
            out["sidecars"] += 1
            if KG_QUARANTINE_SIDECAR_RE.match(entry.name) is None:
                out["unparseable"] += 1
                out["held"].append({"name": entry.name, "bytes": st.st_size,
                                    "why": "unparseable tag"})
                continue
            # The sidecar carries NO age of its own: SQLite writes it beside a database
            # whose name dates it, so the owner is this name minus its four-character
            # suffix and the decision is that database's, never this name's.
            side_rows.append((entry.name[:-KG_QUARANTINE_SIDECAR_SUFFIX_LEN], entry,
                              st.st_size))
            continue
        out["other_name"] += 1                  # matches the glob, is not a quarantine db
        out["held"].append({"name": entry.name, "bytes": st.st_size, "why": "not a name rule"})

    for owner, path, size in side_rows:
        row = dbs.get(owner)
        if row is None and owner in held_dbs:
            # Its database is HERE, held because its tag names no instant. An undated PAIR is
            # held in the unparseable column rather than split across two: `…20261332T070837Z
            # .sqlite-wal` sitting in the orphan column would tell the reader its database was
            # deleted, when the truth is that nobody can date either half.
            out["unparseable"] += 1
            out["held"].append({"name": path.name, "bytes": size, "why": "unparseable tag"})
            continue
        if row is None:
            # Its database is gone or was never here: an orphan is HELD, never aged on its
            # own name, because the name that would date it is the name of a file that no
            # longer exists to be deleted beside it.
            out["orphan_sidecar"] += 1
            out["held"].append({"name": path.name, "bytes": size,
                                "why": "sidecar with no database"})
            continue
        row["sidecars"].append(path)
        row["sidecar_bytes"] += size

    # NEWEST FIRST, which on ages means ASCENDING: the smallest age is the newest database,
    # so the keep rail is the `keep` smallest ages and a candidate is a row that is BOTH past
    # the horizon AND outside that rail.
    ranked = sorted(dbs.values(), key=lambda r: r["age"])
    for rank, row in enumerate(ranked):
        if rank < keep:
            out["kept_newest"] += 1
        elif row["age"] <= days:
            out["over_age"] += 1
        else:
            out["candidates"].append(row)

    for row in list(out["candidates"]):
        total = row["bytes"] + row["sidecar_bytes"]
        out["bytes"] += total
        if not apply:
            continue
        for path in [row["path"], *row["sidecars"]]:
            try:
                path.unlink()
            except OSError as exc:
                out["refused"] += 1
                out["candidates"].remove(row)
                print(f"  ! skip {row['path'].name}: {exc}", file=sys.stderr)
                break
        else:
            out["removed"] += 1
            out["freed"] += total
    if apply:
        out["candidates"] = []
    if not quiet and out["removed"]:
        print(f"  kg-quarantine: removed {out['removed']} database set(s), "
              f"freed {out['freed'] / (1024 * 1024):.1f} MB")
    return out


def _kg_quarantine_line(p: dict) -> str:
    """One report line, word-identical in dry run and apply except the figures (#4767 clause 4).

    The line ENDS in the candidate/freed pair, like the run-log line before it: this file's
    own report selector has recognised those two words since #1861, and a store whose line
    ended in a new phrase would drop out of the census that guard reads without a single
    assertion firing. Every note therefore goes BEFORE the numbers, including the refusal
    count, so the wording of the tail never depends on what the run happened to hit.
    """
    label = (f"  kg quarantine dbs ({KG_QUARANTINE_GLOB} >{p['max_age_days']}d, "
             f"keep newest {p['keep']})")
    if not p["present"]:
        head = "no vault-derived root (absent, never created)"
    elif p["unreadable"]:
        head = "vault-derived root unreadable, left alone"
    else:
        head = (f"of {p['dbs']} tag-dated db(s), {p['kept_newest']} kept as the newest "
                f"{p['keep']}, {p['over_age']} held <{p['max_age_days']}d")
        notes = []
        if p["sidecars"]:
            notes.append(f"{p['sidecars']} sidecar(s) aged with their database")
        if p["orphan_sidecar"]:
            notes.append(f"{p['orphan_sidecar']} orphan sidecar(s) HELD")
        if p["unparseable"]:
            notes.append(f"{p['unparseable']} name(s) with an unparseable tag HELD")
        if p["other_name"]:
            notes.append(f"{p['other_name']} name(s) outside the name rule HELD")
        if p["held_link"]:
            notes.append(f"{p['held_link']} symlink(s) held (never followed)")
        if p["not_a_file"]:
            notes.append(f"{p['not_a_file']} non-file(s) left alone")
        if p["refused"]:
            notes.append(f"{p['refused']} could not be removed, left in place")
        head += "".join(f", {note}" for note in notes)
    n = p["removed"] if p["apply"] else len(p["candidates"])
    unit = "freed" if p["apply"] else "candidate"
    size = p["freed"] if p["apply"] else p["bytes"]
    return f"{label}: {head}; {n} db(s), {size / 1024:.0f} KiB {unit}"


#: Store 35 (#4767): the dated rename of the live entity-vector index.
#: `entity-vectors.prev-<YYYYMMDD>/` is what a hand-rolled rebuild leaves behind when it
#: moves the old index aside, and `entity-vectors.prev-20260926/` — 48 MB on disk at
#: 2026-12-01 — is one such rename from the 2026-09-25 entity-anchoring work. Job #111 runs
#: `scripts/memory/build_entity_vectors.py`, which writes `tmp.replace(out / "vectors.npy")`
#: and never renames a directory aside, so this arm has NO recurring writer today: with
#: keep-newest-1 it reclaims nothing until a second `.prev-` appears, and whether the glob
#: should instead age on the horizon alone is a ruling #4767 left owed rather than a clause
#: this file gets to make. It is armed because an unbounded name with no pruner is how the
#: 48 MB got here, and a bounded one with a hold is not.
ENTITY_VECTORS_PREV_ROOT = DATA_ROOT / "_pipeline" / "vault-derived"

#: The glob. The `.prev-` in the middle is what keeps the LIVE index out of it:
#: `entity-vectors/` is what job #111 serves and no name the job writes begins
#: `entity-vectors.prev-`.
ENTITY_VECTORS_PREV_GLOB = "entity-vectors.prev-*"

#: 30 days, and keep the newest ONE — the same conjunction as store 34, for the same reason:
#: a rename aside is a rollback copy, and the newest is the only one with a reader.
ENTITY_VECTORS_PREV_MAX_AGE_DAYS = 30
ENTITY_VECTORS_PREV_KEEP = 1

#: The name rule: `<YYYYMMDD>` and nothing else, so age comes from the tag and NEVER from
#: mtime — a hardlinked or `cp -a`'d tree carries a fresh mtime the same way store 31's
#: snapshots do, and `touch`-ing a `.prev-` dir would otherwise buy it forever. A name with
#: no tag after the prefix, and a tag shaped wrong, are HELD apart from each other: the
#: first is the prefix standing alone, the second is somebody's own rename this rule cannot
#: date.
ENTITY_VECTORS_PREV_RE = re.compile(r"^entity-vectors\.prev-(\d{8})$")
ENTITY_VECTORS_PREV_PREFIX = "entity-vectors.prev-"


def sweep_entity_vectors_prev(apply: bool, now, *, root: "Path | None" = None,
                              max_age_days: "int | None" = None,
                              keep: "int | None" = None,
                              quiet: bool = False) -> dict:
    """Bound `entity-vectors.prev-*` in the vault-derived root (#4767 clause 2).

    The same conjunction as store 34 — past `ENTITY_VECTORS_PREV_MAX_AGE_DAYS` by the name
    tag AND outside the newest `ENTITY_VECTORS_PREV_KEEP` — with age derived ONLY from the
    `<YYYYMMDD>` tag and never from mtime. A symlink is skipped and never followed, which
    matters most in this store: a `.prev-` name pointed at the live `entity-vectors/` tree
    would otherwise be an easy way to delete the index job #111 exists to rebuild. An
    untagged or unparseable name is HELD and counted apart, a matched name that is not a
    directory is left alone, and an absent root is reported and never created.
    """
    root = ENTITY_VECTORS_PREV_ROOT if root is None else Path(root)
    days = (ENTITY_VECTORS_PREV_MAX_AGE_DAYS if max_age_days is None
            else int(max_age_days))
    keep = ENTITY_VECTORS_PREV_KEEP if keep is None else int(keep)
    out = {"apply": bool(apply), "root": root, "present": False,
           "unreadable": False, "max_age_days": days, "keep": keep,
           "dirs": 0, "kept_newest": 0, "over_age": 0, "removed": 0,
           "untagged": 0, "unparseable": 0, "held_link": 0, "not_a_dir": 0,
           "refused": 0, "bytes": 0, "freed": 0, "files": 0,
           "candidates": [], "held": []}
    try:
        out["present"] = root.is_dir() and not root.is_symlink()
    except OSError:
        out["present"] = False
    if not out["present"]:
        return out
    try:
        matches = sorted(root.glob(ENTITY_VECTORS_PREV_GLOB), key=lambda p: p.name)
    except OSError:
        out["unreadable"] = True
        return out

    ranked: list[dict] = []
    for entry in matches:
        if entry.is_symlink():
            out["held_link"] += 1               # never followed, never removed
            out["held"].append({"name": entry.name, "bytes": 0, "why": "symlink"})
            continue
        if not entry.is_dir():
            out["not_a_dir"] += 1
            out["held"].append({"name": entry.name, "bytes": 0, "why": "not a directory"})
            continue
        m = ENTITY_VECTORS_PREV_RE.match(entry.name)
        if m is None:
            # Nothing after the prefix, or a tail that is not eight digits: somebody's own
            # rename, which this rule cannot date at all. Store 31's split is the one this
            # file already teaches and the reason to keep the two columns apart — an
            # UNTAGGED name says "a person made this", an UNPARSEABLE one says "a writer
            # meant to date this and its date is impossible", and an operator reading the
            # line acts on those differently.
            out["untagged"] += 1
            out["held"].append({"name": entry.name, "bytes": 0, "why": "no tag"})
            continue
        age = _name_tag_age_days(m.group(1), "%Y%m%d", now)
        if age is None:
            # eight digits that name no calendar day: HELD, counted apart
            out["unparseable"] += 1
            out["held"].append({"name": entry.name, "bytes": 0, "why": "tag will not parse"})
            continue
        # `_facts_snapshot_size` counts every LINK, not every unique inode, and it is the
        # right figure here rather than merely a convenient one: a `.prev-` rename is a
        # `mv` of the index that was live, so its files have one link each and the sum is
        # what the delete frees; should a future `.prev-` be `cp -al`'d instead, the number
        # is the apparent total, which is the figure store 31 publishes for exactly such a
        # tree in this same root, and the two lines stay comparable.
        bytes_, count = _facts_snapshot_size(entry)
        out["dirs"] += 1
        out["files"] += count
        ranked.append({"path": entry, "bytes": bytes_, "age": age})

    # NEWEST FIRST on ages means ASCENDING, the same ordering store 34 ranks by.
    ranked.sort(key=lambda r: r["age"])
    for rank, row in enumerate(ranked):
        if rank < keep:
            out["kept_newest"] += 1
        elif row["age"] <= days:
            out["over_age"] += 1
        else:
            out["candidates"].append(row)

    for row in list(out["candidates"]):
        out["bytes"] += row["bytes"]
        if not apply:
            continue
        try:
            shutil.rmtree(row["path"])
        except OSError as exc:
            out["refused"] += 1
            out["candidates"].remove(row)
            print(f"  ! skip {row['path'].name}: {exc}", file=sys.stderr)
            continue
        out["removed"] += 1
        out["freed"] += row["bytes"]
    if apply:
        out["candidates"] = []
    if not quiet and out["removed"]:
        print(f"  entity-vectors prev: removed {out['removed']} dir(s), "
              f"freed {out['freed'] / (1024 * 1024):.1f} MB")
    return out


def _entity_vectors_prev_line(p: dict) -> str:
    """One report line, word-identical in dry run and apply except the figures (#4767 clause 4).

    Same tail discipline as store 34 — the line ends in the candidate/freed pair so this
    file's own census selector keeps seeing it, and every note goes before the numbers. The
    keep count prints even at zero candidates because on this box the arm protects the ONE
    member of its glob, and a line that said only `0 dir(s)` would read as an empty store
    rather than as a hold that fired.
    """
    label = (f"  entity-vectors prev dirs ({ENTITY_VECTORS_PREV_GLOB} "
             f">{p['max_age_days']}d, keep newest {p['keep']})")
    if not p["present"]:
        head = "no vault-derived root (absent, never created)"
    elif p["unreadable"]:
        head = "vault-derived root unreadable, left alone"
    else:
        head = (f"of {p['dirs']} tag-dated dir(s) ({p['files']} file(s)), "
                f"{p['kept_newest']} kept as the newest {p['keep']}, "
                f"{p['over_age']} held <{p['max_age_days']}d")
        notes = []
        if p["untagged"]:
            notes.append(f"{p['untagged']} name with no tag HELD")
        if p["unparseable"]:
            notes.append(f"{p['unparseable']} name(s) whose tag will not parse HELD")
        if p["held_link"]:
            notes.append(f"{p['held_link']} symlink(s) held (never followed)")
        if p["not_a_dir"]:
            notes.append(f"{p['not_a_dir']} non-dir(s) left alone")
        if p["refused"]:
            notes.append(f"{p['refused']} could not be removed, left in place")
        head += "".join(f", {note}" for note in notes)
    n = p["removed"] if p["apply"] else len(p["candidates"])
    unit = "freed" if p["apply"] else "candidate"
    size = p["freed"] if p["apply"] else p["bytes"]
    return f"{label}: {head}; {n} dir(s), {size / 1024:.0f} KiB {unit}"


# ---------------------------------------------------------------------------
# Store 36 (#4843): DATA_ROOT/_pipeline/reflection and DATA_ROOT/_pipeline/skills — the
# two dated-report roots the nightly reflection and skills passes mint into and that no rule
# here has ever bounded. ARCHIVE-ONLY, and gzip-NEVER-DELETE: a `.gz` is written beside a
# report and the original is never unlinked.
# ---------------------------------------------------------------------------
#: The largest back-look a reader of `_pipeline/reflection` takes is 7 days, twice: the
#: window of `missing_health_reports` is `REPORT_CYCLE_LOOKBACK_DAYS` and the windows of
#: `pattern_staleness` and `pointer_mtime_lag` are `RETIRED_COPY_WINDOW_DAYS`, both in
#: `scripts/reflection_archive.py` and both 7 as measured 2026-12-04. Recorded here so the
#: relation is stated where the horizon is, and pinned numerically by
#: `test_the_pipeline_report_horizon_is_thirty_days_and_clears_every_reader_window` in
#: `tests/test_retention_sweep.py`, against the imported constants — a horizon that stopped
#: clearing a reader's window reddens a test instead of hiding a report from the probe that
#: asks whether it is missing.
PIPELINE_REPORT_HORIZON_FLOORS = 7

#: 30 days, the same horizon store 23 got for the same class of artefact, and chosen 2026-12-04
#: against the store's own shape: `_pipeline/reflection` held 542 entries and 9.5 MB then (the
#: item's figure at filing was 516/9.5 MB), ~13 files land a day (90 modified in the last 7
#: days), and 265 of the files were already older than 30 days — so the rule meets a store with
#: two months of backlog, not a clean slate. It is an ARCHIVE horizon, not a delete horizon:
#: the bytes stay, so the horizon's job is to take old reports out of the listing that the
#: probes and `ls` walk, which is the finding the item recorded ("grep -in 'reflection'" over
#: this script returned nothing while the root grew). Whether the originals are then deleted is
#: a separate ruling that no test here assumes, and `tests/test_retention_sweep.py` proves the
#: original survives every archive this rung makes.
PIPELINE_REPORT_MAX_AGE_DAYS = 30

#: A candidate is a file whose NAME carries its date, in either of the two shapes these two
#: roots use: ISO `-YYYY-MM-DD` (the reflection root: `2026-11-06-knowledge-analysis.md`, and
#: its timestamp form `2026-11-10T16-21-04Z-...md`, which matches on its leading Y-M-D), or
#: compact `-YYYYMMDD` (the skills root: `kg-health-20261115.md`). Anchored on the century
#: prefix so a bare six-digit run is not read as a date. The dated NAME is the discriminator
#: because these roots hold three other kinds of file that belong to someone else — a pointer,
#: an index, and a live scratch file (`tool-patterns-latest.md`, `INDEX.md`,
#: `signals-inflight.md`) — and a name is the only thing they differ in: all four kinds are
#: `.md` and all four are written by external scripts this file cannot import.
PIPELINE_REPORT_DATED_NAME_RX = re.compile(r"(?:19|20)\d{2}-?\d{2}-?\d{2}")

#: The skills subtrees: `candidates/` has its own rule already (`CANDIDATES_DIR`, :751, applied
#: at :1473 and :1479) and `proposed/`, `authored/`, `reviews/`, `tools/` are the patch queue,
#: where an artefact has no second copy and no other owner. This rung takes the ROOT's files and
#: never descends, so those owners are untouched by construction, and the node
#: `test_the_patch_queue_candidate_rule_and_index_keep_their_owners` proves it by planting an
#: AGED file whose name carries a date in each subtree and asserting every byte still stands.
PIPELINE_REPORT_SKIPPED_SUBTREES = ("candidates", "proposed", "authored", "reviews", "tools")

#: The skills index, not a report: a live file of the skills subsystem with no date in its name.
PIPELINE_REPORT_SKIPPED_NAMES = ("INDEX.md",)

#: A stem ending in `-latest` is a POINTER, and a dated name on such a stem is that pointer's
#: ARCHIVE COPY — §2e of `scripts/reflection_archive.py` copies a pointer into a dated file for
#: history, whose shape `_dated_copy_rx` (:687) matches: `tool-patterns-latest-2026-11-28-0904.md`.
#: `pointer_mtime_lag` and `pattern_staleness` read those copies to compare them against the
#: pointer. So the skip is the STEM, not the suffix `*-latest.md`: 169 of the reflection root's
#: 542 names matched `*latest*` on 2026-12-04, and a rule that skipped only the pointer would
#: have archived the history the pointer is checked against while leaving the pointer itself in
#: every listing — the exact inversion of what an archive is for.
PIPELINE_REPORT_LATEST_SUFFIX = "-latest"


def _pipeline_report_dirs() -> list[tuple[str, Path]]:
    """The two roots, resolved at CALL time from the module's DATA_ROOT.

    Call time, not import time, because `DATA_ROOT` is whatever `$LLOYD_DATA` names and that
    differs by runner: the suite's scratch root for a plain `pytest` (`tests/conftest.py`'s
    `_data_root_to_scratch` substitutes one), the ROUND's data root under the gate (the same
    helper honours a caller-set `LLOYD_DATA`, and the gate sets one), and the live root in a
    production sweep. A root bound at import would make `main()` read — and under `--apply`
    archive — a tree other than the one the run was pointed at. Note that the sweep's own test
    fixture redirects each STORE's directory but NOT `DATA_ROOT`, so a test that needs a root it
    can call empty repoints THIS resolver instead of planting in the shared one:
    `tests/test_retention_sweep.py::test_the_pipeline_report_line_is_one_new_line_naming_both_directories`.
    """
    return [
        ("reflection", DATA_ROOT / "_pipeline" / "reflection"),
        ("skills", DATA_ROOT / "_pipeline" / "skills"),
    ]


#: A copy's date, anchored to the END of the stem and optional-clock-suffix-inclusive: `-HHMM`
#: is the optional `-(\d{2})(\d{2})` group of `_dated_copy_rx`, so
#: `tool-patterns-latest-2026-11-28-0904.md` has `-2026-11-28-0904` sitting on top of its stem.
#: Anchored (`$`) and century-prefixed, which is what keeps a report whose name merely CONTAINS
#: a date, or one that begins with one (`2026-10-01-knowledge-analysis.md`), from being stripped
#: into something it is not.
PIPELINE_REPORT_TRAILING_DATE_RX = re.compile(
    r"-(?:19|20)\d{2}-?\d{2}-?\d{2}(?:-?\d{2,4})?$")


def _pipeline_report_is_latest(name: str) -> bool:
    """True for a `-latest` pointer AND for any dated copy of one.

    Not `stem.endswith("-latest")`: §2e names a copy `<pointer stem>-YYYY-MM-DD[-HHMM].md`, so
    the copy's stem ends in its own DATE and only a strip back over that date reaches the
    `-latest` that makes it a pointer's copy. Strip the extension, strip one anchored
    date-plus-optional-clock suffix, then ask what is left — which is why the two names below
    answer the same way while a genuine dated report keeps its answer:

        tool-patterns-latest.md                      -> pointer, held
        tool-patterns-latest-2026-11-28-0904.md      -> that pointer's copy, held
        kg-quality-latest-20261010.md                -> the compact shape, held
        2026-10-01-knowledge-analysis.md             -> a report, a candidate
    """
    stem = os.path.splitext(name)[0]
    stem = PIPELINE_REPORT_TRAILING_DATE_RX.sub("", stem)
    return stem.endswith(PIPELINE_REPORT_LATEST_SUFFIX)


def sweep_pipeline_reports(apply: bool, now: float, *,
                           max_age_days: int | None = None,
                           dirs: list[tuple[str, Path]] | None = None) -> dict:
    """Store 36 (#4843): archive a dated-name report in the reflection or skills root once it
    is past the horizon. Writes a `.gz` sibling, deletes nothing, touches nothing else.

    Reports per directory how many dated names it found, how many it archived, how many its
    horizon held, how many were `-latest` pointers or copies of one, how many carried no date
    in the name, and how many were already archived — which is what the single store line
    prints, because one line for two directories is worth nothing unless each count says which
    root it came from.

    Age is the file's own mtime, the report's last write and the only stamp a `.md` carries
    here; the dated name is the CLASSIFIER (see `PIPELINE_REPORT_DATED_NAME_RX`), not the clock.
    An archive round-trips through `gzip.open(..., "rt")` before anything else is decided, which
    is store 2's rule at :1092 — the reason this store can skip the `path.unlink()` at :1094
    that follows it there. If the `.gz` write itself fails, the original stands untouched, the
    pair is counted in `write_errors` and named on stderr: a failure here can cost a listing
    slot, never a file.
    A candidate that already has a `.gz` sibling is done work, counted once as
    `skipped_already_archived` and never re-written: an archive is a snapshot of the bytes that
    were there when it was made.
    """
    horizon = PIPELINE_REPORT_MAX_AGE_DAYS if max_age_days is None else max_age_days
    roots = list(dirs if dirs is not None else _pipeline_report_dirs())
    out = {
        "apply": apply, "horizon": horizon,
        "candidates": 0, "archived": 0, "kept_by_horizon": 0,
        "held_latest": 0, "held_no_date": 0, "skipped_already_archived": 0,
        "bytes": 0, "gz_bytes": 0, "write_errors": 0,
        "per_dir": [{"name": name, "candidates": 0, "archived": 0, "bytes": 0,
                     "kept_by_horizon": 0, "held_latest": 0, "held_no_date": 0,
                     "skipped_already_archived": 0, "write_errors": 0}
                    for name, _ in roots],
    }
    for (name, root), per in zip(roots, out["per_dir"]):
        assert per["name"] == name, (
            f"per_dir is out of step with the roots: {_pipeline_report_dirs()} vs {roots}")
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            if entry.is_dir():
                # `PIPELINE_REPORT_SKIPPED_SUBTREES` and any other subtree: the candidate rule
                # and the patch queue keep their owners because this walk stops at the root.
                continue
            fname = entry.name
            if _pipeline_report_is_latest(fname) or fname in PIPELINE_REPORT_SKIPPED_NAMES:
                out["held_latest"] += 1
                per["held_latest"] += 1
                continue
            if entry.suffix in (".jsonl", ".gz"):
                # A `.jsonl` is machine-written and read back (the reflection root's
                # `iv-metrics.jsonl`); a `.gz` is already an archive. Neither is a report this
                # rung may re-archive, and no `.jsonl` here is a dated report by name.
                out["held_no_date"] += 1
                per["held_no_date"] += 1
                continue
            if not PIPELINE_REPORT_DATED_NAME_RX.search(fname):
                # A name with no date is a pointer, an index or a live scratch file: unbounded
                # is the honest word for `signals-inflight.md`, and it is named on #4843 rather
                # than archived here on a guess.
                out["held_no_date"] += 1
                per["held_no_date"] += 1
                continue
            out["candidates"] += 1
            per["candidates"] += 1
            try:
                st = entry.stat()
            except OSError as exc:
                out["write_errors"] += 1
                per["write_errors"] += 1
                print(f"  ! skip {entry.name}: {exc}", file=sys.stderr)
                continue
            if (now - st.st_mtime) / 86400.0 <= horizon:
                out["kept_by_horizon"] += 1
                per["kept_by_horizon"] += 1
                continue
            gz = entry.parent / (entry.name + ".gz")
            if gz.exists():
                # Done work either way, and never re-written: an archive is a snapshot of the
                # bytes that were there when it was made, so a `.gz` NEWER than its original —
                # a report restored or rewritten after archiving — is a fact about the archive,
                # not a reason to rewrite it. Both pair shapes are ONE skip, counted once, and
                # the original is never unlinked here, so nothing is lost by leaving it.
                out["skipped_already_archived"] += 1
                per["skipped_already_archived"] += 1
                continue
            out["bytes"] += st.st_size
            per["bytes"] += st.st_size
            if not apply:
                out["archived"] += 1
                per["archived"] += 1
                continue
            try:
                with entry.open("rb") as src, gzip.open(gz, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                # Round-trip before the count: an archive that cannot be read back is not an
                # archive. And this is the whole reason the `path.unlink()` that follows the
                # same read at store 2 (:1094) does NOT follow this one.
                with gzip.open(gz, "rt", encoding="utf-8", errors="replace") as fh:
                    fh.read()
            except Exception as exc:
                gz.unlink(missing_ok=True)
                out["write_errors"] += 1
                per["write_errors"] += 1
                print(f"  ! skip {fname}: could not archive: {exc}", file=sys.stderr)
                continue
            out["archived"] += 1
            per["archived"] += 1
            out["gz_bytes"] += gz.stat().st_size
    return out


def _pipeline_reports_line(p: dict) -> str:
    """Store 36's line: one line, two directories, every count attributed to its root.

    The label is cut by `tests/test_retention_sweep.py::_store_label` at the first "(" and at
    " >", and what survives — `pipeline dated reports` — is the row's first cell in the shipped
    skill and task #79's enumeration item, so both of those must read it the same way.
    """
    ref, skl = p["per_dir"][0], p["per_dir"][1]
    label = f"  pipeline dated reports (reflection + skills root) >{p['horizon']}d"
    head = (f"of {p['candidates']} dated file(s) "
            f"({ref['candidates']} in reflection, {skl['candidates']} in skills), "
            f"{p['kept_by_horizon']} held <{p['horizon']}d, "
            f"{p['held_latest']} -latest held, {p['held_no_date']} unmatched held, "
            f"{p['skipped_already_archived']} already archived")
    if not (ref["candidates"] or skl["candidates"]):
        return f"{label}: no dated reports yet"
    verb = "archived" if p["apply"] else "would archive"
    tail = (f" — {ref['archived']} {verb} in reflection, "
            f"{skl['archived']} {verb} in skills, "
            f"{p['bytes'] / 1024:.0f} KiB "
            f"{'read' if p['apply'] else 'candidate'} (original kept, nothing deleted)")
    if p["write_errors"]:
        tail += f" ({p['write_errors']} would not write, left in place)"
    return f"{label}: {head}{tail}"

# ---------------------------------------------------------------------------
# Store 37 (#5006): `$LLOYD_DATA/vllm-prefix-miss/` — the dated daily extracts
# `scripts/vllm_prefix_miss_window.py` writes and NOTHING has ever pruned.
# ---------------------------------------------------------------------------
#: The store, spelled against `DATA_ROOT` like every other data-root root here. The writer
#: (`scripts/vllm_prefix_miss_window.py`) builds the same join from `$LLOYD_DATA`, and the
#: node `test_the_vllm_prefix_miss_root_is_the_directory_its_writer_writes` pins the two
#: spellings against each other rather than against this constant, because a root that
#: drifted from its writer's would be a report line about a directory no writer writes.
VLLM_PREFIX_MISS_ROOT = DATA_ROOT / "vllm-prefix-miss"

#: The glob, and it is this store's alone. The prefix is the writer's own filename stem
#: (`vllm_prefix_miss_<YYYY-MM-DD>.json`), so a name that does not start with it — a sibling
#: in the data root, or the tracked copies under `tests/fixtures/` — is outside the glob by
#: construction. `test_the_vllm_prefix_miss_arm_reaches_no_name_outside_its_own_directory`
#: plants the aged decoys in both places and asserts every byte still stands after `--apply`.
VLLM_PREFIX_MISS_GLOB = "vllm_prefix_miss_*.json"

#: 90 days, and the number is the WINDOW IN WHICH A ROUND PINS A DAY, not a size judgement.
#: The item's own measurement is why the horizon could not be this sweep's common 30:
#: of the 39 extracts past 30 days, 31 had no `tests/fixtures/vllm_prefix_miss_<day>.json`
#: on main at `75ab4f073`, and that set GROWS by ~1 a day — so a hold keyed to "fixture
#: absent from main" would retain an ever-growing set and re-create the unbounded store it
#: was filed to prevent. The horizon therefore comes from the other side: an extract is
#: expendable once no round is still able to ask for it, and the tree's own durable copy of
#: a day is the fixture (`tests/fixtures/.gitignore`: "the counted-day extracts are the
#: tree's durable copy of a measurement that otherwise disappears"), so the window has to be
#: wider than the lag between a day being measured and a round landing its fixture. 90 days
#: is three such windows against the measured lag (the store floor 2026-09-30 was 69 days
#: old at filing and `tests/fixtures/` ended 2 days behind the store), and it is the reason
#: the first applying pass deletes NOTHING: the oldest extract on the box is inside it.
VLLM_PREFIX_MISS_MAX_AGE_DAYS = 90

#: How many extracts survive whatever their age. Seven, the same floor store 31's
#: `FACTS_SNAPSHOT_KEEP` and `skills/retag-untagged-facts/SKILL.md` Step 4 hold, and it is
#: the rail that makes the horizon safe to apply on a store nobody has ever pruned: at filing
#: the store held 69 files and every one of them was past 30 days, so a horizon-only rule
#: would have taken 62 of 69 on the first tick, including the two days (`12-06`, `12-07`)
#: whose only other copies are outside this repo. The newest 7 is a week of readings — the
#: span in which an operator notices a day is missing and asks the job to re-derive it.
VLLM_PREFIX_MISS_KEEP = 7

#: Anchored at both ends and requiring a full ISO date, so `vllm_prefix_miss_notes.json` and
#: `vllm_prefix_miss_2026-1.json` reach the HELD column instead of being aged on a guess. The
#: glob above is deliberately wider than this regex: a name the GLOB matches but this regex
#: refuses is the case clause 2 is about — somebody's dated extract whose date cannot be
#: read, which must be held and counted apart rather than folded into the deleted count.
VLLM_PREFIX_MISS_NAME_RE = re.compile(
    r"^vllm_prefix_miss_(\d{4}-\d{2}-\d{2})\.json$")


def _vllm_prefix_miss_age(path: Path, now) -> "float | None":
    """Age in days from the ISO date in the file NAME, or None when the name has none.

    Never mtime. The store's files are written once and then never opened, so mtime and name
    agree today — and that is exactly why mtime may not be the rule: a `cp -a`, a restore from
    a backup, or a re-derive that rewrites an old day refreshes the mtime and the extract
    becomes immortal, which is the failure shape store 18, 31, 34 and 35 each already refuse.
    `test_a_vllm_prefix_miss_extract_ages_on_its_name_and_never_on_its_mtime` touches a
    past-horizon extract to NOW and expects it deleted anyway.
    """
    match = VLLM_PREFIX_MISS_NAME_RE.match(path.name)
    if match is None:
        return None
    return _name_tag_age_days(match.group(1), "%Y-%m-%d", now)


def sweep_vllm_prefix_miss(apply: bool, now, *, root: "Path | None" = None,
                           max_age_days: "int | None" = None,
                           keep: "int | None" = None) -> dict:
    """Bound `$LLOYD_DATA/vllm-prefix-miss/` (#5006): delete a dated extract only when its
    NAME puts it past `max_age_days` AND it sits outside the newest `keep`.

    The same conjunction stores 31 and 35 run on, and both halves carry weight here for the
    store's own reason. A dated extract is the SOLE local copy of a day's prefix-cache
    reading — `scripts/vllm_prefix_miss_window.py`'s only write is `write_extract.write_text`
    at :371 and its only removal is none at all, `git grep -nE
    'unlink|os.remove|rmtree|keep_days|KEEP' -- scripts/vllm_prefix_miss_window.py` reading
    rc=1 — so a horizon alone would have taken 62 of the 69 files on the box on the first
    applying tick, the newest two of which have no fixture on main. A keep alone would let a
    2027 extract age into a reading nobody can name a reason for.

    Age is the ISO date in the name and never mtime (`_vllm_prefix_miss_age`). A name the
    glob matches whose date will not read is HELD in `unparseable` and never enters the
    candidate list, so it cannot be folded into the deleted count either. A symlink is held
    and never followed, a non-file is left alone, the root is never created, and the glob is
    joined to `root` alone, which is what keeps `tests/fixtures/` and the rest of the data
    root out of reach by construction rather than by a filter.
    """
    root = VLLM_PREFIX_MISS_ROOT if root is None else Path(root)
    days = (VLLM_PREFIX_MISS_MAX_AGE_DAYS if max_age_days is None
            else int(max_age_days))
    keep = VLLM_PREFIX_MISS_KEEP if keep is None else int(keep)
    out = {"apply": bool(apply), "root": root, "present": False,
           "unreadable": False, "max_age_days": days, "keep": keep,
           "dated": 0, "kept_newest": 0, "held_by_horizon": 0, "unparseable": 0,
           "held_link": 0, "not_a_file": 0, "removed": 0, "refused": 0,
           "bytes": 0, "freed": 0, "store_bytes": 0, "store_files": 0,
           "candidates": [], "held": []}
    try:
        out["present"] = root.is_dir() and not root.is_symlink()
    except OSError:
        out["present"] = False
    if not out["present"]:
        return out
    try:
        matches = sorted(root.glob(VLLM_PREFIX_MISS_GLOB), key=lambda p: p.name)
    except OSError:
        out["unreadable"] = True
        return out

    ranked: list[dict] = []
    for entry in matches:
        if entry.is_symlink():
            out["held_link"] += 1                      # never followed, never removed
            out["held"].append({"name": entry.name, "bytes": 0, "why": "symlink"})
            continue
        if not entry.is_file():
            out["not_a_file"] += 1
            out["held"].append({"name": entry.name, "bytes": 0, "why": "not a file"})
            continue
        try:
            size = entry.stat().st_size
        except OSError:
            out["held"].append({"name": entry.name, "bytes": 0, "why": "unreadable"})
            continue
        age = _vllm_prefix_miss_age(entry, now)
        if age is None:
            # The glob matched, so it LOOKS like one of this store's extracts, and its date
            # cannot be read. Held, and counted in its own column: folding it into the aged
            # set would delete a reading on the strength of a filename this rule cannot
            # parse, and folding its count into `removed` would make the line report a
            # deletion it did not age.
            out["unparseable"] += 1
            out["held"].append({"name": entry.name, "bytes": size,
                                "why": "date will not read"})
            continue
        out["dated"] += 1
        out["store_files"] += 1
        out["store_bytes"] += size
        ranked.append({"path": entry, "name": entry.name, "bytes": size, "age": age})

    # NEWEST FIRST on ages means ASCENDING, the ranking stores 34 and 35 use: the youngest
    # extract has the SMALLEST age, so the keep window is the head of the sort and the rail
    # cannot be defeated by a pile of candidates sorting ahead of a few recent files.
    ranked.sort(key=lambda row: row["age"])
    for rank, row in enumerate(ranked):
        if rank < keep:
            out["kept_newest"] += 1
        elif row["age"] <= days:
            out["held_by_horizon"] += 1
        else:
            out["candidates"].append(row)

    for row in list(out["candidates"]):
        out["bytes"] += row["bytes"]
        if not apply:
            continue
        try:
            row["path"].unlink()
        except OSError as exc:
            out["refused"] += 1
            out["candidates"].remove(row)
            out["bytes"] -= row["bytes"]
            print(f"  ! skip {row['name']}: {exc}", file=sys.stderr)
            continue
        out["removed"] += 1
        out["freed"] += row["bytes"]
    if apply:
        out["candidates"] = []
    return out


def _vllm_prefix_miss_line(p: dict) -> str:
    """One report line, word-identical in dry run and apply except the figures (#5006 clause 4).

    The line prints on EVERY run, including a dry run and including the two states that
    reclaimed nothing, because the two are different facts and the operator has to be able
    to tell them apart from the line alone: an absent root prints `no vllm-prefix-miss store
    (absent, never created here)` — the writer's own `mkdir` owns that path — while a present
    store whose every extract the horizon or the keep rail holds prints its counts and says
    `0 file(s), 0 KiB candidate`. A run that bounded nothing and a run that found nothing
    present are never the same sentence. The tail is the candidate/freed pair every
    byte-bearing line in this file ends in, and the held counts print before it even at zero
    candidates, because on this box the arm holds all 69 extracts and a bare `0 file(s)`
    would read as an empty store rather than as two rails that fired.
    """
    label = (f"  vllm-prefix-miss extracts ({VLLM_PREFIX_MISS_GLOB} "
             f">{p['max_age_days']}d, keep newest {p['keep']})")
    if not p["present"]:
        head = "no vllm-prefix-miss store (absent, never created here)"
    elif p["unreadable"]:
        head = "vllm-prefix-miss root unreadable, left alone"
    else:
        head = (f"of {p['dated']} dated extract(s) "
                f"({p['store_bytes'] / 1024:.0f} KiB), "
                f"{p['kept_newest']} kept as the newest {p['keep']}, "
                f"{p['held_by_horizon']} held <{p['max_age_days']}d")
        notes = []
        if p["unparseable"]:
            notes.append(f"{p['unparseable']} name(s) whose date will not read HELD")
        if p["held_link"]:
            notes.append(f"{p['held_link']} symlink(s) held (never followed)")
        if p["not_a_file"]:
            notes.append(f"{p['not_a_file']} non-file(s) left alone")
        if p["refused"]:
            notes.append(f"{p['refused']} could not be removed, left in place")
        head += "".join(f", {note}" for note in notes)
    n = p["removed"] if p["apply"] else len(p["candidates"])
    unit = "freed" if p["apply"] else "candidate"
    size = p["freed"] if p["apply"] else p["bytes"]
    return f"{label}: {head}; {n} file(s), {size / 1024:.0f} KiB {unit}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true",
                    help="actually delete/gzip (default: dry-run report)")
    args = ap.parse_args()
    now = time.time()
    mode = "APPLY" if args.apply else "DRY RUN"

    # The header goes out before anything is counted or deleted, and in both
    # modes. An operator approves `--apply` from the dry run's numbers, and
    # every one of them describes whichever root this run resolved — a value that depends
    # on the caller's tree, its environment and its `$HOME`, and appears nowhere
    # in the report today (#1415). Naming the root above the numbers is what makes
    # them approvable, and is the only line that says which tree they describe.
    print(f"[retention-sweep] {mode}")
    print(f"  data root: {DATA_ROOT}")

    # The two automod stores answer to a different question than the data root above:
    # is THIS TREE the production checkout? One of them is the live repo's refs, and a
    # round's worktree shares them, so a `git branch -D` from inside a gate would delete
    # production branches with no data root in between. The refusal is therefore printed
    # in both modes — a rung that simply vanished from the dry run's list is a rung the
    # operator never saw missing — and an `--apply` that was refused ends the run
    # `NOT_PRODUCTION_EXIT`, the status the `.lloyd-data-root` refusal above exits with.
    # A dry run still ends 0 from any tree: it deletes nothing, and the root it names is
    # the reason for running it (#1415, pinned by
    # `test_a_bare_interpreter_reports_the_root_it_resolved`).
    refusal = automod_rung_refusal()
    dirs = branches = ledger_rows = None
    if refusal is None:
        dirs = sweep_automod_worktrees(args.apply, now, repo=AUTOMOD_REPO)
        branches = sweep_automod_branches(args.apply, now, repo=AUTOMOD_REPO)
        # LAST of the three, because the two rungs above have just read this file: an
        # archive that ran first would move the settle times they are about to be
        # reported on, and the dry run an operator approved would not be the run that
        # happened.
        ledger_rows = sweep_promotions_ledger(args.apply, now)

    logs_n, logs_b = sweep_task_logs(args.apply, now)
    sess_n, sess_b = sweep_sessions(args.apply, now)
    # After `sweep_sessions`, never inside it: that walk is what archives a head, and a
    # head archived two files ago has a sidecar beside it that `collect_orphan_sidecars`
    # must see as belonging to `<stem>.json.gz` and skip. Run in the same order in dry run,
    # which is also why nothing here prints from inside a sweep function. (#4109)
    orph_n, orph_b = collect_orphan_sidecars(args.apply, now)
    runs_n, runs_b = sweep_autonomy_runs(args.apply, now)
    act_f, act_e, act_l = sweep_activity_logs(args.apply)
    # Left at its default so the coupled rule is what the shipped job runs: the ledger is
    # loaded once for the whole store inside `sweep_candidates`, so 74 files cannot straddle
    # a midnight append by the nightly write-back and be decided against two ledgers.
    cand_n, cand_b, cand_h = sweep_candidates(args.apply, now)
    scr_n, scr_b = sweep_transcript_scratch(args.apply, now)
    spill_n, spill_b = sweep_session_spills(args.apply, now)
    gq_n, gq_b = sweep_groundskeeper_queue(args.apply, now)
    wr_n, wr_b, wr_skip = sweep_worker_runs(args.apply, now)
    wq_n, wq_b, wq_skip = sweep_queue_rows(args.apply, now)
    pj_n, pj_b, pj_skip = sweep_pause_journal(args.apply, now)
    prov = sweep_provenance_journal(args.apply, now)
    turns = sweep_voice_turns(args.apply, now)
    pytest_dirs = sweep_pytest_tmpdirs(args.apply)
    # Called in both modes like every store here, and `apply` is what proves the point:
    # the argument is accepted and never read, so an applied run reaches this store with
    # the same code path a dry run does (#2472 clause 2).
    tool_q = sweep_tool_quality(args.apply, data_root=DATA_ROOT)
    # Counted in both modes and printed in both: the number an operator approves `--apply`
    # against is the same number that decides whether the corpus is past its reporting
    # bound, and a store that only spoke in a dry run would be unreadable in the run that
    # actually deletes. Read-only either way — `apply` is accepted and ignored.
    canary = sweep_injection_canary(args.apply)
    # The ceiling's sample rows (#2924), on the writer's own horizon. Run in both modes
    # and decided from the same read in both, like every store here; the rewrite it may
    # do goes through the ledger's graft-and-refuse helper, because the row writer appends
    # under no lock while this is in flight.
    ceiling = sweep_ceiling_samples(args.apply, now)
    # The canary fold's per-arm tool-call captures (#3188). Run in both modes and decided
    # from the same read in both, like every store here; `apply` is what separates a line
    # that names stale files from one that unlinks them.
    canary_toolcalls = sweep_canary_toolcalls(args.apply, now)
    # The per-session Bash start directories (#3209). Run in both modes and outside the
    # refusal guard like the three lines above it: it is a data-root store that DELETES,
    # and `resolve_data_root_for_tree` has already decided which root this tree may reach
    # (#1415). It never takes the root itself as a candidate — see the store's block.
    session_scratch = sweep_session_scratch(args.apply, now)
    # Store 22 (#3379). Run in both modes and outside the refusal guard like the four lines
    # above it: `/tmp` belongs to neither the tree nor `$HOME`, so the guard that stops a
    # round's worktree from deleting the live repo's refs has nothing to say about it, and a
    # sweep that only ever runs from a gate would otherwise leave the loop's own scratch
    # unbounded forever — which is precisely the state that made five items ask a human to
    # `rm` one directory by name. Store 16 prints under the same reasoning.
    tmp_scratch = sweep_tmp_scratch(args.apply, now)
    # Store 23 (#3499): a data-root store like the tmp-scratch rung above it, so it runs
    # outside the automod refusal guard — the memory-graph recordings are written by the
    # weekly semantic entity-resolution job and nothing about them is checkout-relative.
    memory_graph = sweep_memory_graph(args.apply, now)
    # Store 26 (#3789): a data-root store for the same reason as the two above it — the
    # automod gate is about refs and round directories, and a journal under the DATA_ROOT is
    # neither. It is also archive-only: every row it removes stays readable in a month gz
    # beside the file, so a run from a round's worktree risks nothing here that a run from
    # the live tree does not.
    denials = sweep_safety_denials(args.apply, now)
    # Store 29 (#4205): the ceiling's unread per-call report files. A data-root store that
    # DELETES, so it runs outside the automod refusal guard for the same reason stores 20,
    # 21, 23 and 26 do — the guard declines deletions that could name a production
    # checkout's refs, and `resolve_data_root_for_tree` has already decided which root this
    # tree may reach (#1415).
    ceiling_reports = sweep_ceiling_reports(args.apply, now)
    # #4807: and the residue of the units those reports were named for. Run unconditionally,
    # like the report sweep itself — a box whose report dir is absent can still be holding a
    # thousand failed scopes, which is exactly the state this box was in on 2026-12-03. Its
    # counters ride store 29's line (see `_ceiling_residue_clause` for why not a line of its
    # own), so the plan ledger's 35 rows and the report's 35 lines still agree.
    # A tick launched from inside a test run must not be able to clear a real unit: this
    # variable is set for a running test and inherited by every subprocess a node spawns, and
    # those subprocess ticks are how this script is exercised. The scheduled tick has no such
    # variable and always runs the arm.
    ceiling_units = (sweep_ceiling_unit_residue(args.apply, now)
                     if "PYTEST_CURRENT_TEST" not in os.environ
                     else {"residue_ran": False, "residue_skipped": "pytest-launched tick",
                           "residue_matched": 0, "residue_reset": 0, "residue_batches": 0,
                           "residue_errors": 0, "residue_other_failed": 0,
                           "residue_would_reset": 0})

    # Store 30 (#4206), the fact write-gate's decision journal. A DATA_ROOT file that
    # ARCHIVES, so it sits outside the automod refusal like the two journal folds it is
    # modelled on: the guard declines deletions that could name a production checkout's
    # refs, and `resolve_data_root_for_tree` has already decided which root this tree may
    # reach (#1415).
    fact_write_gate = sweep_fact_write_gate(args.apply, now)

    print(f"  task logs >{TASK_LOG_MAX_AGE_DAYS}d:  "
          f"{logs_n} deleted, {logs_b / 1024:.0f} KiB freed")
    # The orphan count is its own number, in the same shape, on this same line (#4109). It
    # is not folded into `sess_n` because `sess_n` is the count of transcripts that left the
    # listings and an orphaned reduction record is not a transcript — a run that shows `12
    # gzipped, 2 orphaned` archived 14 files, two of which nothing could have reached. And
    # it prints in both modes because every other number on this report does: a dry run that
    # showed nothing would be indistinguishable from a store with no orphans, which is
    # exactly how #4109's own 0-orphan measurement looked before it was ever measured.
    print(f"  sessions >{SESSION_ARCHIVE_AGE_DAYS}d inactive "
          f"(background >{BACKGROUND_SESSION_ARCHIVE_AGE_DAYS}d): "
          f"{sess_n} gzipped, {sess_b / 1024 / 1024:.1f} MiB "
          f"{'saved' if args.apply else 'candidate'}; "
          f"orphaned reduction records >{ORPHAN_SIDECAR_ARCHIVE_AGE_DAYS}d: "
          f"{orph_n} archived, {orph_b / 1024 / 1024:.1f} MiB "
          f"{'saved' if args.apply else 'candidate'}")
    print(f"  autonomy runs >{RUN_RECORD_MAX_AGE_DAYS}d: "
          f"{runs_n} deleted, {runs_b / 1024 / 1024:.1f} MiB freed")
    # The two numbers are the two shapes the sweep removes, and one line carrying
    # their sum is how a prune of 359 leaked note lines came to be reported as 359
    # runs pruned. Same line in both modes, like every other rung here.
    print(f"  activity logs: {act_f} task files truncated, "
          f"{act_e} entries pruned, {act_l} non-entry lines removed "
          f"(keep last {ACTIVITY_LOG_MAX_ENTRIES})")
    # `N held` is in both modes like every other number on this line, and it is the number
    # that makes the coupling readable: a dry run that printed only `0 deleted` would be
    # indistinguishable from a store with nothing past the horizon, which is how #3632's
    # 30-vs-60 gap read for the whole month it was widening (#3632 clause 5).
    print(f"  skill candidates >{CANDIDATE_MAX_AGE_DAYS}d processed: "
          f"{cand_n} deleted, {cand_h} held for an unexpired reopen, "
          f"{cand_b / 1024:.0f} KiB freed")
    print(f"  transcript scratch >{TRANSCRIPT_MAX_AGE_DAYS}d: "
          f"{scr_n} deleted, {scr_b / 1024:.0f} KiB freed")
    # Same line in both modes, like the other six: the operator approves `--apply` from
    # the dry run's numbers, so a dry run that differs in shape from an applied run is a
    # line nobody can compare against the run they just approved.
    print(f"  session spill dirs (*{SPILL_DIR_SUFFIX}) >{SPILL_MAX_AGE_DAYS}d: "
          f"{spill_n} deleted, {spill_b / 1024:.0f} KiB freed")
    # One line for the pair, counted in files, and identical in both modes like every
    # line above it: the operator approves `--apply` from these numbers, and the bytes
    # here are the whole of what approving them gives up.
    print(f"  groundskeeper queue ({GROUNDSKEEPER_QUEUE_FILE.name} + "
          f"{GROUNDSKEEPER_WRITES_FILE.name}) >{GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS}d: "
          f"{gq_n} deleted, {gq_b / 1024:.0f} KiB freed")
    # Same line in both modes for the same reason as the spill line above. A skip is put
    # in place of the counts, never beside a `0`, so the number `0` on this store keeps
    # its only honest meaning — the window held nothing.
    if wr_skip:
        print(f"  workers.db runs >{WORKER_RUN_MAX_AGE_DAYS}d: {wr_skip} — nothing pruned")
    else:
        print(f"  workers.db runs >{WORKER_RUN_MAX_AGE_DAYS}d: "
              f"{wr_n} deleted, {wr_b / 1024:.0f} KiB freed")
    queue_label = (f"  workers.db queue ({'/'.join(QUEUE_TERMINAL_STATES)}) "
                   f">{QUEUE_MAX_AGE_DAYS}d")
    if wq_skip:
        print(f"{queue_label}: {wq_skip} — nothing pruned")
    else:
        print(f"{queue_label}: {wq_n} deleted, {wq_b / 1024:.0f} KiB freed")
    # The hold journal, the third workers.db store and the third of them pruned by an
    # age on an ISO text column (#2615). Same two shapes as the two lines above it,
    # including the `nothing pruned` form: a queue busy enough to time out this sweep
    # out is the one state in which a store that is supposed to be bounded was not.
    journal_label = f"  workers.db pause_journal >{PAUSE_JOURNAL_MAX_AGE_DAYS}d"
    if pj_skip:
        print(f"{journal_label}: {pj_skip} — nothing pruned")
    else:
        print(f"{journal_label}: {pj_n} deleted, {pj_b / 1024:.0f} KiB freed")
    # Fourteenth store, and last of the data-root ones: the three automod lines below
    # print after it by design, so the store that only ever moves rows into a gzip beside
    # the file is read before the two that can name a production ref. Same line shape in
    # both modes like every line above it — the operator approves `--apply` from these
    # numbers, and only the verb differs (#2225 clause 3).
    print(_provenance_line(prov))
    # Fifteenth store, and the last of the data-root ones: same line shape in both
    # modes, same `would archive` verb in the dry run an operator approves `--apply`
    # from (#2273 clause 5).
    print(_voice_turns_line(turns))
    # Sixteenth store, and the one that lives outside the data root without being one of
    # the loop's three: `/tmp` belongs to neither the tree nor `$HOME`, so no data-root
    # resolution reaches it and no production-checkout guard covers it — the bound is on
    # dir count, so the same line prints in both modes with only the verb changed, like
    # every line above it (#2418 clause 1).
    print(_pytest_tmp_line(pytest_dirs))
    # Eighteenth store (#2559), and the last of the data-root ones that frees space: it
    # prints BELOW the /tmp line, which bounds a root no data-root resolution reaches, and
    # ABOVE the report-only line, which is where nothing an operator approves `--apply` for
    # belongs. Same line shape in both modes with only `candidate`/`freed` moved, like every
    # line above it.
    print(_facts_quarantine_line(sweep_facts_quarantine(args.apply, now)))
    # Seventeenth store, and the last line before the loop's own three: it hangs off the
    # data root, so it prints with the data-root stores, and it prints BELOW every line an
    # operator is approving `--apply` for — which is exactly where a store this sweep never
    # deletes belongs. Its position is the claim: read top to bottom, the lines that free
    # space end above it, and nothing under it is anyone's to approve. Same line in both
    # modes, because there is no verb that differs (#2472 clause 1).
    print(_tool_quality_line(tool_q))
    # Last, so the two lines that can name a production ref are the last thing an
    # operator reads before deciding whether the run did what they asked.
    if refusal:
        print(f"  automod stores: {refusal}")
    else:
        print(_worktree_line(dirs))
        print(_branch_line(branches))
        # Printed only here, inside the same guard that refused the other two: the fold
        # rewrites the loop's own audit trail, so a run from a round's worktree or a
        # sandbox declines it too. The refused shape therefore collapses these three
        # lines into the single `automod stores:` refusal line, so it always runs three
        # behind the production count: thirty-two store lines plus that one against
        # thirty-five today, and thirty against thirty-three until #4767 added the two
        # vault-derived stores, which moved both figures. Both are pinned in
        # tests/test_retention_sweep.py: `-k reports_thirty_two_stores` runs the node
        # for the refused shape, and the `== 35` count nodes in that file carry the
        # production figure.
        print(_ledger_line(ledger_rows))
    # Printed LAST, and outside the refusal guard: this store lives in `_TREE`, so a run
    # from a round's worktree or a sandbox counts it just as a production run does — the
    # corpus is a tracked directory, present in every checkout, and refusing the deletions
    # elsewhere says nothing about it. Printing it after the automod lines keeps the two
    # lines that can name a production ref where an operator has always read them, and it
    # means a store appended later does not renumber the positional pins in
    # tests/test_retention_sweep.py that read the task-79 items in order.
    print(_injection_canary_line(canary))
    # Printed after the canary, and outside the refusal guard like it: this store is a
    # data-root file, so a run that declines the loop's three refs still bounds it. It is
    # the last line because appending a store here keeps items 1-20 of task 79's
    # enumeration where the positional guard reads them (#2862's reason, inherited).
    print(_ceiling_samples_line(ceiling))
    # Store 20 (#3188), printed LAST and outside the refusal guard like the two lines above
    # it: it is a data-root store that DELETES, and the guard that stops a round's worktree
    # from deleting the live repo's refs has nothing to say about a directory `resolve_data_root`
    # has already decided this tree may reach (#1415). Appending rather than inserting keeps
    # items 1-21 of task 79's enumeration where the positional guard reads them — #2862's
    # reason, inherited, and the reason this line is the 22nd.
    print(_canary_toolcalls_line(canary_toolcalls))
    # Store 21 (#3209), printed LAST and outside the refusal guard like the three lines
    # above it: a data-root store that deletes entries under a directory
    # `resolve_data_root_for_tree` has already decided this tree may reach (#1415).
    # Appending rather than inserting keeps items 1-22 of task 79's enumeration where the
    # positional guard reads them, and this line is the 23rd — the reason #2862 gave for
    # appending, inherited.
    print(_session_scratch_line(session_scratch))
    # Store 22 (#3379), printed LAST and outside the refusal guard like the four lines above
    # it. Appending rather than inserting keeps items 1-23 of task 79's enumeration where the
    # positional guard reads them — #2862's reason, inherited through #2924, #3188 and
    # #3209 — and this line is the 24th.
    print(_tmp_scratch_line(tmp_scratch))
    # Store 23 (#3499), printed LAST and outside the refusal guard like the five lines above
    # it. Appending rather than inserting keeps items 1-24 of task 79's enumeration where the
    # positional guard reads them — #2862's reason, inherited through #2924, #3188, #3209 and
    # #3379 — and this line is the 25th.
    print(_memory_graph_line(memory_graph))
    # Store 26 (#3789), printed LAST and outside the refusal guard like the six lines above
    # it. Appending rather than inserting keeps items 1-25 of task 79's enumeration where the
    # positional guard reads them — #2862's reason, inherited through #2924, #3188, #3209,
    # #3379 and #3499 — and this line is the 26th.
    print(_safety_denials_line(denials))
    # Store 27 (#3951), printed LAST and outside the refusal guard like the seven lines
    # above it. It is the one store of the 27 that mutates a store the engine is writing
    # to, and it prints outside the guard for the same reason store 20 does: the guard
    # refuses deletions that could name a production checkout's refs, and this arm's
    # target is the data root `resolve_data_root_for_tree` has already decided this tree
    # may reach (#1415). Appending rather than inserting keeps items 1-26 of task 79's
    # enumeration where the positional guard reads them — #2862's reason, inherited
    # through #2924, #3188, #3209, #3379, #3499 and #3789 — and this line is the 27th.
    print(_kg_index_residue(KG_FACTS_ROOT, KG_DB_PATH, apply=args.apply)[0])
    # Store 28 (#4060), printed LAST and outside the refusal guard like the eight lines
    # above it. It is the one store of the 28 that is HELD rather than bounded: #1037's
    # ruling keeps these dirs, so the arm measures them and prints the two reopen bounds,
    # and the guard that stops a round's worktree from deleting the live repository's refs
    # has nothing to decline here because this arm deletes nothing from any tree — which is
    # also why the line survives a refused run, where the three automod rungs collapse into
    # one sentence and the reader still needs to know what the held store is doing.
    # Appending rather than inserting keeps items 1-27 of task 79's enumeration where the
    # positional guard reads them — #2862's reason, inherited through #2924, #3188, #3209,
    # #3379, #3499, #3789 and #3951 — and this line is the 28th.
    print(_state_rounds_line(measure_state_rounds()))
    # Store 29 (#4205), printed LAST and outside the refusal guard like the nine lines
    # above it. It is a data-root store that DELETES, and the guard refuses deletions that
    # could name a production checkout's refs, which a directory under the root
    # `resolve_data_root_for_tree` has already decided this tree may reach is not (#1415).
    # Appending rather than inserting keeps items 1-28 of task 79's enumeration where the
    # positional guard reads them — #2862's reason, inherited through #2924, #3188, #3209,
    # #3379, #3499, #3789, #3951 and #4060 — and this line is the 29th.
    # #4807: one line, two clauses. The store's own line is unchanged — its suffix, its table
    # position and the historical-row classifier that reads its tail are all pinned elsewhere —
    # and the residue clause is appended at the call site, so a node that builds the line from a
    # hand-made dict without residue keys still gets exactly the line it asserts.
    print(_ceiling_reports_line(ceiling_reports) + _ceiling_residue_clause(ceiling_units))
    # Store 30 (#4206), printed LAST and outside the refusal guard like the ten lines above
    # it. It is a data-root journal that ARCHIVES, and the guard refuses deletions that could
    # name a production checkout's refs, which a file under the root
    # `resolve_data_root_for_tree` has already decided this tree may reach is not (#1415).
    # Appending rather than inserting keeps items 1-29 of task 79's enumeration where the
    # positional guard reads them — #2862's reason, inherited through #2924, #3188, #3209,
    # #3379, #3499, #3789, #3951, #4060 and #4205 — and this line is the 30th.
    print(_fact_write_gate_line(fact_write_gate))
    # #4592: the `facts-snapshot-*` undo trees, the other tenant of the root store 18
    # walks. APPENDED LAST rather than printed beside store 18's line, for the reason #4205
    # and #4206 both record: task #79's numbered enumeration is matched to these lines
    # POSITIONALLY, so an inserted line renumbers every store after it and every rule those
    # items already name. Position costs nothing here that adjacency buys — the two stores
    # share a root in the code, which is where it matters.
    print(_facts_snapshot_line(sweep_facts_snapshot(args.apply, now)))
    # #4427: `<DATA_ROOT>/tmp/` entries and the three held scratch names, APPENDED LAST for
    # the positional reason every store since #2862 records, and outside the refusal guard
    # like the data-root stores above it: the guard declines a production checkout's refs,
    # and this arm reaches only entries under the root `resolve_data_root_for_tree` already
    # decided this tree may reach (#1415). This line is the 32nd.
    print(_data_root_tmp_line(sweep_data_root_tmp(args.apply, now)))
    # Store 33 (#4674), printed LAST and outside the refusal guard like the eleven lines above
    # it. It is a data-root store that DELETES, and the guard declines a deletion that could
    # name a production checkout's refs, which a directory under the root
    # `resolve_data_root_for_tree` has already decided this tree may reach is not (#1415).
    # Appending rather than inserting keeps items 1-32 of task 79's enumeration where the
    # positional guard reads them — #2862's reason, inherited through #2924, #3188, #3209,
    # #3379, #3499, #3789, #3951, #4060, #4205, #4206, #4592 and #4427 — and this line is the
    # 33rd.
    print(_pipeline_run_logs_line(sweep_pipeline_run_logs(args.apply, now)))
    # Stores 34 and 35 (#4767): the two siblings store 31's glob comment used to name as
    # matching nothing. Printed LAST and outside the refusal guard like the twelve lines above
    # them: both are data-root stores that DELETE, and the guard declines a deletion that
    # could name a production checkout's refs, which a file under the root
    # `resolve_data_root_for_tree` has already decided this tree may reach is not (#1415).
    # Appending rather than inserting keeps items 1-33 of task 79's enumeration where the
    # positional guard reads them — #2862's reason, inherited through #2924, #3188, #3209,
    # #3379, #3499, #3789, #3951, #4060, #4205, #4206, #4592, #4427 and #4674 — and these are
    # the 34th and 35th lines. Neither line claims the root they share with stores 18 and 31
    # is fully bounded, because `store-backups/` in that same root still matches no glob and
    # whether it joins this family is the ruling #4767 left owed;
    # `test_no_report_line_claims_the_vault_derived_root_is_fully_bounded` pins that rather
    # than trusting the wording.
    print(_kg_quarantine_line(sweep_kg_quarantine(args.apply, now)))
    print(_entity_vectors_prev_line(sweep_entity_vectors_prev(args.apply, now)))
    # Store 36 (#4843): the two dated-report roots the reflection and skills passes mint
    # into, archived in place past 30 days and never deleted. Printed LAST and outside the
    # refusal guard like the thirteen lines above it — appending rather than inserting keeps
    # items 1-35 of task 79's enumeration where the positional guard reads them (#2862's
    # reason, inherited through #2924, #3188, #3209, #3379, #3499, #3789, #3951, #4060,
    # #4205, #4206, #4592, #4427, #4674 and #4767), and this is the 36th line.
    print(_pipeline_reports_line(sweep_pipeline_reports(args.apply, now)))
    # Store 37 (#5006): the dated `vllm_prefix_miss_<YYYY-MM-DD>.json` extracts the daily
    # window job writes into `$LLOYD_DATA/vllm-prefix-miss/`, which no code anywhere pruned.
    # Printed LAST and outside the refusal guard like the fourteen lines above it: it is a
    # data-root store that DELETES, and the guard declines a deletion that could name a
    # production checkout's refs, which a directory under the root
    # `resolve_data_root_for_tree` has already decided this tree may reach is not (#1415).
    # Appending rather than inserting keeps items 1-36 of task 79's enumeration where the
    # positional guard reads them — #2862's reason, inherited through #2924, #3188, #3209,
    # #3379, #3499, #3789, #3951, #4060, #4205, #4206, #4592, #4427, #4674, #4767 and #4843 —
    # and this is the 37th line.
    print(_vllm_prefix_miss_line(sweep_vllm_prefix_miss(args.apply, now)))
    if refusal and args.apply:
        return NOT_PRODUCTION_EXIT
    return 0


if __name__ == "__main__":
    sys.exit(main())
