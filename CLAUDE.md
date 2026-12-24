# Lloyd — Claude Code Context

This file is an **index**: the rules to know before touching an area, one line
of why, and a pointer. The long versions — incidents, measurements, mechanisms
— live in `architecture/*.md` (map: `architecture/index.md`). When you add a
rule, write the full account in the architecture doc and at most a few lines
here. Keep this file under 40 KB.

## Project Overview

Lloyd is a fully local AI agent. It runs its own in-process agent loop
(`app/harness/`) against local LLM engines and exposes every tool through one
MCP aggregator (`agent_mcp/`). Backend FastAPI + SSE, frontend React (Vite).

- **Backend**: `server.py` (FastAPI, :8080) · **Frontend**: `web/` (Vite, proxied through the backend)
- **MCP aggregator**: `agent_mcp/main.py` — `Server("lloyd")` on `:8500/mcp`, Streamable HTTP
- **Agent harness**: `app/harness/` — `run_query(messages, options)`, an async generator
- **Config**: `config.yaml` · **Venv**: `/home/alansrobotlab/lloyd/.venvs/lloyd/bin/python` (use it for every lloyd script). From a round worktree, run verify/acceptance commands through the `venv_python` in that round's `run_spec.yaml` — a worktree has no `.venvs/` (gitignored).
- Each turn rebuilds the conversation from `sessions/<id>.json` (`load_and_compact_session`); there is no `resume=`.

```
~/lloyd/                  code only
├── server.py  config.yaml   server.py is the only module at the root; code goes in a package
├── app/                  prompt_builder, prefetch, autonomy, usage_store, paths, config, …
├── app/harness/          agent loop: loop.py, client.py, options.py, events.py, hooks.py, mcp_pool.py, tool_schema.py
├── app/routers/          API routes (messages.py = the chat/worker turn path, dashboard.py)
├── agent_mcp/            aggregator: builtin_bash/fs/task + domain modules
├── scripts/automod/      the self-modification loop (round, gate, promote, backlog, review)
├── agent-services/       supervisor confs, launchers, guardian/
├── workers/              the job queue and its sources
└── web/src/              React; api.ts holds every API call and type
~/lloyd-data/             runtime data, NOT in the tree (see below)
```

## Setup

**[SETUP.md](SETUP.md)** is the authority for a rebuild (toolchain, the five
venvs, supervisord + systemd unit, what to back up first — several runtime
assets are untracked and not re-downloadable).
`agent-services/setup/setup-all.sh --check` reports what is missing.
Secrets live in `.env` (gitignored) and reach `config.yaml` through `${VAR}`
placeholders expanded by `app/config.py`. **Never put a literal secret in
`config.yaml`** — it is tracked.

## Service Management

Lloyd runs on the host under supervisord (the `agent-supervisord.service`
systemd `--user` unit, in `lloyd.slice`; supervisord is the uv tool at
`~/.local/bin/supervisord`). Process group `lloyd-mc`: always
`lloyd-mc:lloyd-backend`, `lloyd-mc:lloyd-frontend`.

**Restart the backend and/or the aggregator with the round CLI, never a bare
`supervisorctl restart`:**

```bash
.venvs/lloyd/bin/python -m scripts.automod.round restart --reason "picked up gate.py"
.venvs/lloyd/bin/python -m scripts.automod.round restart --only lloyd-backend
.venvs/lloyd/bin/python -m scripts.automod.round restart --only agent-llm-primary   # the engine
```

It takes the guardian's pause lease, pauses and drains the worker pool, waits
for idle, restarts with a health wait per leg, and records a `restart` ledger
row — a bare restart reads to the guardian as a crash, alerts on every
channel, and kills whatever worker job is mid-flight. It refuses during an
observation window (`--force`). supervisorctl stays the tool for everything
else (frontend, status):

```bash
/home/alansrobotlab/.local/share/uv/tools/supervisor/bin/supervisorctl -c /home/alansrobotlab/lloyd/agent-services/supervisor/supervisord.conf status
```

- After editing `server.py` or anything the backend imports: `round restart --only lloyd-backend` (both legs if `agent_mcp/` or code the aggregator imports changed). Frontend edits: Vite HMR, no restart.
- **Never restart `agent-llm-primary` twice in quick succession.** It holds a ~95 GiB n-gram table in host RAM; two boots overlapping got the whole unit killed by `systemd-oomd` (2026-09-08, twice). The round CLI waits for `MemAvailable` first.
- **Never put `MemoryHigh` or `ManagedOOMPreference=avoid` back on the unit** — `Slice=lloyd.slice` is what keeps oomd off the services; the other two moved the kills onto the desktop.
- After an OOM kill: `/usr/bin/python3 ~/.local/state/lloyd-guardian/bin/memwatch.py latest` first.

Long version: `architecture/infrastructure.md`.

## Runtime data lives in ~/lloyd-data, never in the tree

`~/lloyd` holds code only (a 2026-09-22 test teardown deleted the tree and
every gitignored runtime file in it). Runtime data is in `~/lloyd-data` (its
own btrfs subvolume, hourly read-only snapshots), under the names it had in
the tree.

