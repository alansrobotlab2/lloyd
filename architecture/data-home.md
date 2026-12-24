---
segment: architecture
tags: [architecture, lloyd, data, safety, guardian, backup, automod]
type: reference
status: implemented
date: 2026-12-24
---

# The data home: runtime data lives outside the code tree

`~/lloyd` holds code. Everything Lloyd *produces* lives in `~/lloyd-data`. That
covers transcripts, the databases, `_pipeline/`, logs and baselines. `CLAUDE.md`
has the short version under "Runtime data lives in ~/lloyd-data, never in the
tree".

## Why

On 2026-09-22 an implement round re-ran the full test suite with `~/lloyd` as
its rootdir. A fixture teardown under it deleted the tree in about 35 seconds
(`architecture/testing.md`). Git brought back the code. Nothing brought back what
was gitignored:

- `sessions/`, which was 725 MB before and 19 MB after;
- `_pipeline/`;
- `usage.db`, `workers.db` and `research.db`;
- `eval/baselines/`;
- the logs.

The data went because it sat inside the code. Every `rm -r`, `git clean -x`
and test fixture aimed at the code could reach it.

## Layout

`~/lloyd-data` is its own btrfs subvolume. Under it, every name is the one it
had in the tree, so a path `~/lloyd/X` became `~/lloyd-data/X`:

```
~/lloyd-data/
├── .lloyd-data-root          # the marker app.paths requires in production
├── sessions/                 # + <sid>.changes/, <sid>.tool-results/
├── event_logs/
├── _pipeline/                # tasks, vault-derived (kg.sqlite, facts, exports), research, …
├── autonomy-runs/
├── logs/                     # server/mcp/frontend/agent-worker .log/.err, locks/, screenshots/
│   └── services/             # the engines' supervisor logs (was agent-services/logs/)
├── eval/baselines/
├── voice_profiles/
├── ww_diag/                  # wake-miss corpus (scores.jsonl, utterances/, misses/);
│                             #   reached the root from the account home's dot-dir,
│                             #   not from the tree, so the move missed it (#1444)
├── desktop/                  # the computer-use lease, created on first use
├── safety/                   # the stray journal and its acknowledgement file
├── session-cwd/              # one dir per session: a Bash call naming no cwd starts here
├── data/tool_overrides.yaml
├── usage.db  workers.db  research.db  failure-ledger.db
├── mc-state.json             # Mission Control's UI mirror — "mc" is not memory capture
├── mc-entity-graph-layout.json # the Memory graph's settled layout; a cache
├── memory-capture-state.json # the transcript watermark, off the tree since #2294
├── assistant/                # reminders.sqlite, events.sqlite (personal-assistant surface)
├── autonomy-monitor/         # per-task monitor state (#5029)
├── delivery/                 # personal-assistant delivery surface
├── errands/                  # durable errands (app/errands.py)
├── personal/personal.sqlite  # commitments, people, routines (app/personal_store.py)
├── watches/watches.db        # topic watches (app/watches.py)
├── egress-arms/              # the egress window's ON-arm store (#2435)
└── scheduling/               # scheduling state
```

The list above is a snapshot, not an exhaustive inventory: the root also carries
`alerts/`, `automod-patches/`, `handoff/`, `incidents/`, `media/`, `research-note-snapshots/`,
`scratch/`, `scratchpad/`, `skill-lint/`, `supply-chain/`, `tts/`, `voice/`,
`vllm-prefix-miss/`, `witness/`, `next-session-notes.json`, and others. New stores
arrive as features land; `app/paths.py` is the authoritative declaration of every
path the code writes.

Some things stay in the tree because they are code, build output or a
rebuildable cache, not data: `.venvs/`, `qmd/`, model weights, `node_modules`,
`web/dist` and `__pycache__`. Automod and guardian state was already outside
the tree, in `~/.local/state/lloyd-*`.

The code graph moved the other way on 2026-09-26: it used to be graphify's
default `<tree>/graphify-out/` and is now `app.paths.CODE_GRAPH_DIR`
(`~/lloyd-data/code-graph/<tree>/`), one directory per tree named for the
tree's real path, so a round's worktree still gets its own graph. It is a
rebuildable cache inside the data root, so two things keep it from behaving
like data:

- **It is a nested btrfs subvolume.** A snapshot of `~/lloyd-data` does not
  descend into one, so the hourly snapshots do not carry the AST cache that every
  rebuild rewrites — 691 MB of it on 2026-10-23, where this line first read ~185 MB, and
  1.5 GB on 2026-11-24 (722 MB of that the live tree's own graph, 243 MB more per round
  worktree still on disk). Nothing bounds it by size: `_prune_orphans` removes a graph
  only when its tree is gone, and a round's worktree survives 30 days.
  Re-measured 2026-12-23: 2.4 GB (was 1.5 GB on 2026-11-24).
  The emptiness is measurable rather than assumed: `ls` a snapshot's `code-graph/`
  and it lists nothing. Create it once with
  `btrfs subvolume create ~/lloyd-data/code-graph` (as the user; no root
  needed); a plain directory also works and is simply snapshotted.