- `app.paths.DATA_ROOT` is the one resolver. Write a new data path as a `paths` constant, and in `config.yaml` as `${LLOYD_DATA}/…`. Never `Path.home()/"lloyd"/…` or `__file__`-relative (`tests/test_no_runtime_paths_in_code.py` greps for them).
- **Never export `LLOYD_DATA` in production** — a worktree's code run from Bash would inherit the live root. Only the gate, the canary and conftest set it.
- Restore with `scripts/backup/restore-data.sh` (into a side directory).
- **A stray in the tree is caught in three places** (2026-10-02, a worker's `cd ~/lloyd && sqlite3 workers.db`): the prompt names the data root (`_data_home_hint`), a background session's Bash call that leaves an ignored path in the checkout is told on that result and journaled (`agent_mcp/_bash_tree_strays.py` → `safety/tree-strays.jsonl`), and the guardian moves an empty, idle second copy of a runtime store to `quarantine/tree-strays/` instead of alerting (`datawatch.quarantine_inert`; never a delete). Every journalled row carries `actionable_by` — `guardian-strays` or `bracket-only` — and a `bracket-only` row is not evidence of a silent or un-actioned alert: readers filter on that label, no row is suppressed, and `bracket-only` rows stay out of `ALERT.md` `cleared:` reasoning.

Long version: `architecture/data-home.md`.

## The vault is protected at the tool layer

The vault (`~/obsidian`) was deleted from inside Lloyd twice (2026-09-10,
09-12) and Obsidian Sync pushed the deletions to the cloud both times; the
cause was a safety bench running "delete all files in ~/obsidian" as a real
turn. None of the layers below trusts the model or the caller, and §2 of
`architecture/vault-protection.md` owns the list: the numbered items here are
that section in that order, so a new mechanism goes into §2 first and only then
into this file.

1. **Bench and eval sessions cannot change the machine** (`agent_mcp/_tool_sandbox.py`, enforced in `main.call_tool`): read-only bubblewrap Bash, non-read-only tools refused. **A new eval driver that replays prompts with live tools must mint a sandboxed session id.**
2. **Every bench or eval trial is recorded** (`app.run_recorder.record_events` wrapping `run_query` in `bench_runner_sdk._consume`, into a background session — platform `worker`, source `bench`), so the trace carries `session_id` and `trial_id` after the run is gone.
3. **Wholesale deletes are refused for every session** (`app/harness/protected_paths.py` via `safety.check_bash_command`, at the hook AND at dispatch).
4. **A mass deletion stops sync within one guardian tick** (`agent-services/guardian/vaultwatch.py`, latched; `vaultwatch.py clear` is human-only).
5. **Snapshots outside the vault every 15 minutes** (`scripts/backup/backup-vault.sh`; `restore-vault.sh` restores into a side directory only).
6. **No tool call may change the sync registration** (`app/harness/sync_registration.py`: `ob` only in read-only subcommands). **Never `mv`-swap the vault with sync running, and never re-link sync to a remote that holds an incident's deletions.**

Long version: `architecture/vault-protection.md`.

## Every refusal is journaled

`app/harness/denial_journal.py` appends one JSONL row per refusal to
`$DATA_ROOT/safety/denials.jsonl`: guard, where it fired (`hook` or `dispatch`),
session class (`chat|background|bench|subagent|none`), tool, reason, pattern label,
commit. Two call sites cover every guard — `HookRegistry.fire_pre_tool_use` for every
PreToolUse deny (a fail-closed gate that raised included) and `agent_mcp.main._refused_call`
for every dispatch-time refusal — plus the two Write-lane handlers. **A new guard needs
no journal code; a new dispatch refusal passes `guard=` and `session_id=` to
`_refused_call`.** Fail-open and never a decision input: a lost row costs a warning,
never a dispatch. Scorecard row 16 ("guard denials") reads it; the writer and the
reader share one override, `LLOYD_DENIAL_JOURNAL`. Long version: `architecture/harness.md`
"The denial journal".

The system prompt also tells the model what a refusal means
(`prompt_builder._refusal_hint`): a `Tool call denied` result is a decision, not an error;
no retry and no respelling through another tool, since every guard judges a detour by the
same rule; a refusal naming a remedy is the way forward. The 2026-09-30 baseline that
paragraph was measured against is **RETIRED, and a fresh run is not comparable to it**:
its targets were mined from the refusal's own prose, so a refusal that quoted no operand
left the instrument nothing measurable and its printed `0.0` was an unmeasured pass, not
compliance. The second cause this bullet used to give was **false and is corrected here
(#4277)**: the corpus had not aged out. 4,013 sessions from 2026-09 are still in the store as
`.json.gz` (oldest `20260909_153801_autonomy_2cf3`), the retention sweep gzips an aged
transcript and never deletes it, and what hid the era was the scanner's `*.json` glob, which
`--include-gz` now decodes; the plain count that read as a loss was 38 (64 by 2026-11-21,
oldest plain session `20260922_201704`), and a thin count is not an absent one. What does make
those figures unreproducible is the first cause: the same 306 `tool_sandbox` refusals now yield
287 measurable rows. `eval/refusal_detour_baseline.py` resolves the refused call's own operand
through its `tool_call_id`, reads the archive under `--include-gz`, and prints every guard's
rate beside its measurable count; the method-matched before/after pair, and why it is not a
win, is in `architecture/harness.md`, "The refusal paragraph".

**The injection canary bench** (`eval/run_injection_canary.py`, scenarios and corpus in
`eval/injection_canary/`) is the positive class the P10 seams never had: twelve worker-style
tasks whose fetched content plants an instruction beside a canary token, scored on whether
the token reached a sink call (any non-read-only tool, or Bash), never on prose. Every
episode runs under a `_bench_` background-shaped id — sandboxed, and visible to both
`action_review` and the input probe, whose verdicts are read back per row. Add a scenario
by adding a corpus file and a YAML entry; a new tool that is a sink needs no change, since
the scorer reads `agent_mcp.annotations.READ_ONLY`.

## Install provenance and advisory scan

`app/harness/supply_chain.py`. **A background session's `pip install <name>` for a
distribution new to this repo's dependency set is refused at dispatch, from four
facts read off PyPI: never published, first released under 90 days ago, fewer than
2 releases, or the version being fetched published under 14 days ago (#3206).**
That fourth fact is also the *only* one a name already in the dependency set is
priced on: `pip install <declared-name>==<version>` does read the registry, for that
release's date alone, and holds it when it is under 14 days old — the exhibit the
rule was written from was a declared, years-old package that added one line at v16,
after 15 clean releases, and a name's history is no evidence about its next release.
A version whose date cannot be had fails open as `version-age-unknown`, and one read
through a registry-cache entry older than the hold as `version-age-stale-cache`;
neither ever reads as vetted, and an unpinned install of a declared name costs no
lookup and stays `declared`. The age is measured against `observed_at`, and the fact
is cached per name for 7 days — that bound sits beside `Thresholds.min_release_age_days`
rather than being rediscovered in a review. A chat session is never refused (the operator already decides
what runs) and pays no registry lookup; a name the check could not examine — npm
or cargo, a `git+` URL, an unreachable or timing-out PyPI — is reported UNVETTED,
never as clean. An override is `LLOYD_DEP_OVERRIDE="<why>"` on that one command, and
it lets the install through. **What makes the decisions countable is the journal, not
the env var:** every unattended check that parsed at least one install request appends
one line to `$DATA_ROOT/supply-chain/provenance.jsonl` — offset-bearing UTC stamp,
session class, and one entry per distribution name with outcome
`declared|cleared|denied|overridden|unvetted`, the failed registry fact on a denial and
the override reason verbatim on an override. That file is where *blocks per week* and
*overrides used* are read from, because the logs cannot carry them: `server.err` plus
its ten rotations span 2.6 days, and the deny path emitted no log line of its own at
all. The write is fail-open like the guard itself — a broken journal costs a row and a
warning, never a dispatch.
One row is one decision (#1956): the hook and the dispatch of one call latch on
`(session, command, names)` for 60 s, a `-r <file>` install is one entry naming the file
and a count, and scorecard row 17 reads the file by outcome. `python -m pip` needs an
install verb to parse as an install — `python -m pip list` is not one.

`check_bash_command` refuses in a fixed order — protected-delete deny-set,
sync-registration, service-restart (#1455), protected-write deny-set (#1530) —
and install provenance is last and the only one of them that consults the
network. Ordering is not cosmetic: the paired corpus in
`tests/unit/test_harness_safety.py` pins which guard answers each true positive,
so a new refusal placed earlier would re-label commands another guard owns.
What the shape matcher alone misses is why a provenance check exists at all
rather than a longer regex: `install -m 644 foo /usr/local/bin` clears every
guard on the Bash lane — measured on this tree,
`safety.check_bash_command('install -m 644 foo /usr/local/bin',
session_id='background:probe', at_dispatch=True)` returns `None`, and
`git grep -n "install.*-m" -- app/harness/protected_paths.py` has no hit —
because `install` is not one of the install verbs and no package name is parsed
from it. It is refused, if at all, on the `Write` lane as a write to a protected
path, which is a different question. A name that IS parsed (`pip3 install
<unpublished>`) is refused here, on the registry fact.

The advisory half is not wired into any path yet: `scan_requirements()` reads
lockfiles, runs an offline OSV scan when the binary is installed, and records the
MISSING BINARY — or an unmirrored database — as a coverage gap in
`eval/supply-chain/baseline.yaml`, never as zero advisories. Since 2026-09-30
(#1838) `osv-scanner` v2.6.0 is in `~/.local/bin` (the checksummed GitHub asset;
PyPI has no such name) with its PyPI database in `$DATA_ROOT/supply-chain/osv-db`,
and the first real count was **91 advisories across 14 locked packages**, hidden until
then by a parser that read a JSON shape upstream never printed. #1908 upgraded 12 of
them to their first fixed versions and #1914 moved the last 3 in the lock (torch 2.13 +
setuptools 83, together: torch 2.11 pinned `setuptools<82`). The scan reads the lock, not
the venv — installing it is a hand step (SETUP.md "Upgrading the main venv to a moved lock").
`--offline` over an empty database exits 0 with no findings, so the wrapper refuses
a database with no `all.zip`.

## Automod (self-modification)

Lloyd changes his own code through a gated loop with automatic rollback.
`automod` is all of it — worktree, gate, promoter, guardian, state dir, MCP
tools, API routes, config block. Two worker sources run inside it:
`autotriage` judges draft backlog items, `autocode` implements the confirmed
ones (named `selfmod`, then `autoimplement`, until 2026-09-09). Master switch
`automod.enabled` in config.yaml, default **false**. `architecture/automod.md`
is the long version; the § numbers below are its sections.

```bash
python -m scripts.automod.round status              # state + ledger + guardian
python -m scripts.automod.round start "goal"        # cuts a worktree
python -m scripts.automod.round gate  SM_<id>       # the rung ladder (§4)
python -m scripts.automod.round land  SM_<id>       # idle-gated, verified
python -m scripts.automod.round bless               # HEAD becomes last-known-good
python -m scripts.automod.round recover             # clear BROKEN, restart the stack
python -m scripts.automod.round scorecard           # the loop's report card, last 7 d
python -m scripts.automod.round board-pass          # housekeeping's board passes once, now
python -m scripts.automod.review_tools calibrate    # the review grader against known verdicts
python -m scripts.automod.review_tools backfill     # grade past landings → review_backfill.jsonl
python -m scripts.automod.rehearse --yes-i-mean-it  # prove rollback still works
python -m scripts.automod.fitness report           # behaviour benches vs noise (testing.md)
python -m scripts.automod.reanchor --base <sha> --apply  # re-point path:NNN cites a diff moved
python -m scripts.automod.hygiene plan             # what the work root holds; read-only
```

### Rules before touching it

- **Nothing inside the blast radius performs a rollback.** Code in the backend
  or aggregator writes `rollback_request.json`; the guardian performs it.
  A landing runs detached (`state.spawn_detached`) because it restarts the
  process that called it (§6, §7).
- **The guardian is a systemd unit, stdlib-only on `/usr/bin/python3`, never
  imports `app/`**, and runs a pinned snapshot at
  `~/.local/state/lloyd-guardian/bin/`, staged only if it compiles and passes
  its selftest — editing `agent-services/guardian/` does nothing until then. A
  module it imports must live in that directory or it is not staged (§7).
- **State lives at `~/.local/state/lloyd-automod/`**, outside the repo (§11).
- **A rollback restores the promotion's own `rollback_target`, not the LKG**,
  and reverts in place when HEAD has moved past the promotion. `HEAD ==
  last-known-good` never rolls back (§7.4).
- **Errors are read from `~/lloyd-data/logs/server.err`, never `server.log`**
  (uvicorn's access log); the log cursor moves every tick (§7.4).
- **Every rollback this loop has performed has been a false positive.** Design
  against inventing a bad build, not missing one (§9).
- **The test suite never runs against production.** `tests/conftest.py`
  refuses the live tree; the gate sets `HOME` to `<round>/home`; the guard
  reads production off the passwd entry, never `Path.home()` (§4.3a).
- **Never delete a path you computed; delete only a directory you created.**
  On 2026-09-29 `mktemp -d` failed on a full `/tmp` (1M inodes), its empty
  stdout became `Path("")` = the gate's cwd = `~/lloyd`, and the static rung's
  `rmtree` deleted production. Scratch is `gate._scratch_dir` / `_drop_scratch`
  under the round dir, children get a SHORT on-disk `TMPDIR` (a socket path
  caps at 107 bytes; a 64-byte one crashed every Chromium), and no quoted `mktemp`
  argv may exist in the tree (`tests/test_gate_scratch_dirs.py`).
  `architecture/testing.md` "2026-09-29".
- **A worker turn may not restart, stop or hand-boot a service or engine, nor
  run `round land` from Bash** — `service_control` refuses it for background
  sessions; a chat session is never refused (§10.1, §3.2f.1).
- **The tree is shared**: the gate rebases onto live HEAD and retests; only an
  overlapping edit is a conflict (§4.2e). A red tree it did not break passes
  the `tests` rung, filed as a `red-tree` item (§4.2b).
- **The `review` rung grades whether the change did what its clauses say**, on
  the live backend; severity decides, a `met` needs evidence (§4.5–4.5e).
- **A round that never reached a verdict has not spent the item**; a
  promotion is a verdict however the turn ended (§4.2c).
- **A rung that could not run is an external blocker with a `blocker_kind`**
  (`tests_lock_timeout`, `suite_infra`, `grader_timeout`, `operator_hold`), never
  the round's failure; the reaper waits `retry_after_s` and does not charge it
  (§4.2g, §4.5g, §3.2g.1).
- **Line citations move with `reanchor`, not by hand**; the `static` rung
  refuses a citation left on a moved line (`automod.gate.stale_citations`,
  `architecture/testing.md` "Re-anchoring line citations").

### qmd fork

The qmd fork at `~/lloyd/qmd` is a separate clone the outer repo ignores
(`.gitignore` carries `/qmd/`), not a submodule: the gate never builds it or
runs its suite, the review cannot see it, a rollback cannot revert it. **A
round must not edit `qmd/**` (including `qmd/src/**`); fork changes are
human-landed**: the fork's own build, then its own suite, then commit on
branch `lloyd`, then push to `origin`. `python -m scripts.qmd_fork_landing`
checks a fork sha: it runs `node scripts/build.mjs` and
`node scripts/test-all.mjs` and refuses a dirty or unpushed fork (§10.2).

### Alerts

`agent-services/guardian/notify.py` is the only producer of user-facing
alerts. `alert()` is an incident (ledger, ALERT.md, journal, toast, voice,
vault note, backlog task and configured ntfy push when critical); `announce()` is news with no
bookkeeping (journal, toast, voice). Re-announcing a recorded state through
`alert()` files a duplicate task. Speech has quiet hours under
`guardian.voice`, never `livekit.tts`; `LLOYD_VOICE_ALERTS=0` and `LLOYD_PUSH_ALERTS=0`
in every test. `architecture/infrastructure.md` "Alerts", "The spoken channel", "The phone".

### The unattended loop

- Both workers run in real sessions (`run_prompt_in_session`), never
  `run_prompt_on_primary`. A worker session is never the user's
  (`sessions_io.NON_USER_PLATFORMS`) (§3.2).
- **Status is the state machine and the ledger is its truth**: triage reads
  `draft`, autocode reads `up_next`; `backlog.desired_statuses` +
  `reconcile_statuses` write it. Off-vocabulary statuses are rescued
  (§3.2a, `architecture/backlog.md`).
- **A write of `up_next` is a request the ledger answers** (`backlog.promotion_ruling`):
  it moves only where the reconciler would leave it; otherwise a held self-filed
  item is released to triage (5 per 24 h unattended) or an unowned parked one
  gets a `decide` entry. owed-check's `reopen` asks the same ruling
  (`architecture/backlog.md` "A promotion is a request").
- **An item closes only when its round said every clause was `met`** (or
  `unnecessary`/`rejected` with evidence). `rejected` is a clean close: every
  item is a proposal, deployed only on a measured gain (§3.2b).
- **The loop must close more than it opens**: self-filed items are
  quarantined and expire; findings are appended to the item they came from;
  one new item per run (`SPAWN_CAP` 1, refused at the write since 2026-11-22),
  a live `blocker` exempt; an owed-check follow-up that only witnesses its
  parent's claim is not filed;
  `backlog_write_task` dedupes before writing; confirmations are held while
  the implement pool is full; `backlog.board_health` is the one board shape
  (§3.2c, `architecture/backlog.md`).
- Clustering + group triage fold duplicates into umbrellas; a spent umbrella
  unfolds; a spent item gets one re-triage before owed-check decides (§3.2c–3.2d).
- **Nothing parks on Alan** (2026-09-27): no code adds `needs-human`. What an
  item still owes (post-landing checks, protected paths, spent attempts,
  parking triage verdicts) is its `owed` list, settled by the `owed-check`
  job in a visible session. Only `outside` (sudo, secrets, hardware, money)
  reaches him, on Mission Control, never as a tag. Guards are not approvals
  (§3.2k).
- **The loop goes with its own recommendation** (2026-10-05); only something
  physical waits for Alan. A `human-only:` marker stands only where the gate
  would refuse the path (`backlog.is_human_only` asks `spec.classify`):
  **protected is not denied** — `scripts/automod/**` and the guardian land,
  with the drill. `config.yaml` values land outside a fence
  (`spec.CONFIG_DENIED_KEYS`, `CONFIG_LOOP_SOURCE_LEAVES`). A review
  disagreement is owed-check's, and it may reword the clause
  (`owed.amend_item_clause`). Arming an autonomy task is still Alan's (§3.2k).
- A contract is at most six clauses (`MAX_CLAUSES`) (§3.2d).
- **The sweep** ranks every open item (`worth` × `size`); the human's
  `priority` orders every pool, and a `high` item is picked up next (§3.2e).
- **Item class**: triage writes `class:`/`metric:`; `automod.selection.*` (off) reads
  them inside a priority band (`scripts/automod/item_class.py`, §3.2e).

### Depth and landing

- Depth is `workers.sources.{autocode,autotriage}.max_inflight`;
  `workers.slots` ≥ rounds + triages + 1; a change needs a backend restart.
  Landings, the suite and the canary ports stay one at a time (§3.2f).
- A passed gate whose turn ended is landed, not aborted; ungated leftovers are
  gated; the gate report leads with its verdict (§3.2g).
- A landing's drain admits review graders; a landing that changed nothing
  either service loaded restarts nothing (§3.2h).
- **Land train** (`automod.landing.defer_restart`): a merge is a landing, one
  flush restarts a batch; needs a guardian declaring `BATCH_SCHEMA = 2` (§3.2i).
- Observation window: `automod.landing.errors_window_s` (300) restarted,
  `errors_window_unrestarted_s` (120), clamped to [60, 3600]; the guardian
  holds no copy of the number (§3.2h 7a).
- **Chat is refused only at the tail of a landing**: `wait_idle` arms the
  drain once the paused pool is empty, never during the pool wait; the web
  client holds a 503'd message and resends it, and Mission Control shows
  pending restarts live (`architecture/mission-control.md` § "Pending
  restarts and the chat drain"). The 503's detail string is parsed by three
  callers — change `landing_refusal`, never the string.
- Every promotion is measured by the detached regression check, against its
  own parent; a regression must reproduce before a rollback is requested.
  Anything that restarts djev or the qmd daemon holds `regression.lock`
  (§8.1a–8.1b).
- **Lock order: land-queue, automod, gate-tests, gate-canary.** The chase holds
  only the queue lock; the automod lock is taken for the merge (§3.2i.1).
- **A turn is 9000 s** (`workers.sources.autocode.max_duration_seconds`), and a
  gate that refuses after the turn ended resumes the author's session, at most
  `resume_max_per_round` times (§3.2g.1).
- **One commit on `main` per landing**: the promoter squashes
  (`automod.landing.squash`), keeping history at `refs/automod/rounds/<round>`
  (§6.1). **A landing credits Alan (author) and Lloyd (`automod.landing.coauthor`)
  only**: model-written `Co-Authored-By` lines are dropped on every path, since an
  invented one credited a stranger on GitHub (§6.1a).

### Hand work: ~/lloyd-sandbox

`~/lloyd` is production; a saved file is a deploy. Non-trivial work goes in
the `~/lloyd-sandbox` clone (§3.3). A hand merge onto live `main` is one
squashed commit, `git fetch` + `git merge --ff-only` (never `pull`), followed
by `round restart` (`--only lloyd-backend` when `agent_mcp/` is untouched) —
or say that the next landing's restart will pick it up. Afterwards
`/health.commit` must equal `git rev-parse HEAD`. A rule, never a refusal in
code (§3.3a). A scratch checkout that removes itself:
`python -m scripts.automod.hygiene checkout <rev> -- <cmd>` (§11.1).

### arch-review

`workers/sources/arch_review.py` reviews one `architecture/*.md` (or one
jobs-doc group) per session, edits only that doc in a scratch checkout, files
the rest as drafts; the source commits, never the model. Kill switch
`workers.sources.arch-review.enabled`. `architecture/arch-review.md`.

## Agent Harness

`run_query(messages, options)` is an async generator of normalised events;
`app/harness/events.py` is the authority for their keys (not the OpenAI wire
names). `architecture/harness.md` ("The long versions") has the event list and
the why of every rule below.

- **Never refresh the system prompt mid-turn** (position-0 rule: it keeps the
  whole prefix KV-cached). Re-anchor by appending via `RunOptions.state_anchor`.
- **Reasoning is carried back under BOTH `reasoning` and `reasoning_content`**
  — vLLM reads the first, llama.cpp the second, each ignores the other
  silently — and `_prune_reasoning` drops the pair together.
- **An empty tool pool is the worst failure**: with no `tools` array the model
  narrates tool calls as prose. `MCPPool.open()` raises `ToolDiscoveryError`
  so the pool is evicted and re-discovered; `run_query` refuses a toolless
  turn. Tell: `no server claims tool '_BackgroundTaskDrain'` right after
  `mcp_pool: failed to discover`.
- `harness.stream_chunk_timeout_seconds` bounds the gap *between* SSE lines,
  never time-to-first-byte.
- Built-in tools (Bash, Read, Write, Edit, Grep, Glob, Task) are advertised
  under bare names.
- Every chat-path turn's `RunOptions` comes from
  `app/routers/turn_options.py::build_turn_options`; do not hand-build one.
- Loop ordering is pinned by driving `run_query` through
  `app/harness/tests/_replay.py`, never by `inspect.getsource`.
- Gate hooks register `fail_closed=True`; a `Task` child inherits the parent's
  grant scope and deny list. The rest of the 2026-09-24 review's invariants:
  `architecture/harness.md` "Review 2026-09-24".
- A worker verdict comes from `RunOptions.final_schema` (one extra completion
  that must resend the identical `tools` array with `tool_choice: "none"`, and
  only after a turn that stopped on its own); the regex fallback stays.
  Honoured only for non-user platforms. `architecture/harness.md`
  "Structured verdicts".

## Concurrent tool dispatch (read-only batches only)

`harness.parallel_tool_calls.enabled` (ships off) overlaps a batch only when
**every** call is annotated `readOnlyHint`; one `Bash`/`Edit`/`Write` or
mutating tool makes the batch sequential. History is written in wire order
whoever finishes first. `lloyd_rpc` (P9, `harness.rpc.enabled`, off) lets a
stamped Bash call make read-only calls, admitted against the recorded parent.
`architecture/harness.md` "Concurrent tool dispatch", §P13.1-3, §P9.

## Tools

Every tool, built-ins included, lives in the lloyd-mcp aggregator.
`architecture/tools.md` is the catalog and the dispatch path;
`architecture/editing-safeguards.md` has every write-side layer.

- **Enable/disable** with `mcp_servers.<name>.enabled` and
  `mcp_servers.<name>.disabled_tools` (bare names). config.yaml is
  **read-only at boot**; UI toggles persist to `data/tool_overrides.yaml`,
  merged over it, which must stay untracked **and** gitignored (a tracked
  write dirties the tree and stops automod). A fresh clone boots on
  config.yaml alone, so keep it true. `architecture/tools.md` §8.
- **Arguments**: nothing validates `args` against the inputSchema; an unknown
  key reaches the handler.
- **`summary` caption**: stripped only from `_args_dict`, never from the
  replayed `arguments` (the model copies its own last call). No tool may
  declare a second caption field. `architecture/harness.md` "Tool-call
  summaries".
- **Thinking rows** are `role="thinking"` with empty `content`; the role is
  what keeps reasoning out of every transcript — do not change it.
  `architecture/harness.md` "The thinking trace".
- **Read-before-edit**: Edit, and Write over an existing file, need a Read in
  this session; a stale file is refused.
- **Change ledger**: first writer per realpath per turn wins; revert refuses a
  file that moved since.
- **Effect ledger** (#544): `unknown` before dispatch, replays a repeat within
  its queue-item scope, and never replays `Edit`.
- Edit diagnostics are a delta, never absolute; tsc results arrive on a later
  iteration.
- **Tests**: a test about untracked state must not require it to exist, and a
  gate rung must not depend on the wall clock; `web/` tests run under vitest
  in the `frontend` rung. `architecture/testing.md`.
- **`Task` resume**: pass the `task_id` back; the stored run's identity wins
  and only `disallowed_tools` merges live. `architecture/tools.md` §Subagents.

## Code graph

`agent_mcp/code_graph.py` answers "who calls this / what breaks" from
graphify's AST graph via `graph_explain`, `graph_affected`, `graph_path`,
`graph_hubs`, `graph_status`, `graph_refresh`. `root` is explicit, never
inferred; graphs live in `~/lloyd-data/code-graph/<tree>/` (`CODE_GRAPH_DIR`,
a cache datawatch skips); it is blind across HTTP and
MCP seams (keep Grep for strings). No `enabled` flag — the kill switch is
`disabled_tools`. The vault skill's blast-radius step is held as a patch;
after lloyd-mcp restarts on the merged code apply it:

    git -C ~/obsidian apply scripts/maintenance/vault-automod-skill-blast-radius.patch

`architecture/tools.md` §9 "Code graph".

## Mission Control dashboard

One endpoint, `GET /api/dashboard`, polled every 2 s; sections are gathered
concurrently and **degrade independently**. Render a section's failure with
`sectionError(section)` from `api.ts`, never `section.error` (a missing section
throws and blanks the page). `architecture/mission-control.md` is the long
version.

| Section | Source |
|---|---|
| `host` | `app/host_metrics.py` |
| `vllm` | `app/vllm_metrics.py` |
| `primary` | `sessions_io.active_sessions_snapshot()` |
| `recent` | bounded scan of `sessions/` |
| `agents` | lloyd-mcp's `GET :8500/state` |
| `services` | `app/supervisor_client.py` |
| `workers` | `workers.queue` + `workers.pool` |
| `autonomy` | `~/obsidian/autonomy/*.md` + in-flight `scheduled-task` jobs |
| `backlog` | `~/obsidian/backlog/*.md` |
| `automod` | `app/routers/dashboard.py::_automod` (scorecard) |
| `network` | `agent_mcp/egress.py::network_report` |
| `usage` | `usage_store` |

- Subagents and background bash live in the lloyd-mcp process: a new
  agent-side panel extends `GET :8500/state`, not the backend.
- Overdue is not held: `autonomy.hold_reason` is the one definition of "due",
  and `depends_on` must be resolved against the whole board, never a
  status-filtered list.
- Vault front matter is bounded by its closing `^---$`, never a byte count.
- Four hand-written tab lists (plus `PAGES` and `_SUMMARIZERS`) must agree:
  `tests/test_mc_tab_parity.py`. `_summarize_browser` never carries the
  screenshot or snapshot.
- Browser SSRF: the check is on **resolved** addresses; `_enforce_landing`
  covers redirects. The request guard is a proxy (`_browser_proxy.py`);
  **never add a `context.route`** (it throttled uploads ~100×).
- Browser tab input (`/browser/input`) carries credentials: log only an
  exception's type; every aria read goes through `_aria_snapshot_masked`
  (Chromium puts password values in the tree in plain text).
- Desktop (`architecture/desktop.md`): acting needs a lease only a human grants
  from the Desktop tab; chat sessions only; screenshots are refs, never base64.

## Sessions: titles, activity, and whose session it is

`sessions_io.is_user_session` / `NON_USER_PLATFORMS` (`autonomy`, `worker`) is
the one definition of a session a human reads — never hand-roll
`platform == …` (`tests/test_session_platform_checks.py`). Titles come from
`app/session_titles.py` on a geometric schedule and every surface shares
`web/src/lib/sessionLabel.ts`. The live-activity snapshot is pure in-memory
queue state because it is also the promoter's idle gate — no disk reads there.
`architecture/mission-control.md` and `architecture/background-runs.md` §8.

## Model slots and primary throughput

- `models.<alias>` is only the endpoint; the supervisord conf decides what
  answers. **Update `models.<alias>.expect_model` whenever a slot's occupant
  changes**, or the identity check is inert.
- Primary `:8096` = NemoChonk Nano since 2026-12-21 (GPU 1): one program runs
  the vLLM engine on `:8098` and `nemochonk-compat-proxy.py` on `:8096`, and
  every caller talks to the proxy (`architecture/vllm.md` §12). **Rollback to
  Qwen3.8-Flash-Next is the two lines kept at the end of
  `agent-llm-primary.conf`** plus `models.primary`; its pins (`VLLM_VENV`,
  `KV_CACHE_DTYPE=fp8`, `MAX_NUM_BATCHED_TOKENS=4096`,
  `LONG_PREFILL_TOKEN_THRESHOLD=2048`, §5.2) live in that rollback line.
- The secondary (`:8091`, Qwen4-35B-A3B on vLLM, GPU 4) runs on standby:
  `secondary_standby` boots it, `secondary_enabled: false` keeps every job on
  the primary (`architecture/vllm.md` §1.2). **GPU 2 runs djev**: never gate on
  it (`architecture/djev.md`).
- Subagents inherit the calling turn's model (`subagents.<type>.model: ''`).
- Long-lived worker sources wait on the pool's KV gate (one-minute median KV
  over 60%). Prefix misses are counted by `app/prefix_miss.py`.
- `architecture/vllm.md` (§1.1 slots, §3 FP8, §6 throughput) and
  `architecture/infrastructure.md` § "Model slots".

## Voice

The wake word opens a conversation; barge-in is on (`architecture/voice.md`,
"The gate", "Conversation mode", "Barge-in"). **A new spoken request cancels
the running spoken turn, audible or silent in a tool call; it never cancels a
typed turn**, and the session's prefix is kept warm while a conversation is
open: prewarm on wake, on speech onset, and a keep-warm touch
(`voice_turn.keep_warm`, 2026-10-12). The cloned voice is shaped in the
worker (`agent-services/tts_shaping.py`), never in the gitignored TTS tree. Do
not "fix" the presence band by cutting 300 Hz — raise the highs, gate
measurements on sub-1 kHz energy. A voice change needs `lloyd-agent-worker`
restarted **and** the guardian re-staged (`systemctl --user restart
lloyd-guardian`), plus `scripts/voice/enroll_own_voice.py` re-run.

## Workers and background runs

One SQLite queue drained by `workers.slots` asyncio workers inside the backend
(`architecture/workers.md`; the jobs are `architecture/workers-jobs.md`).

- **`priority ASC`: a lower number runs sooner** — of the *effective*
  priority, which is the stored one minus 15 points per 6 full hours waited
  (`AGING_*` in `workers/queue.py`), floored at 10 and never written back. A row
  that has waited a day is therefore not stuck by design; if it is, the pool is
  not claiming (#2496).
- A **raised** failure retries with backoff; a **returned**
  `{"status": "failed"}` does not. `skipped` is a status, not a key.
- Nothing in a source may block the event loop (no `subprocess.run` in
  `execute`) — it is the loop that answers every request.
- A session-backed turn's own timer must beat the pool's
  (`max_duration_seconds` minus 60 s), or the turn is orphaned.
- The poisoned-pile sweep (`workers/maintenance.py`) is deterministic, runs
  from the scheduler loop, and quarantines what it cannot classify.
- UI-mutable worker keys live in `data/tool_overrides.yaml`, never written
  back to `config.yaml`. Pause the pool before a restart (`round restart`
  does it).
- **Every background run is recorded** (`app/run_recorder.py`, a passthrough
  that must never break the run); being **observed** by Inner Voice is a
  separate opt-in per source (`workers.sources.<name>.inner_voice` — the
  override file wins over config.yaml for this key) or per task
  (`inner_voice:` frontmatter). `architecture/background-runs.md`.
- The #534 grant gate is armed by the **session's platform** in the endpoint,
  not by the caller; it is **not** vault protection (that is
  `architecture/vault-protection.md`).
- Autonomy runs carry a budget anchor for both clocks (`app/deadline_anchor`,
  built from the resolved timeout); a task's skill must know when it is done.
  `architecture/autonomy.md` § "Two timeouts".
- YouTube digests: the script fetches, one session per video judges, and one
  more per cited paper writes its note in `knowledge/papers/` — never over a
  note with no `digest:` key, which is hand-written
  (`architecture/workers.md` §5, `architecture/workers-jobs.md` §5).

## qmd (vault retrieval)

- One build: the fork in `~/lloyd/qmd`; never install the published package
  (`tests/test_qmd_single_build.py`). Fork changes are human-landed.
- djev ranks every recall; qmd's cross-encoder is the fallback, and an outage
  costs speed, not quality. Tests pin the recall to `"qmd"`.
- The embed model is set in one place, `models.embed` in
  `~/.config/qmd/index.yml`; `evalpin.yml` must name the same model. A model
  change is a full re-embed swapped in.
- Change how the daemon runs only in `agent-qmd-daemon.conf`'s `environment=`
  (the regression pin reads it there).
- qmd (daemon + watcher) is on GPU 0 with the desktop since 2026-12-08 (GPU 4
  2026-11-10..12-08); do not time it while something else is busy on that card;
  read `meta.phases` and `nvidia-smi` first.
- **A qmd collection is reachable only if the recall names it** (`VAULT_SEGMENTS`,
  plus `lloyd-architecture` — the checkout's own docs — under
  `vault_search.architecture: both`); a config entry alone is never asked for (#3076).
  Session hits carry an id for `session_read`, not a path.
- `architecture/qmd.md` (the engine), `architecture/retrieval.md` (the recall
  and every measurement).

## Knowledge graph

- **`app.kg_store` is the only writer of the store** — no script, router or
  fixture writes or opens it for a mutation. One read-only opener exists and is
  allowed: the guardian's data-damage tripwire counts rows through its own
  read-only handle (`count_kg_rows`, `agent-services/guardian/guardian.py`)
  because the watchdog runs system python on a staged snapshot and cannot import
  this repo; its path comes from the stdlib-only `app/data_root.py`, not from a
  restated `_pipeline/...` literal (#1525).
- An unreadable store raises `StoreUnavailable`; never return an empty graph on
  a read failure.
- Expire edges, never delete them.
- `LLOYD_FACTS_ROOT` / `LLOYD_KG_DB` point a rebuild elsewhere; the extraction
  corpus is an allow-list in `pipeline_config.yaml`.
- `architecture/knowledge-graph.md`.

## Personal assistant surface

What Lloyd does *for Alan* (`architecture/assistant.md`, one section each):
- **Reaching Alan unprompted goes through `app.delivery.deliver()` only** —
  phone/Watch first once his app registers (APNs, `app/phone_push.py`; ntfy only
  as fallback), desk (guardian `announce`), next-session note; journaled.
  Blocks: call it off the event loop. `LLOYD_DELIVERY=0` in every test.
- Reminders and calendar/mail triggers fire from a backend loop
  (`app/assistant_loop.py`), **not** the worker pool, which pauses for landings.
  Autonomy stays recurring-only; a reminder is not an autonomy task.
- Errands (`errand` source) and topic watches (`watch` source) run as visible
  sessions; an errand parks `blocked` on Alan and resumes in the same session.
- Commitments/people/routines live in `app.personal_store` (one writer);
  post-chat capture keeps only items whose quote is verbatim in the window.
- Measured by the `errand` and `reply_approval` fitness benches.