- **datawatch does not count it** (`datawatch.CACHE_DIRS`). Emptying it — a
  forced rebuild, a prune, `rm -rf` to start over — would otherwise read as a
  top-level folder being wiped and latch the tripwire.

Each build prunes the graphs of trees that no longer exist
(`code_graph._prune_orphans`, keyed by the `root` file beside each graph);
in the tree, a worktree's graph used to go with the worktree.

## One resolver: `app.paths.DATA_ROOT`

Every data path hangs off `DATA_ROOT`:

- `SESSIONS_DIR`, `EVENT_LOGS_DIR`, `USAGE_DB`, `WORKERS_DB`;
- `PIPELINE_DIR`, `VAULT_DERIVED_ROOT`, `LOGS_DIR`, `SERVICE_LOGS_DIR`;
- `EVAL_BASELINES_DIR` and the rest.

`config.yaml` names data paths as `${LLOYD_DATA}/…`. `app.config` expands that
to the resolved root, whether or not the variable is exported.

The first rule that matches wins:

1. **`LLOYD_DATA`** in the environment. The gate, the canary and the test suite
   set it.
2. **The production checkout** uses `<passwd home>/lloyd-data`. The production
   checkout is the one where `LLOYD_HOME` is the passwd home's `lloyd` and is
   not a worktree. It is read from passwd and never from `Path.home()`, because
   under a gate's `HOME` that name belongs to the round. The root must carry
   `.lloyd-data-root`. Without the marker, `app.paths` raises `DataRootMissing`
   instead of falling back to the tree. A silent fallback would quietly start a
   second copy of everything inside the tree, which is the failure this whole
   move prevents.
3. **Any other checkout** (the sandbox, a worktree, a scratch clone) uses
   `<tree>/.lloyd-data`, which is gitignored. "State follows the code" is what
   kept a canary off the live `workers.db` before this change. It stays the
   default so that the unsafe direction never happens by omission.

Rule 3 reaches whatever imports `app.paths` — and `app.paths` needs the project
venv, so the jobs that run without it used to re-implement the resolution as
`${LLOYD_DATA:-~/lloyd-data}`, which is rule 2 with neither the marker check nor
rule 3. The one that mattered was the sweep, because it deletes: `--apply` from a
sandbox or a round worktree reached the live root, invisible to the delete guard
(a Python `unlink` is not an `rm`) and to the tripwire (#1415).

The rules therefore live in `app/data_root.py`: stdlib-only, importing nothing
from `app` and touching nothing but `pwd` and one `is_file()`. `app.paths`
imports and re-exports it, so `app.paths.DATA_ROOT` and every derived constant
are unchanged; a script with no venv calls
`app.data_root.resolve_data_root_for_tree()` and gets the same three rules, or
`DataRootMissing`. `scripts/groundskeeper/retention-sweep.py` is converted, and
its run prints the root it resolved in both dry-run and `--apply`, because every
number it reports is a count of that root.

Five stdlib readers were left unconverted; **#3208 (`c1760353`, `f444aa51`) converted the
two that mattered.** `agent-services/guardian/policy.py` now loads `app/data_root.py` by
path for the tree that identifies the process, applies rule 1 with **no default**, and
reconstructs the account root off `pwd` instead of restating the literal — so the guardian
no longer resolves the live root from any tree, and `datawatch`'s stray move refuses when
it cannot resolve rather than guessing a directory to create under and `unlink` from.

Four read the variable by hand until 2026-11-24 (#4531): rule 1 over a `$HOME`-defaulted
fallback, no marker check and no rule 3 — `livekit_worker.py`, `idle-worker.py`,
`snapshot-data.sh` and `restore-data.sh`. **All four ask `app/data_root.py` now.** #4531's round
took the first three: the voice worker imports it, which needed no path surgery because the file
already had the tree on its path for `app.ww_diag`, and the two shell scripts get the answer across
a process boundary from the entry point at the bottom of that file — print the resolved root on
stdout and exit 0, or exit non-zero with the reason on stderr and **no path on stdout**, so a caller
that captures the output into its root variable comes back empty rather than with a directory it
guessed. `idle-worker.py`, the last of the four, followed in #4670 — the conversion #4532's grant
unblocked, since the path had needed a verbatim entry in `scripts/automod/spec.py`'s `ALLOWED_GLOBS`
(#1376) and only a person may write one. Its loader is the same `agent-services/guardian/policy.py`
by-path pattern, and what it adds is the refusal when the loader cannot load: this reader's three
derived paths — state dir, log, PID file — are all written, so where the voice worker's unread
default could only return a strange string, a wrong root here leaves files in the wrong root.
`tests/test_data_home.py` counts it in `ITEM_4531_READERS` under the same no-guess rule as the other
three, and `ITEM_4531_BLOCKED_READER`, the constant that recorded it as outstanding, is retired with
it. (The idle worker is still not deployed: no `~/lloyd-data/idle-worker`, no idle unit, no
supervisord program — so the conversion buys the daemon's own first write whenever it is started,
and repairs no live break.)

`livekit_worker.py` was the one with a write behind it, though narrower than the paragraph
this replaces claimed: `ww_diag` was already resolver-backed (`app.ww_diag`, which the worker
imports at the top of its file), so the guess reached `voice_profiles/` only — and it reached
it through the `${LLOYD_DATA}` expansion, not the unused default, because `config.yaml` spells
`profiles_dir` against that name. That is the same asymmetry #3208 removed from
`quarantine_inert`, one reader later. The two shell scripts guessed it on the produce and
restore routes of the snapshot layer below: the guardian measured the root the script handed
it, so a box whose root moved took **no** snapshot at all (the gate refuses an unmarked root,
`exit 0`, silent) while `btrfs` and the restore-into-live-root guard both used the script's
own guess.

**Nothing in production exports the live root as `LLOYD_DATA`, and nothing should.**
The backend and the aggregator find the root by rule 2. Their Bash children inherit
their environment. A child that ran a worktree's code with the live root exported
would write live data, which is the leak rule 3 exists to prevent. One production
process does set the variable, and it is the inverse case: the egress window's
`start_on_arm_aggregator()` (`eval/egress_arms.py`) hands its ON-arm child the run
root named by `LLOYD_EGRESS_ARMS_ROOT` (`~/lloyd-data/egress-arms`, created
`ExecStartPre`, fixed rather than dated), so that arm's `decision=deny` rows are a
file of their own and the leak witness can compare the two stores (#2435). The unit
says in as many words that a unit-level `LLOYD_DATA` would be the bug: the parent and
the witness must read the live store.

Some consumers reach into live data *on purpose*: the review grader reading a
round's sessions, and the promoter's knowledge-graph probe. They use
`production_data_root()`. The name and the `app.paths` docstring both say
readers only — "nothing that writes should" — but four jobs write through it
deliberately: the grader's own session file, the nightly extraction's lock, log
and backups, the content hasher's index, and the tool-override sync. Nothing
lists them, so an accidental reach looks the same as a deliberate one (#1415).

## Isolation: who gets which root

| Who | `LLOYD_DATA` | Set by |
|---|---|---|
| backend, aggregator, timers | unset → `~/lloyd-data` (rule 2) | — |
| a gate rung running candidate code | `<round>/home/lloyd-data` | `Gate._child_env` (every call) |
| the `tool_choice` rung (live scripts, live baselines) | unset → production | `_child_env(live_data=True)` |
| the canary | `<round>/canary-home/lloyd-data` | `canary_config.canary_env` |
| pytest | a fresh mkdtemp | `tests/conftest.py::_data_root_to_scratch` |
| the egress window's ON-arm aggregator | `~/lloyd-data/egress-arms` (its own store, not the live one) | `LLOYD_EGRESS_ARMS_ROOT`, read by `start_on_arm_aggregator()` |

The round home is a symlink farm over the real `$HOME`. `ensure_round_home`
skips `lloyd-data` (`HOME_LINK_SKIP`) and makes it a real, empty directory, so
`~/lloyd-data` in a round is the round's own. conftest refuses a run whose
`LLOYD_DATA` is the live root, with the same `LLOYD_ALLOW_LIVE_TREE_TESTS=1`
opt-in as the tree guard. The live-data cross-checks in `tests/` read through
`production_data_root()` and are read-only.

## Protection

- **Delete guard.** `app/harness/protected_paths.py` treats `~/lloyd-data`, the
  resolved `DATA_ROOT` and `~/.lloyd-data-snapshots` as protected roots, like
  the vault and the tree. It refuses `rm -r`, `find -delete`, `rsync --delete`,
  `mv` and `git clean` of the root or a top-level folder in it, and a
  `shutil.rmtree` one-liner, at both the hook and dispatch. Targeted deletes of
  single files stay allowed. This guard parses Bash command strings. It cannot
  see a delete made inside a Python process, which is how the 09-22 deletion
  happened. That gap is why the next two layers exist.
- **Snapshots.** `lloyd-data-snapshot.timer` (user) runs
  `scripts/backup/snapshot-data.sh` every hour. It takes a read-only btrfs
  snapshot into `~/.lloyd-data-snapshots/<UTC stamp>`.
  - A snapshot is atomic, so a WAL-mode SQLite database opens from it the way it
    opens after a power cut.
  - `/home` is not mounted `user_subvol_rm_allowed`, so nothing running as the
    user can delete a snapshot. Measured on 2026-09-22: `btrfs subvolume
    delete` returned EPERM and `rm -rf` returned EROFS.
  - Pruning therefore needs root. `scripts/backup/prune-data-snapshots.sh` keeps
    48 hourly and 14 daily snapshots and is installed as a system timer; its
    header has the three `sudo` lines.
  - The snapshot script refuses while the data tripwire is set, or when the root
    shrank below its last healthy measurement. A refusal exits 0 on purpose, so
    the timer never shows as failed — and the unit is `Type=oneshot`, so
    `systemctl --user show lloyd-data-snapshot.service` still reads
    `Result=success ExecMainStatus=0` after refusing. Neither the timer nor
    systemd is a surface for a silent refusal.
  - **What watches it:** the guardian's data check asks that directory how old
    its newest snapshot is every `policy.SNAPSHOT_CHECK_SECONDS` (900 s) and
    alerts `error` past `policy.SNAPSHOT_MAX_AGE_SECONDS` (3 h — three hourly
    periods, so one skipped hour is not an alarm), naming the stamp and its age.
    While the tripwire stands the page is not skipped — it is re-routed. Silence
    there cost nine hours on 2026-11-19 (#4360): the trip paged once in its first
    minute and the newest snapshot stamp was still twelve hours old at hour nine,
    past this check's own bound, with nothing saying so. The same single poll now
    sends that reading under "Data snapshot layer down while the data tripwire
    stands" (`guardian.DATA_TRIP_SNAPSHOT_AGE_TITLE`), naming the trip's age from
    the marker's offset-bearing stamp plus the newest snapshot's, latched one
    alert per trip and retracted on the tick that measures the marker gone. It
    ships at `error`, not `critical`, so the trip stays the only page for one
    incident — whether an outage past `SNAPSHOT_MAX_AGE_SECONDS` should page
    anyway is owed and filed. The check is not armed on a machine with no data
    root at all — that box has nothing to snapshot and its own alert. An empty
    directory is reported when the root exists: present and listable is not the
    same as restorable.
  - A count of the directory cannot stand in for that age check. Pruning never
    deletes the newest snapshot whatever its age, so the entry count stays at 1
    or more through any length of outage. `datawatch.py snapshot-age [--tsv <dir>]`
    is the one measurement; `restore-data.sh` with no arguments prints the newest
    stamp's age through it, so what an operator sees is what would have alerted.
- **Tripwire.** `agent-services/guardian/datawatch.py` runs every guardian tick.
  It uses `vaultwatch`'s measurement and thresholds, and trips when:
  - the root is missing or was replaced;
  - the root lost its marker;
  - at least 10% and at least 200 files disappeared within 15 minutes;
  - a top-level folder of 20 or more files emptied;
  - and, inherited from `vaultwatch.evaluate`, a top-level folder of 20 or more
    files that is simply **gone**.

  Two properties exempt a folder from that last bullet, and neither is a name.
  The first: a top-level folder the last measurement recorded as holding a
  code checkout — a `.git` file or directory at depth 1 or 2 below the root, the
  shape `git worktree add` leaves — is not data, and deleting it is not data
  loss. `vaultwatch.measure` records the flag on the `Snapshot` because the
  folder is already gone by the time anyone could ask it, and
  `DataWatch._excuse_vanished` reads that flag.

  The second is a lifetime, and it exists because most scratch is not a
  checkout: `DataWatch` also lets go a top-level folder it **watched come into
  being**, one this watcher first sighted less than
  `DataWatch.SCRATCH_HORIZON_SECONDS` (24 h as written) before the measurement
  that found it gone (#3153). The reading is `Snapshot.first_seen`, stamped per
  folder by `VaultWatch._stamp_births` and carried in the persisted baseline,
  because nothing else can answer the question — the folder is deleted by the
  time anyone asks, `mtime` is rewritten by whoever writes into it, and a
  folder's birth time is not readable from this interpreter at all. Same
  argument as the checkout rule, same reason: no store this root has ever
  declared was created between two of the watcher's own measurements, and the
  name a job gives its working directory is free text. `RUNTIME_NAMES` is still
  the floor, so a folder that root knows as a store is never excused for being
  young; the checkout rule is asked first, so the stronger of two reasons is the
  one journalled; and a folder the watcher never saw appear — including every
  folder on a state file written before the field existed — is never excused.
  `VaultWatch` records the same stamps for the vault and acts on none of them.

  Either way a name cannot be the test
  (#3095, upholding #2160's ruling): the scratch folders are `triage-<id>` and
  `check-<pid>`, an open set, and a hand-maintained allowlist cannot close a
  property over an open set. The depth bound is what keeps the exemption honest —
  a repository cloned deep inside `sessions/` is a file inside a store, and the
  store stays trippable. An excused folder is journalled and announced anyway, to
  `tripwire-excused.jsonl` beside `data-tripped.json`: a rule that silently
  skipped 3,347 files is a rule nobody could audit, and the same walk-back that
  was benign on one day is a lost checkout on another.

  That incident is why the first section of this page now names a home for a
  throwaway **checkout** and not only for artefacts. On 2026-10-20 an autotriage
  session ran `git worktree add --detach ~/lloyd-data/triage-3087/check HEAD` to
  get a tree the test suite would accept, and its own clean-up 55 seconds later
  was the trip. No rule in this page had been broken by that choice — this root is
  where the prompt says every write belongs, and no line said where a scratch
  checkout goes — so the same instrument now answers the mistake on the call that
  makes it (`agent_mcp/_bash_tree_strays.py`, journal kind
  `checkout-in-data-root`) and the prompt names `~/lloyd-work`. Three defences,
  and the tripwire is the only one with evidence that prose would have been
  insufficient: the offending session had the correct command on its screen 24
  seconds earlier, in the conftest refusal, and chose the data root anyway.

  A trip pauses the pool, halts promotions, keeps a process listing, writes
  `data-tripped.json` and alerts critical. Only a human clears it
  (`datawatch.py clear`), and the running watcher now notices that clear: it
  compares the state file's timestamp with its own last write before each
  judgement and reloads the baseline if a later writer moved it, saying so on
  stdout. Until #3095 the CLI's `clear` rewrote only its own process's state, so
  the guardian kept judging against the pre-incident baseline — which re-tripped
  the 2026-10-20 incident at 14:28:32 on a folder the operator had just removed,
  re-pausing the pool, and cost a `systemctl --user restart lloyd-guardian` to
  work around a documented one-command reset. #4368 closed the rest of that
  complaint: `clear` wins the race with a tick already in flight, and prints what
  the trip left standing — clearing the latch does not give back the promotions
  halt or the pool pause, and on 2026-11-19 both survived the clear until an
  attended session lifted them by hand, while the clear's only output was one
  line about the baseline. That readout is stdout, one process, unjournaled.
  The watch is not armed until it first sees a marked
  root. Once an hour it also lists any runtime name that has come back into the
  tree (`datawatch.stray_in_tree`), which means some writer still resolves its
  path off the code.
- **Restore.** `scripts/backup/restore-data.sh <stamp>` copies a snapshot into a
  side directory with reflinks, so it is instant, and integrity-checks every
  database. Swapping it in is a human step. The order is in the script's header.

### A stray in the tree: four layers (2026-10-02, the fourth from #3109 on 2026-10-21)

At 01:01:36 on 2026-10-02 the nightly trajectory task (#56, session
`20261002_010103_autonomy_1d90`) ran `cd ~/lloyd && sqlite3 workers.db "select … from
autonomy_runs …"`. Both the path and the table were guesses; `sqlite3` creates a file
to open it, so a 0-byte `workers.db` appeared in the checkout. The session saw it,
confirmed git ignored it, and moved on. The guardian alerted hourly for seven hours,
two backlog items were filed, and both were parked as human-only because an ignored
file gives a round no diff to land. The start-directory fix (#1906) does not help: the
command went to the tree itself.

Four layers, in the order a turn meets them:

1. **The prompt says where the data is** (`prompt_builder._data_home_hint`). The
   platform paragraph named `Home:` and nothing else, so the checkout was the only
   directory a turn had been told about. The paragraph names the data root,
   `workers.db` and its `runs` table, and the rule that the checkout is code only.
2. **The Bash tool names a stray on the call that made it**
   (`agent_mcp/_bash_tree_strays.py`). For a background session, each foreground call
   is bracketed by a read of the live checkout's *ignored* paths
   (`live_strays.ignored`, ~7 ms, `--no-optional-locks`). One that appeared is appended
   to the result — what it is, where it belongs, remove it if you made it — and
   journaled to `$LLOYD_DATA/safety/tree-strays.jsonl` with the session and command. No
   command shape is matched, so a redirect, `sqlite3` and a Python one-liner are one
   case. Ignored only: an untracked `??` file may be about to be committed. Caches
   (`live_strays.CACHE_PARTS`) are left out. It is a note, not a refusal, and
   fail-open. The journal carries five kinds. Three are the code tree: `appeared` for what
   the call made, `removed` for what it deleted, and `present` for an ignored path the call
   found already standing there — the only origin a `Write` or `Edit` can ever have, since
   those tools are not bracketed and the next Bash call's before-snapshot already holds the
   file. Two are the data-home half, which reads two directories before the command and the
   same two after it: `checkout-in-data-root` for a git checkout the call laid under the
   runtime data root (#3095, above), and `empty-db-created` for a
   `.db`/`.sqlite`/`.sqlite3` this call opened into existence (#3140) — no longer only the
   0-byte shape, since #3567 puts a file WITH bytes through the same read-only probe: a
   shipped schema is 80 KiB of pages over nothing to read, which is precisely the shape
   `data_root_shadows` below spends a paragraph describing. The two watched
   directories are the data root's top level and the session's own scratch dir
   (`session-cwd/`, one directory per session id), and the
   second is the point: a call that names no `cwd` STARTS there, so a bare `sqlite3
   workers.db` lays its file in scratch — which is how two of the four shadows this leg
   names sat unmentioned for weeks while the hourly sweep, the only detector before #3140,
   was looking at the root. One paragraph names every file across both directories, and the
   leg writes ONE row for the call: its `root` is the deepest directory holding every file
   it names, so a single shadow is rooted in the directory it was laid in and `root` +
   `paths` is the created file either way. Neither
   data-home kind is a refusal, and neither is acknowledged in `tree-stray-acks.json`: a
   checkout is a standing artefact that would otherwise be re-reported on every call, while
   an empty database is only ever new on the one call that made it. Moving either one stays
   the sweep's report-only, human decision. One `present` row per tree and path, decided by
   `$LLOYD_DATA/safety/tree-stray-acks.json` and never by the after-set alone, so the
   checkout's standing ignored paths are not journalled as incidents; it carries no note,
   because the call did not make it. Not covered: `run_in_background` commands,
   attribution between two sessions writing in the same second (the note says "appeared
   during this call"), and a path that entered the tree before the acknowledgement file
   existed at all — the guardian's hourly check is the backstop for those.

   Two instruments write nothing to this journal but judge what is in it differently,
   so every row carries a third field, `actionable_by`, and it takes exactly two
   values: `guardian-strays` when one of the row's paths is within reach of the
   guardian's hourly `datawatch.stray_in_tree` — the check that can raise
   `RUNTIME DATA INSIDE THE CODE TREE` and move inert residue — and `bracket-only`
   when none is. `_actionable_by` computes it by asking the guardian's own
   `reachable_by_stray_check`, never a copy of its exclusion sets, because a drift
   between the two would make the label an accusation. It is the field a reader filters
   on, and **a `bracket-only` row is not evidence of a silent or un-actioned alert**:
   it says no alert was owed on that path. The ruling that settled this (#2169,
   2026-10-03) is the misreading worth avoiding — nightly reflection read four rows
   sitting under an `ALERT.md` `cleared:` stamp, three of them a 0-byte `workers.db`
   that stood for 15 seconds against an hourly poll (`STRAY_CHECK_SECONDS = 3600.0`)
   and one `web/tsconfig.node.tsbuildinfo`, ignored by `.gitignore` under the tracked
   `web/`, so unreachable by the alert by construction, and filed the journal's silence
   as a high-priority alerting gap that `6bf40361` had closed about 23 hours earlier.
   Reader-side policy, therefore: filter on the label, and the bracket keeps writing
   every row — a `bracket-only` row is excluded from `ALERT.md` `cleared:` reasoning,
   not suppressed from the journal, since the journal is also the record of what the
   bracket saw and suppression would make the next such question unanswerable. The one
   row that can arrive without the label is the fail-open one: when the guardian's
   reach rule cannot be read, the row is journalled without `actionable_by` and the
   note stands, so a missing label is an unknown reach — never read it as
   `bracket-only`.
3. **The guardian moves provably inert residue instead of alerting on it**
   (`datawatch.quarantine_inert`, called from `_runtime_data_incident`). A stray is
   moved to `$LLOYD_DATA/quarantine/tree-strays/` and announced as news only when every
   one of these is measured: a top-level `RUNTIME_NAMES` entry, a regular file with
   one link and zero bytes, untouched for `INERT_MIN_AGE_SECONDS` (600), no SQLite
   sidecar beside it, and the same name present in the data root. A move, never a
   delete; `log.jsonl` there records each one. Anything else — one byte, a directory,
   an unlisted name — alerts as before. `datawatch.py inert` lists what the next check
   would move.
4. **A content-empty database inside the data root that shadows a populated one is named,
   never moved** (`datawatch.data_root_shadows`, measured in the same `_runtime_data_incident`
   tick, #3109). The check above cannot see it: its candidates are git's untracked entries
   and the data root is not a repository. The shape came from the live root — a
   content-empty `kg.sqlite` at the top while `_pipeline/vault-derived/kg.sqlite` held
   160,882,688 bytes as measured then (the store grows; re-stat it rather than quote this
   figure), and the same accident in the opposite direction as a
   `_pipeline/workers.db` that held no rows — and an empty database is a valid *empty*
   SQLite database, so a probe opened at the wrong path prints 0 rows instead of failing.
   **Emptiness is rows, not bytes (#3481).** The live stray is 81,920 bytes: `KGStore(path)`
   provisioned an absent path by design back then (#1236's `_require_database` guards the
   read route only), so that file carried the whole shipped schema plus a `('schema_version','1')` row
   and no data — a count answers cleanly at any size a `size == 0` predicate could have
   seen. `meta` is bookkeeping and not content. The probe performs **one** open per
   candidate, chosen by `datawatch._read_open` from what stands beside the file, because the
   two opens that are each safe one way are unsafe the other: with no `-wal` beside it, or a
   `-wal` holding no bytes, it reads `mode=ro&immutable=1`, which takes no lock and creates
   nothing, and a frameless log cannot hold content; with a `-wal` that holds frames *and* a
   `-shm` to index it, it reads `mode=ro`, the only open that applies the log, so a store
   whose rows are still sitting un-checkpointed in that log measures as populated instead of
   tempting a human to delete it; with frames but no `-shm`, the candidate is **declined** —
   `immutable=1` would answer 0 rows over real ones and `mode=ro` would have to build the
   missing index, which is a file written into a person's data root. All three branches were
   measured on both SQLite builds this box runs (3.54.0 and 3.53.1), which agree. The check
   is no longer `stat`-free: it opens what it judges, and bytes it cannot parse are declined
   and never called empty. The verdict comes from enumerating the root and comparing
   basenames across depths, both directions, with no name list; the store to trust is the
   populated one `app/data_root.py` declares for that basename through a `*_DB_RELATIVE`
   constant, the same single spelling `policy.kg_db_path` reads, so a root or layout move
   moves the answer with it. Same inertia tests as the move above — one name, one link,
   `INERT_MIN_AGE_SECONDS` — and then it stops: **report-only**, raised with
   `needs_human=True`, because a file under the data root is a person's to remove. What
   counts as a live writer was amended by #3481 too: the old rule was the *existence* of a
   SQLite sidecar, and the live `kg.sqlite` carries a 0-byte `-wal` and a 32,768-byte
   `-shm` from a connection that died on 2026-10-27 with no descriptor on the box, which is
   what kept this finding unreported for two days. The rail is now a `F_GETLK` query of the
   candidate and of each sidecar — does a process HOLD it — and a database another process
   holds is never named. Since #3124 the heading is the condition, chosen in the one raise:
   a check that also found a code-tree stray keeps `RUNTIME_DATA_ALERT_TITLE`, and one that
   found only data-root residue gets "Content-empty databases under the data root are
   shadowing Lloyd's populated stores" — the shared heading had toasted hourly over files
   all under the data root while telling the operator to go find a writer in the checkout.
   The line for each finding prints the measured bytes AND the measured rows, so an 81,920
   byte file is never described as 0 bytes (#3481 clause 4). An all-clear walks both
   headings — the live one and `RUNTIME_DATA_SHADOW_ALERT_TITLES_RETIRED`, because
   `notify.resolve` matches a daily-note heading literally and a retired heading the walk
   stops passing seals a section forever — and a scan that cannot walk the root raises
   rather than answering `[]`, so the day's note is not cleared on a tree-only measurement.

**Beside these four, one library refuses.** Four is the count of what a turn meets through
the prompt, the Bash tool and the guardian; a fifth defence sits inside `app/kg_store.py`
and reaches one library. `KGStore(path)` refuses to provision an absent path inside the
data root unless it is the declared store or sits in that store's own directory, with
`create=True` the deliberate override and `configure()` the caller that passes it
(`_refuse_stray_create`, `5348fadd`). It is the creator half of the pair whose attribution
half is layer 2 — it stops the file before it exists — and it exists because the
81,920-byte `kg.sqlite` above was laid by a worker's own `KGStore('<data root>/kg.sqlite')`
that nothing refused. `sqlite3`, `touch` and a redirect are not `KGStore`, which is why the
count of layers a turn meets is still four and why layer 2 is the wider of the two.

## The move (2026-09-22)

`scripts/migrate_data_home.py` did the move once, dry run by default. It:

1. refuses while any process holds a source file open;
2. checkpoints every WAL;
3. makes reflink copies;
4. verifies file count, bytes, the sha256 of each database and
   `integrity_check`;
5. moves the originals to `~/lloyd-data-migration-hold/<stamp>/`, outside the
   tree;
6. writes the marker last.

`scripts/maintenance/rewrite_vault_data_paths.py` pointed the vault's
instructions at the new root: `autonomy/*.md` and `skills/**` only. `backlog/`,
`memory/`, `knowledge/` and `projects/` are a record and were left alone.

The supervisor reopens a program's log file only when it restarts that program,
and reopens its own log only when the unit restarts. So the cutover was one
stop of `agent-supervisord.service` with the guardian stopped, not a series of
`round restart`s.

## Review log

- 2026-09-23 — `current` (round `SM_20260923_204702`, #1415). The three rules moved
  into `app/data_root.py` and `app.paths` re-imports them, which converts the one
  stdlib job that deletes: `retention-sweep.py` now resolves by rule 3 in a
  sandbox or a worktree, refuses on an unmarked production root, and prints the
  root in both modes (`tests/test_retention_sweep.py`, five clauses). Supersedes
  the entry below on one point: "rule 3 does not reach the stdlib-only scripts" is
  no longer true of the sweep — it still names the five stdlib readers above,
  which reach the live root from any tree and are read-only.
- 2026-09-23 — Checked against `a9f5fef`: the three resolution rules
  and the marker, the nine `${LLOYD_DATA}` keys in `config.yaml`, the
  gate/canary/pytest isolation rows, the delete guard's refusals (probed live: the
  root, a top-level folder, a glob over one, `find` with `-delete`, `rsync
  --delete`, `mv`, `git clean`, an `rmtree` one-liner — a single file stays
  allowed), `vaultwatch`'s thresholds (10 %, 200 files, 900 s, a 20-file top
  dir), the hourly user snapshot timer and the root prune timer, both live, and
  the migration's six steps. Corrected: the `CLAUDE.md` heading quoted above, the
  `desktop/` child `265d597` added, and two claims stated past their coverage —
  rule 3 does not reach the stdlib-only scripts (#1415), and no monitor notices
  snapshots stopping (#1416).
- 2026-10-23 — `stale`, corrected in place (arch review of the whole page). Six
  statements had moved under it: the data-root shadow finding no longer shares the
  code-tree alert heading (#3124, `6730efef`); the stray section said *three* layers
  while numbering four; the live root does now have a child that gets `LLOYD_DATA` —
  the egress window's ON-arm aggregator — so "nothing exports it in production" became
  "nothing exports the *live* root"; the unconverted stdlib jobs are no longer all
  readers, since `quarantine_inert` creates under a hand-resolved root whose guardian
  fallback is a literal absolute path (#3208, filed); the code-graph cache is 691 MB
  rather than ~185 MB, proven by listing a snapshot's empty `code-graph/`; and the
  layout gained `safety/`, `session-cwd/` and `failure-ledger.db` (#3209, #3210 filed).
  Supersedes both entries above on one point each: "the five stdlib readers … are
  read-only" and "rule 3 does not reach the stdlib-only scripts" were both true of the
  set as it stood, and neither describes it now. Left as written after checking: the
  three rules and the marker, every isolation row (`_child_env` on all calls,
  `live_data=True`, `canary_env`, conftest's mkdtemp, `HOME_LINK_SKIP`), the nine
  `${LLOYD_DATA}` keys, each threshold (10 % / 200 files / 900 s / 20, `INERT` 600 s,
  scratch horizon 24 h, snapshot poll 900 s and limit 3 h, stray poll 3600 s), the
  48-hourly + 14-daily prune, both timers live with the newest snapshot 21 minutes old,
  the five journal kinds and `actionable_by`'s two values, the inert-move conditions,
  and `data_root_shadows` raising rather than answering `[]`.
- 2026-11-24 — `stale`, corrected in place (arch review of the whole page). Five
  statements had moved under it since 10-23, all of them landings the page had not
  absorbed: the guardian's two stdlib readers are converted (#3208, `c1760353` +
  `f444aa51`), so the unconverted set is four and one of them — `livekit_worker.py` —
  writes (filed #4531); the snapshot-age check no longer stays quiet under a standing
  data trip, it re-routes to an `error` readout (#4360, `e2de4c3f`, after nine hours of
  silence on 2026-11-19), and whether `error` is enough for an outage past the bound is
  OWED and unfiled here (this review could file one item); `datawatch.py clear` now reports the halt and the pool pause its trip left
  standing and wins the race with a tick in flight (#4368, `d9d003db`); the
  `empty-db-created` kind is no longer 0-byte-only (#3567 — a schema-only database with
  bytes is measured by the same probe); and `KGStore` refuses an absent path in the data
  root, so the "provisions by design" sentence that explained the 81,920-byte stray is now
  past tense and the refusal is written in beside the four layers it does not join.
  Re-measured: `code-graph/` is 1.5 GB, not 691 MB, and nothing bounds it by size. Left as
  written after checking: the three rules, the marker and `DataRootMissing`; every
  isolation row; each threshold (10 % / 200 / 900 s / 20, `INERT` 600 s, scratch horizon
  24 h, snapshot poll 900 s and limit 3 h, stray poll 3600 s); the 48+14 prune, both
  timers live with the newest snapshot 35 minutes old; the five journal kinds and the two
  watched data-home directories; the nested-subvolume claim, proven by listing a
  snapshot's empty `code-graph/`; and `protected_roots()`' coverage of the data roots.
- 2026-12-24 — `stale`, corrected in place (arch review of the whole page). The
  `## Layout` block was materially incomplete: `assistant/`, `autonomy-monitor/`,
  `delivery/`, `errands/`, `personal/`, `watches/`, `egress-arms/` and `scheduling/`
  had appeared since 2026-11-24 and were not listed. Added them and noted that the
  list is a snapshot, not an exhaustive inventory, with `app/paths.py` as the
  authoritative declaration. Re-measured `code-graph/`: 2.4 GB, not 1.5 GB. Filed
  #5402 for the layout drift. Left as written after checking: the three rules and
  the marker and `DataRootMissing` (`app/data_root.py`), every isolation row, each
  threshold (10 % / 200 / 900 s / 20, `INERT` 600 s, scratch horizon 24 h, snapshot
  poll 900 s and limit 3 h, stray poll 3600 s — all confirmed in
  `agent-services/guardian/policy.py` and `datawatch.py`), the 48+14 prune
  (`prune-data-snapshots.sh` header), both timers live, the five journal kinds and
  the two watched data-home directories, the nested-subvolume claim, and
  `protected_roots()`' coverage of the data roots. `ITEM_4531_BLOCKED_READER` has
  no definition in `tests/test_data_home.py` (only comment references) — the doc's
  claim that it is retired is correct.
