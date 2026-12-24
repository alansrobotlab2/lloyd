"""Shared filesystem paths for the Lloyd backend."""

import logging
import os
from pathlib import Path

LLOYD_HOME = Path(__file__).resolve().parent.parent
IS_WORKTREE = (LLOYD_HOME / ".git").is_file()

# The account's home as the passwd entry names it, which `$HOME` no longer does
# inside an automod gate: since 2026-09-22 the rungs that run candidate code set
# `HOME=<round>/home`, a symlink farm whose `lloyd` IS the worktree
# (`scripts/automod/worktree.py::ensure_round_home`). So `Path.home() / "lloyd"`
# names the worktree there, and a reader that falls back to "the live checkout"
# through it falls back to the tree it just found empty. So the rule is that a
# job which wants live data — to read a session, a log, a baseline — reaches it
# through here and not through `$HOME`. Writers use `DATA_ROOT`, which is why the
# sweep's root, not this, is what `--apply` deletes (#1415). "Nothing that writes
# should" was never true of this seam: four jobs write through it deliberately —
# the review grader's session file, the nightly extraction's lock/log/backups, the
# content hasher's index, the tool-override sync — and `architecture/data-home.md`
# names them. What is still missing, and #1415 does not close, is anything that
# ENUMERATES them: no constant or test separates a deliberate live writer from the
# next person who reached for the nearest live-path function.
#
# The resolution lives in `app.data_root`, the stdlib-only half of this module,
# because the jobs that cannot import THIS one — no venv, cron, a unit's `sh -c`
# child — were each re-implementing it and getting rule 2 below with neither the
# marker check nor rule 3. One of them is the script that deletes (#1415). The
# names are re-exported here unchanged, so every existing caller still resolves
# `app.paths.DATA_ROOT_MARKER`, `data_root_for_tree`, `production_data_root`,
# `resolve_data_root` and `DataRootMissing` at the place it always did.
from app.data_root import (
    ACCOUNT_HOME, DATA_ROOT_MARKER, DataRootMissing, KG_DB_RELATIVE,
    PRODUCTION_DATA_ROOT, PRODUCTION_VAULT, QUARANTINE_DIR_RELATIVE,
    data_root_for_tree, is_production_vault, production_data_root,
    resolve_data_root, vault_root)

#: The names re-exported through `app.paths`, listed so the import above reads as
#: the API it is rather than as four unused imports a later tidy-up can delete —
#: the stdlib-only jobs import `app.data_root` directly, and a reader who removes
#: one of these lines breaks `app.paths`, not `app.data_root`. This is the
#: re-export list, not this module's whole surface: the constants below are its
#: other half.
__all__ = ["ACCOUNT_HOME", "DATA_ROOT_MARKER", "DataRootMissing",
           "KG_DB_RELATIVE", "PRODUCTION_DATA_ROOT", "PRODUCTION_VAULT",
           "data_root_for_tree", "is_production_vault",
           "production_data_root", "resolve_data_root", "vault_root"]

LIVE_CHECKOUT = ACCOUNT_HOME / "lloyd"

# ------------------------------------------------------------------ data root --
#
# Runtime data (transcripts, databases, logs, derived state) lives OUTSIDE the
# code tree. On 2026-09-22 a pytest fixture teardown deleted `~/lloyd` in 35 s
# and every gitignored byte in it went too: sessions, `_pipeline/`, the
# databases, the baselines. A tree that holds the data puts the data in reach of
# every `rm -r`, `git clean -x` and fixture aimed at the code.
# `architecture/data-home.md` is the long version.
#
# The layout under the root keeps the tree's old relative names (`sessions/`,
# `_pipeline/`, `workers.db`, …), so `~/lloyd/X` became `~/lloyd-data/X`.
#
# Resolution, first match wins:
#   1. `LLOYD_DATA` in the environment. The automod gate, the canary and the test
#      suite set it; nothing in production needs to, and nothing exports it —
#      a Bash child running a worktree's code must not inherit the live root.
#   2. The production checkout (`LLOYD_HOME == LIVE_CHECKOUT`, not a worktree)
#      uses `<passwd home>/lloyd-data`, read off passwd and never `Path.home()`:
#      under a gate's HOME that name is the round's.
#      The root must carry `DATA_ROOT_MARKER`. Before the 2026-09-22 cutover it
#      did not exist and production kept its data in the tree; that fallback is
#      gone, and a production checkout with no marked root refuses to start
#      rather than quietly writing a second copy of everything into the tree.
#   3. Any other checkout — the sandbox, a round's worktree, a scratch clone —
#      keeps its data inside itself, under `.lloyd-data/` (gitignored). That is
#      the isolation the canary was built on ("state follows the code"), kept as
#      the default so the unsafe direction is never what happens by omission.
# `DATA_ROOT_MARKER`, `PRODUCTION_DATA_ROOT`, `data_root_for_tree`,
# `production_data_root`, `DataRootMissing` and `resolve_data_root` are this
# module's names too — imported from `app.data_root` above, where the rules are
# written once so the stdlib-only jobs read them as well (#1415).
DATA_ROOT = resolve_data_root(env=os.environ.get("LLOYD_DATA"), lloyd_home=LLOYD_HOME,
                              is_worktree=IS_WORKTREE, live_checkout=LIVE_CHECKOUT,
                              production_root=PRODUCTION_DATA_ROOT)
IS_PRODUCTION_DATA = DATA_ROOT == PRODUCTION_DATA_ROOT

SESSIONS_DIR = DATA_ROOT / "sessions"
# Importing this module creates NOTHING under `DATA_ROOT` (#712). Until now
# `SESSIONS_DIR.mkdir(...)` ran here, so merely *collecting* the test suite laid
# directories into the tree it was collected from — a gate's full-suite rung
# imports the round's own checkout, so a container appeared in a tree no code
# had run in, and a reader that asked whether the container existed took that for
# a populated store. Creation moved to `ensure_dirs()` below, which every process
# that writes calls at boot.
EVENT_LOGS_DIR = DATA_ROOT / "event_logs"
USAGE_DB = DATA_ROOT / "usage.db"
WORKERS_DB = DATA_ROOT / "workers.db"
# The failure-issue ledger (#2079): recurring failures dated and counted, over an
# insert-only event log. `app/failure_ledger.py` owns the schema. A database, so
# it hangs off DATA_ROOT and never off the code tree — the 2026-09-22 rule that a
# `rm -r` or a fixture aimed at `~/lloyd` must not be able to reach runtime state.
FAILURE_LEDGER_DB = DATA_ROOT / "failure-ledger.db"
MC_STATE_PATH = DATA_ROOT / "mc-state.json"
# The transcript-extraction watermark: `lastRunTs`, the only thing that keeps
# `scripts/memory/extract-transcript.py` from re-parsing every session file in the
# corpus on every pass. It lived beside the script (`dirname(__file__)/state.json`)
# until #2294, where it did two jobs badly: no checkout tracks a `state.json`, so the
# file never existed, the watermark was 0, and a pass walked the whole corpus (7 552
# files as measured on 2026-10-06) and delivered only the 50 KB tail; and being
# untracked-but-un-ignored
# (`.gitignore` `!scripts/**/*.json`) it was `git status` dirt the moment a pass ran,
# which a round's worktree reaper (`scripts/automod/worktree.py:369`, `git add -A`)
# then commits under the round's own subject.
#
# `mc-state.json` above is Mission Control's UI mirror and has nothing to do with
# capture; the two names look alike and are only alike in being a bare state JSON
# directly under the root, which is the shape this one needed a precedent for.
MEMORY_CAPTURE_STATE_PATH = DATA_ROOT / "memory-capture-state.json"
TOOL_OVERRIDES_PATH = DATA_ROOT / "data" / "tool_overrides.yaml"
PIPELINE_DIR = DATA_ROOT / "_pipeline"
EVAL_BASELINES_DIR = DATA_ROOT / "eval" / "baselines"
# One dated row set per sweep of success-coded tool-call quality (#2275): the
# share of non-error tool calls that returned nothing, per tool.
# `app/tool_quality.py` owns the schema, writes exactly one `<YYYY-MM-DD>.json`
# per run, and prunes its own files past `tool_quality.RETENTION_DAYS` — the
# weekly groundskeeper sweep has never heard of this directory (owed #4 registers
# it there), so until it does, this store bounds itself and nothing else bounds
# it. Declaring it here is also what makes a `rm -r` aimed at the code tree never
# reach it: it hangs off DATA_ROOT like every other store.
TOOL_QUALITY_DIR = DATA_ROOT / "eval" / "tool-quality"
# The eval instrument index (#2597): one dated JSONL row per run of
# `scripts/eval_instrument_index.py`, each row a weighted composite over the
# instruments that already emit dated artifacts, plus their maturity tier. It is
# a store and not a checkout file for the same reason as the line above: the
# publisher's whole claim is that it reads what is on disk, so it cannot live
# where a `git clean` or a fixture aimed at the code tree would take it — and it
# is the one artifact here that READS the others, which is why its own path is
# declared like theirs rather than spelled at the call site. v1 is report-only:
# no gate, promotion rule or rollback path reads this file
# (`tests/test_eval_instrument_index.py::test_no_gate_promotion_or_rollback_path_reads_the_index`).
EVAL_INSTRUMENT_INDEX_DIR = DATA_ROOT / "eval" / "instrument-index"
# One dated artifact per arm-A run of the substrate fuzzer (#2620): the corpus driven
# end-to-end through the real dispatch seam, with per-domain k/N and one layer per
# failure. `eval/substrate_fuzz/runner.py` owns the schema, writes exactly one
# `<YYYY-MM-DD>.json` per run, and prunes its own files past
# `runner.ARTIFACT_RETENTION_DAYS` — the same self-bounding shape as the three lines
# above, for the same reason: the retention sweep's table is a vault file a code round
# cannot stage (#2615), so a store that waits for that row is unbounded until someone
# writes it. A run's scratch root is NOT declared here on purpose: arm A writes files,
# spawns children and consumes memory, and its root is a
# `tempfile.mkdtemp(prefix="subfuzz-")` that the run removes itself, control spill
# included. A store that outlived the run would need a second retention rule, and the
# artifact is the only output worth keeping.
EVAL_SUBSTRATE_FUZZ_DIR = DATA_ROOT / "eval" / "substrate-fuzz"
# One dated report per run of the djev name-prior probe (#2455): the probe writes
# exactly one `name_prior_<YYYY-MM-DD>.json` and reads nothing here. It used to
# default `--out-dir` to its own `eval/djev/` inside the code tree, which made every
# scheduled run of task 96 a `??` stray that `app/live_strays.py` counts and a person
# had to `git add` to clear — #2232 burned three rounds and a human commit on one such
# file. Keeping the report here also separates the root the probe WRITES from the
# tracked `eval/djev/` it READS (pinned corpus, fixture, the two committed reports),
# which were the same directory while the default pointed at the tree.
EVAL_DJEV_REPORTS_DIR = DATA_ROOT / "eval" / "djev"
VOICE_PROFILES_DIR = DATA_ROOT / "voice_profiles"
# Supervisor program logs for the engines and services (was agent-services/logs).
SERVICE_LOGS_DIR = DATA_ROOT / "logs" / "services"
# The code graph's per-tree cache (`agent_mcp/code_graph.py`; was `<tree>/graphify-out`).
# Rebuildable, so it is a nested btrfs subvolume the hourly snapshots do not
# descend into, and datawatch does not count it (`datawatch.CACHE_DIRS`).
CODE_GRAPH_DIR = DATA_ROOT / "code-graph"
# Every guard's refusals, one JSONL row each (`app/harness/denial_journal.py`).
SAFETY_DIR = DATA_ROOT / "safety"
DENIAL_JOURNAL_PATH = SAFETY_DIR / "denials.jsonl"
# One row per Bash call during which an ignored path appeared in the live checkout
# (`agent_mcp/_bash_tree_strays.py`): the session and the command, at the time. Since
# #2110 the same file also carries the `removed` rows — a deletion inside a measured
# call is the same event class, and the note that tells the session to delete must not
# be the one action that leaves no trace.
TREE_STRAY_JOURNAL_PATH = SAFETY_DIR / "tree-strays.jsonl"
# Where inert residue found inside the code tree is MOVED to. Exported here, from the
# repo's layout constant, because two readers need that one destination and only one of
# them can import this module: the guardian resolves it through
# `policy.quarantine_dir()` (stdlib-only, reads `app/data_root.py` off the live tree),
# and anything in the venv reads this. `#2110` clause 3: it was spelled inline in
# `datawatch.py` while a backlog contract named `_quarantine/in-tree-strays`, and a
# reader trying to find a moved file had two candidate roots and no authority.
QUARANTINE_DIR = DATA_ROOT / QUARANTINE_DIR_RELATIVE

# The vault, resolved the way the data root is resolved (#3403). It used to be
# `Path.home() / "obsidian"` with no override, which is why every bench task that ends
# in a durable write is ungradeable: `memory_add`, `fact_add` and `backlog_write_task`
# are banned by name in `bench_runner_sdk.STATEFUL_TOOLS` because a trial that could
# call them edits the house, and the only reason nobody could sandbox them was that this
# line had no knob. It now reads the same two overrides the rest of the tree already
# reads (`LLOYD_VAULT_ROOT`, then `LLOYD_VAULT`), through `data_root.vault_root()` so
# that `app.data_root.vault_root()`, `agent-services/guardian/vaultwatch.py` and
# `agent_mcp/vault.py` cannot drift to different answers — three of them already read an
# override and this one read none, which is the half-honoured root the item names as the
# dangerous case. Empty-but-set (`LLOYD_VAULT=""`) falls through to the default rather
# than becoming the relative path `Path("")` = cwd, which would quietly make the trial's
# working directory the vault.
VAULT_ROOT = vault_root()

#: Whether `VAULT_ROOT` is the account's real vault — the gate a durable-write trial
# must see as False before it may run. Derived beside `IS_PRODUCTION_DATA` and by the
# same test, and it is a CONSTANT read once at import, so the trial asserts on it before
# dispatch rather than trusting an inherited environment: an override applied after
# import would leave this True and the writer pointed at the fixture, which is the one
# combination that reads as sandboxed while writing the house.
#: `is_production_vault(...)` and not `VAULT_ROOT == PRODUCTION_VAULT`, because `==` is
#: lexical and the thing being compared is a root that may be a symlink. A gate round's
#: `$HOME/obsidian` IS a symlink into the live vault (`scripts/automod/worktree.py::
#: ensure_round_home`, whose `HOME_LINK_SKIP` covers `lloyd` and `lloyd-data` and not
#: `obsidian`), so the equality answers False there — "isolated" — for the one root that
#: is nothing but the house, and both readers of this flag (`agent_mcp/_tool_sandbox.py`'s
#: pre-admission check and `scripts/autoresearch/bench_runner_sdk.py`'s in-process probe)
#: would green-light a scoped trial whose every write then follows the link into the real
#: vault. A sandbox flag that is green for the wrong reason is the failure this item
#: exists to refuse, so the comparison resolves both sides.
IS_PRODUCTION_VAULT = is_production_vault(VAULT_ROOT)

VAULT_DERIVED_ROOT = PIPELINE_DIR / "vault-derived"
# Skill2Query pseudo-queries per skill (#1490): written offline by
# scripts/skill_pseudo_queries.py, read by agent_mcp.skills when
# skills.pseudo_queries.enabled is on. Regenerable, keyed by each skill's text hash.
SKILL_PSEUDO_QUERIES_PATH = PIPELINE_DIR / "skill-pseudo-queries.json"
# One JSONL row per call the #2408 description guard reaches the resolver for
# (#2534): `app/description_guard_ledger.py` owns the schema and bounds the file
# itself, so this is `SKILL_PSEUDO_QUERIES_PATH` above and `DENIAL_JOURNAL_PATH`
# below in shape — a guard's witness, written by engine code, read only by whoever
# asks how often the guard fires. It hangs off PIPELINE_DIR like `TASKS_DIR` rather
# than off the code tree, which is the 2026-09-22 rule: a `rm -r` aimed at a checkout
# must not be able to reach runtime state, and a worktree's copy of this file lands in
# that tree's own gitignored `.lloyd-data`, not in a commit.
AUTONOMY_DESCRIPTION_LEDGER_PATH = PIPELINE_DIR / "autonomy-description-guard.jsonl"

# Runtime state directories. These were once spelled `Path.home() / "lloyd" /
# ...` at a dozen call sites, which pinned them to the *user's* lloyd checkout
# rather than to the code that is running — fatal for a self-modification
# canary, which would have claimed jobs from the live workers.db, written into
# the live sessions dir, and rewritten live autonomy task files. They hang off
# DATA_ROOT, whose rule 3 keeps a worktree's state inside the worktree.
AUTONOMY_RUNS_DIR = DATA_ROOT / "autonomy-runs"
TASKS_DIR = PIPELINE_DIR / "tasks"
LOGS_DIR = DATA_ROOT / "logs"
SCREENSHOTS_DIR = LOGS_DIR / "screenshots"
# Desktop computer use (agent_mcp/desktop): the lease file both the backend
# (which grants it from Mission Control) and the aggregator (which checks it
# before every action) read, and the last capture's frame for the Desktop tab.
DESKTOP_DIR = DATA_ROOT / "desktop"
DESKTOP_LEASE_PATH = DESKTOP_DIR / "lease.json"
# The mitigation drill's latest measured result per stop control (#703):
# `scripts/mitigation_drill.py` writes it, `GET /api/workers/status` reports it.
MITIGATION_DRILL_STATE = DATA_ROOT / "mitigation_drill.json"
# The autocode ReasoningBank (#1489): strategy items distilled from the review
# rung's refusals. A cache the automod ledger always rebuilds whole
# (`scripts/automod/reasoning_bank.py`); read only while
# `workers.sources.autocode.reasoning_bank` is on.
REASONING_BANK_PATH = DATA_ROOT / "automod" / "reasoning_bank.jsonl"

#: Everything `ensure_dirs()` creates, as data rather than as a literal inside the
#: function. `LOGS_DIR` is an ancestor of `SCREENSHOTS_DIR`, so a filesystem probe
#: cannot tell "created `logs`" from "`mkdir -p` made it on the way to
#: `logs/screenshots`" — this tuple is the claim that IS checkable per name, and
#: `tests/test_paths_ensure_dirs.py` compares it against the five constants the
#: writers actually use.
RUNTIME_STATE_DIRS: tuple[Path, ...] = (SESSIONS_DIR, AUTONOMY_RUNS_DIR, TASKS_DIR,
                                        LOGS_DIR, SCREENSHOTS_DIR)


def ensure_dirs() -> None:
    """Create the runtime-state directories this module's writers need.

    Every process that writes calls this: `server.py` registers it as a startup
    hook ahead of the autonomy ticker and the worker pool, and
    `agent_mcp/main.py` calls it in its own lifespan. It used to be an
    import-time `SESSIONS_DIR.mkdir(...)`, and that one line is why merely
    *collecting* the test suite wrote directories into a tree it had no business
    creating anything in — see the note above `SESSIONS_DIR`. The `LLOYD_HOME`
    anchoring above is untouched on purpose: a canary still resolves every name
    here inside its own tree; only the side effect moved.

    Idempotent, so it is safe on every boot and from any test. Several of these
    writers cover themselves anyway (`_task_registry` makes `TASKS_DIR` when a
    task registers, `autonomy._write_run_record` makes each per-task runs dir,
    `sessions_io.create_session` makes `SESSIONS_DIR`); they are listed here too
    so the directories exist at a known moment rather than at whichever writer
    happened to run first.

    What it creates is `RUNTIME_STATE_DIRS` above, not a literal here, so "these
    are the five" is checkable against the constants the writers use rather than
    against a copy of them inside this function.
    """
    for directory in RUNTIME_STATE_DIRS:
        directory.mkdir(parents=True, exist_ok=True)

# The fact tree (one dir per entity, markdown fact files). LLOYD_FACTS_ROOT
# lets a rebuild extract into a fresh tree without touching the live one.
#
# The `*_DEFAULT` pair below is the same location spelled WITHOUT the override,
# and exists so a run can name what it actually acted on (#700): five
# improve-pass `--apply` records from 2026-09-09 reported 32 fact expirations
# that never reached the live store — all 32 facts are still active — and the
# JSON could not say which tree or which store it described, because
# `RECORD_DIR` is code-relative while these two paths are env-overridable. A
# guard that compared a run against `VAULT_FACTS_ROOT` would be comparing it
# against the override, which is how a copy certifies itself as production.
VAULT_FACTS_ROOT_DEFAULT = VAULT_DERIVED_ROOT / "facts"
VAULT_FACTS_ROOT = Path(os.environ["LLOYD_FACTS_ROOT"]) if os.environ.get("LLOYD_FACTS_ROOT") \
    else VAULT_FACTS_ROOT_DEFAULT

# One JSONL row per fact a re-extracted note would expire (dry_run) or did expire
# (apply) — `agent_mcp.fact_supersede`, gated by
# `knowledge_graph.supersede_on_reextract`. A witness, never an input.
FACT_SUPERSEDE_JOURNAL_PATH = PIPELINE_DIR / "fact-supersede.jsonl"

# The knowledge-graph store: edges, aliases, entity registry and the fact
# index live in one SQLite file, and `app.kg_store` is the only WRITER. It is
# not the only opener: the guardian's data-damage tripwire opens it read-only for
# a row count (`count_kg_rows` in `agent-services/guardian/guardian.py`), and
# because that watchdog runs system python on a staged snapshot it cannot import
# this module, so the layout below comes from `app.data_root.KG_DB_RELATIVE`,
# which is the one spelling both readers share (#1525). LLOYD_KG_DB overrides the
# location for rebuilds and tests; `VAULT_KG_DB_DEFAULT` is the built-in location,
# env-immune for the reason above.
VAULT_KG_DB_DEFAULT = DATA_ROOT / KG_DB_RELATIVE
VAULT_KG_DB = Path(os.environ["LLOYD_KG_DB"]) if os.environ.get("LLOYD_KG_DB") \
    else VAULT_KG_DB_DEFAULT

# The fact write gate's decision log (#1487, agent_mcp/fact_write_gate.py):
# beside the store it judged, so a replay against a copy (LLOYD_KG_DB) logs
# into the copy's directory and never into the live one's.
FACT_WRITE_GATE_LOG = VAULT_KG_DB.parent / "fact-write-gate.jsonl"
# Entity vectors for semantic seeding (#1486, app.entity_linker): `names.json`
# + `vectors.npy`, built by scripts/memory/build_entity_vectors.py from the store
# above. Derived data, so it sits beside the store; LLOYD_ENTITY_VECTORS moves it
# with a store copy for measurement.
ENTITY_VECTORS_DIR = Path(os.environ["LLOYD_ENTITY_VECTORS"]) \
    if os.environ.get("LLOYD_ENTITY_VECTORS") else VAULT_DERIVED_ROOT / "entity-vectors"

# The research topic registry: what to research, what came of it, and the
# feedback that keeps a generator from re-proposing it (app.research_store).
# Under DATA_ROOT for the reason in the block above — a canary booting from a
# worktree must get its own empty registry, not claim the live one's topics.
# LLOYD_RESEARCH_DB overrides it for tests and rebuilds.
RESEARCH_DB = Path(os.environ["LLOYD_RESEARCH_DB"]) if os.environ.get("LLOYD_RESEARCH_DB") \
    else DATA_ROOT / "research.db"

# The legacy alias map, and a warning about its shape. The live alias table is
# `aliases` in app.kg_store (SQLite); this path is NOT an export target any
# more (#474). Store.export_json() is called only by the one-shot migration and
# by the pre-rebuild freeze, and both write timestamped dirs under
# _pipeline/backups/ — because a snapshot that sits inside the tree it claims to
# describe gets read as that tree. The copy that used to live here was written
# once on 2026-09-03 and never refreshed, and every alias "defect" since was
# measured off it at ~5x the live table. The constant stays so
# kg_migrate_to_sqlite's `--aliases` default can still name a pre-migration file;
# nothing in the running system writes or reads this path.
VAULT_FACTS_ALIASES = VAULT_FACTS_ROOT / "entity-aliases.json"
VAULT_SESSIONS_DIR = VAULT_DERIVED_ROOT / "sessions"
# Background sessions export here instead, and the split is about the qmd
# watcher: `agent-services/scripts/qmd-watcher.sh` indexes and *embeds*
# `sessions/` on every change. The ~70 session-backed worker transcripts a
# day that reach post-capture (the direct-path runs never do) would each be an
# embedding job over the machine talking to itself — against ~14 chats a day,
# drowning the corpus that answers questions about what the user and Lloyd
# discussed. Outside the watch: still exported, still greppable, not embedded.
VAULT_BACKGROUND_SESSIONS_DIR = VAULT_DERIVED_ROOT / "sessions-background"
VAULT_PENDING_RESEARCH_DIR = VAULT_DERIVED_ROOT / "pending-research"
VAULT_FEEDS_DIR = VAULT_DERIVED_ROOT / "memory" / "feeds"

# ---------------------------------------------------------------- which tree? --
#
# Everything above resolves inside the tree this module was imported from, and
# that is deliberate: a self-modification canary boots from a worktree and MUST
# get its own empty `sessions/` and `workers.db` rather than claim the live
# one's (the block above `AUTONOMY_RUNS_DIR`), and the canary imports its own
# tree on purpose — the `<round>/home/lloyd` layout exists precisely so that
# `LLOYD_HOME` and `HOME=<round>/home` are the same directory
# (`scripts/automod/worktree.py:1-10`). What was missing is a NAME for the fact,
# which is what #733 is about: a script a round runs scans `SESSIONS_DIR`, finds
# the worktree's empty one, and reports a clean, plausible, false result. The
# #529 replay printed `no session file matching '20260909_155011_backlogi_32bb'
# in …/SM_20260910_004029/home/lloyd/sessions` for a 500,934-byte file that is in
# the live checkout, and an hour later silently reported
# `cumulative_prompt_tokens: null` for a whole arm. `app/uptake.py:205-238` grew
# a private copy of this same detection after a landing was refused on a corpus
# of one canary turn (`bfa8bd1`), and `app/uptake.py:1413-1418` names a second
# instance where the worktree's absent `kg.sqlite` produced a table reporting
# `duplicate_rows: 0`. The name belongs here, one level up.
#
# The discriminator is on disk and is not an inference: `git worktree add` leaves
# `.git` as a one-line FILE (`gitdir: /…/.git/worktrees/<name>`) where the main
# checkout has a DIRECTORY. One `is_file()` answers it — no `$HOME` preference,
# no live-root computation, nothing to guess wrong. It deliberately does NOT
# retarget anything: the anchor stays exactly where it was, this only says where
# it is.
# (IS_WORKTREE itself is defined at the top of this module, beside LLOYD_HOME:
# the data-root rule reads it.)


def describe_tree() -> str:
    """One line naming the tree these paths resolve in: `… tree=live` or `… tree=worktree`.

    Put it in any aggregate artifact — a scan of `SESSIONS_DIR`, a row count, an
    uptake table — so a measurement carries the corpus it was measured on and a
    reader can tell "zero rows" from "zero rows because this is a worktree".
    `tree` is `worktree` exactly when this checkout is a linked git worktree, and
    `live` for every other tree, which in this repo means the main checkout: a
    tree with no `.git` entry at all is not a worktree either, and this module
    does not infer anything beyond that.
    """
    return (f"LLOYD_HOME={LLOYD_HOME} tree={'worktree' if IS_WORKTREE else 'live'}"
            f" DATA_ROOT={DATA_ROOT}")


#: Where a THROWAWAY git checkout goes: a scratch `git worktree add`, a clone
#: someone needs for one command. Named here because two surfaces have to agree
#: on it without importing each other — the prompt (#3095) tells a session this
#: instead of letting it invent a home, and `agent_mcp/_bash_tree_strays.py`
#: reports it on the call that put a checkout in the wrong one. The wrong one is
#: `DATA_ROOT`, which the module docstring sends every write to and which the
#: guardian therefore watches file-by-file: on 2026-10-20 a triage session ran
#: `git worktree add --detach ~/lloyd-data/triage-3087/check HEAD`, and deleting
#: it 55 seconds later tripped the data tripwire critical, halting promotions and
#: pausing the worker pool over a scratch directory.
#:
#: Deliberately NOT derived from `DATA_ROOT`, and not the same thing as it:
#: `DATA_ROOT` moves with the tree that imports this module (a round's worktree
#: gets its own), while a scratch checkout has one home whatever the tree, and it
#: is the root the tripwire does NOT watch. `scripts/automod/worktree.py` builds
#: automod's own round trees here too, so this is one directory with two writers
#: and no more than that in common.
#:
#: It sits below every root derived from `DATA_ROOT` rather than beside them: a
#: value that is not derived from the data root must not read as though it were.
#: Second reason, and this one is a fact of the repo rather than of taste — this
#: module's line numbers are anchored by name in `architecture/` and graded by
#: `tests/test_architecture_coverage_doc_claims.py`, whose rule is that a number
#: must sit inside the definition its own sentence names, so inserting a line here
#: would move every citation below it out of the symbol it points at. A constant
#: that belongs to no block therefore joins none of them.
SCRATCH_CHECKOUT_ROOT = Path.home() / "lloyd-work"


if IS_WORKTREE:
    # Once per process, because the module body runs once — and this is the ONLY
    # thing the detection changes: every constant above is untouched. A WARNING,
    # not a raise: the canary boot legitimately imports its own tree and gates on
    # the subprocess returncode and health polling
    # (`scripts/automod/canary.py:104-113`), so refusing at import would break the
    # boot the layout was designed for. Scripts that aggregate over the dirs
    # below are what #733 asks to hear this, and they get it in their own log.
    logging.getLogger(__name__).warning(
        "app.paths is anchored to a git WORKTREE, not to the main checkout: %s."
        " SESSIONS_DIR=%s VAULT_DERIVED_ROOT=%s AUTONOMY_RUNS_DIR=%s all"
        " resolve inside it and are usually empty or partial, so scanning them is"
        " a measurement of nothing, not a clean result. Name the tree in whatever"
        " this prints: app.paths.describe_tree().",
        LLOYD_HOME, SESSIONS_DIR, VAULT_DERIVED_ROOT, AUTONOMY_RUNS_DIR,
    )


# The Memory page's settled 3D layout, `{entity: [x, y, z]}`. Kept server-side so
# every browser opens on a settled graph instead of re-running a ~7 s force layout
# whenever its own copy no longer matches the node set. A cache: losing it costs
# one re-layout, never data.
ENTITY_GRAPH_LAYOUT_PATH = DATA_ROOT / "mc-entity-graph-layout.json"


# One dated artifact per sweep of behaviour exhibit rates (#3749's measurement, scheduled
# by #3886): `app/behaviour_exhibit.py` owns the schema, writes exactly one
# `behaviour-exhibit-<YYYY-MM-DD>.jsonl` per run, and prunes its own files past
# `behaviour_exhibit.RETENTION_DAYS` — the same self-bounding shape as
# `EVAL_SUBSTRATE_FUZZ_DIR` and `EVAL_DJEV_REPORTS_DIR` above, for the same reason: a
# store that waits for the retention sweep's table to notice it is unbounded until
# someone writes that row.
#
# This line is the store's ONLY name (#3886 clause 1). Before it the constant did not
# exist and the writer computed `DATA_ROOT / "eval" / "behaviour-exhibit"` itself inside
# `behaviour_exhibit.out_dir()`, under an `except Exception` that fell back to
# `Path.home() / "lloyd-data"`: two definitions of one path, and the second pointed the
# daily artifact at a layout this box does not use whenever `app.paths` failed to import.
# Naming it here is also what lets a reader that is not the writer — the eval instrument
# index's `behaviour_exhibit` arm — ask where the store is without re-spelling it, the
# rule `tests/test_eval_instrument_index.py::test_each_component_path_is_the_path_its_own_writer_declares`
# enforces for every other directory in this module.
#
# WHY IT IS AT THE BOTTOM AND NOT BESIDE ITS TWO EVAL SIBLINGS. This file is cited by
# line number from the architecture docs — `architecture/tools.md`,
# `architecture/subliminal.md`, `architecture/ambient-context-injection.md`,
# `architecture/measurement.md` and `architecture/autonomy-jobs.md` anchor into it — and
# `tests/test_architecture_coverage_doc_claims.py::test_every_line_anchor_in_an_architecture_doc_lands_inside_a_definition`
# requires each of those numbers to fall inside the definition its own sentence names.
# The first attempt at this constant was inserted at line 165, between `EVAL_DJEV_REPORTS_DIR`
# and `VOICE_PROFILES_DIR`, and sixteen lines below the top of the file is exactly where
# two of those anchors live: the gate run in round SM_20261107_111015 reported seven
# failures from that one insertion, among them `app/paths.py:310 is '    """', not the
# binding` and the fallback-anchor ratchet moving 192→194, because the two cited lines had
# slid down onto other definitions. A new constant here is therefore appended below every
# cited line, which is also where `ENTITY_GRAPH_LAYOUT_PATH` above already sits: the tail
# of this module is the append-only end.
BEHAVIOUR_EXHIBIT_DIR = DATA_ROOT / "eval" / "behaviour-exhibit"

# The prompt index's daily skill rank (chat sessions' 30-day skill use), written by
# a background refresh in `app.prompt_builder` so no prompt build ever pays the
# event-log scan, and shared by every process that builds a prompt that day.
SKILLS_INDEX_RANK_PATH = PIPELINE_DIR / "skills-index-rank.json"
# Per-skill `name: description` embeddings for the chat matcher's fusion leg
# (`app.skill_embed_rank`), keyed by text hash; regenerable, pruned to live skills.
SKILL_EMBED_CACHE_PATH = PIPELINE_DIR / "skill-embeddings.json"
# `eval/run_vault_search_eval.py` artifacts: vault_search scored per document
# pipeline. Its own directory so the nightly baseline readers never glob them.
EVAL_VAULT_SEARCH_DIR = DATA_ROOT / "eval" / "vault-search"
# One dated row set per sweep of the engine's share of turn wall clock (#4240):
# `engine_ms / turn_ms` per job class with p50, p90, n and the coverage figure,
# plus the decision sentence that prices the open throughput arms. Declared LAST,
# after the siblings it belongs to, because `app/paths.py` line numbers are
# anchors — `tests/test_architecture_coverage_doc_claims.py` and
# `tests/test_retention_sweep.py` resolve citations like `app/paths.py:334`
# against this file's own lines, and an insertion in the middle of the file moves
# the binding out from under every citation below it without changing a line of
# code. `app/engine_share.py` owns the schema, writes exactly one
# `<YYYY-MM-DD>.json` per run, and prunes its own files past
# `engine_share.RETENTION_DAYS` — the same self-bounding shape as
# `TOOL_QUALITY_DIR` above, for the same reason: the retention sweep's table is a
# vault file a code round cannot stage (#2615), so a store that waited for that
# row would be unbounded until someone wrote it. And it is report-only, like the
# instrument index: no gate, promotion rule or rollback path reads this file —
# the item's whole point is that a human reads the number before spending effort
# on #2144/#3771/#4128/#2019.
ENGINE_SHARE_DIR = DATA_ROOT / "eval" / "engine-share"
# The behaviour-fitness series (`scripts/automod/fitness.py`): one JSONL row per
# bench per run of `eval/fitness/manifest.yaml` — commit, value, n, Wilson
# interval, duration — and one closing `summary` row per run, which is the row the
# instrument index's `fitness_*` arms read. Declared last for the reason the block
# above gives (this file's line numbers are anchors). Report-only: scorecard row 22
# and `fitness report` read it; no gate, promotion rule or rollback path does.
FITNESS_SERIES = DATA_ROOT / "eval" / "fitness.jsonl"
# The measured noise floor per bench (`fitness noise --repeat N`): min, max and
# stdev of N runs at one commit. A delta inside it is not a move.
FITNESS_NOISE_PATH = DATA_ROOT / "eval" / "fitness_noise.json"
# The claim-trace audit (`app/claim_trace_audit.py`, #4263): one dated
# `claim-audit-YYYY-MM-DD.jsonl` per run, one row per assertion kind (artifact, count,
# command_success, identifier) carrying supported/contradicted/unsupported k/n with Wilson
# intervals. Declared by its writer here, appended last because this file's line numbers
# are anchors; the writer prunes its own files past `RETENTION_DAYS`. Report-only: the
# instrument index carries it as a zero-weight arm, and no gate, promotion rule or
# rollback path reads it.
CLAIM_AUDIT_DIR = DATA_ROOT / "eval" / "claim-audit"
# The run-provenance record (#4969): dated JSONL under `_pipeline/` — one row per
# worker production naming what it produced, what its prompt and read tool calls
# consumed, and what its own output cited — plus the Arm-A rediscovery report cut
# from those rows. Written by `app/run_provenance.py` / `app/run_rediscovery.py`,
# which create this directory themselves at the moment they publish (the way
# `autonomy._write_run_record` already does), so it is deliberately NOT in
# `RUNTIME_STATE_DIRS`, which `tests/test_paths_ensure_dirs.py` pins to the five
# directories a boot must create: an offline measure of the fleet must not acquire
# a startup hook. Report-only like the arm above: no gate, promotion rule, dispatch
# decision or memory-write path reads these rows, and every row carries
# `gated_on: null`. Declared LAST because this file's line numbers are anchors —
# the round that inserted a constant at line 238 (`SM_20261207_183608`) moved
# `app/paths.py:310` and `:334` out from under their citations and its own
# `tests` rung went red on six nodes for it.
RUN_PROVENANCE_DIR = PIPELINE_DIR / "run-provenance"
# Monitor mode for autonomy tasks (#5029): one JSON state file per task that declares
# `monitor_script:` or `monitor_url:` — the hash of the source's last observed output,
# when it last changed, and that output itself for the next diff. Written by
# `app/autonomy_monitor.py`, which creates the directory when it first saves; runtime
# state, so it lives under the data root and never in the vault note or the tree.
# Declared LAST for the same line-anchor reason as the two constants above.
AUTONOMY_MONITOR_DIR = DATA_ROOT / "autonomy-monitor"
# The personal-assistant triggers (`architecture/assistant.md`, "Reminders and event
# triggers"): the reminder store, whose one writer is `app/reminders.py`, and the
# event sources' seen/state store, whose one writer is `app/assistant_events.py`.
# Both modules create the directory on first open, so neither is in
# `RUNTIME_STATE_DIRS`. Declared LAST because this file's line numbers are anchors.
ASSISTANT_DIR = DATA_ROOT / "assistant"
REMINDERS_DB = ASSISTANT_DIR / "reminders.sqlite"
ASSISTANT_EVENTS_DB = ASSISTANT_DIR / "events.sqlite"
# The personal store (commitments, people, routines): one SQLite file whose only
# writer is `app/personal_store.py`, which creates the directory on first open.
# Runtime data about Alan, so it lives under the data root and never in the tree or
# the vault. Declared LAST for the same line-anchor reason as the constants above.
PERSONAL_DB = DATA_ROOT / "personal" / "personal.sqlite"
# The errand bench (`eval/run_errand_bench.py`): one `run-<stamp>.json` per live run
# (rows + summary) and `stage/<run>/<task>/`, the per-run copy of each task's fixture
# that the sandboxed turn reads — under the data root rather than /tmp because the
# bench sandbox gives Bash a fresh empty /tmp. The runner creates and removes its own
# stage directory; nothing else writes here. Declared LAST for the line-anchor reason
# above.
EVAL_ERRAND_DIR = DATA_ROOT / "eval" / "errand-bench"
# The assistant signals report (`eval/assistant_signals.py`): one dated JSON per run —
# per-week sessions, user turns, reply thumbs, cancelled turns, Inner Voice injections
# and reopened tasks over Alan's chat sessions only. Report-only.
ASSISTANT_SIGNALS_DIR = DATA_ROOT / "eval" / "assistant-signals"
# Session-distill → backlog filings (`workers/sources/_distill_filing.py`): one JSONL row
# per decision — filed (with the item id), merged into an open item, or held and why.
# Its one writer is that module, which also reads it back for the per-day cap.
DISTILL_FILINGS_LOG = PIPELINE_DIR / "session-distill" / "filings.jsonl"
# Durable errands (`app/errands.py`): one JSON store of the multi-step jobs Alan
# hands Lloyd in chat, each worked by the `errand` worker source in its own visible
# session. `app.errands` is its one writer and creates the directory on first write,
# so it is not in `RUNTIME_STATE_DIRS`. Declared LAST for the line-anchor reason above.
ERRANDS_DIR = DATA_ROOT / "errands"
# Topic watches (`app/watches.py`): the registry of short-lived recurring watches
# Alan creates from chat ("keep an eye on X"), the items each one has already
# reported, and its run history — one SQLite file, written only by that module.
# Runtime state, so under the data root; the dated digest a run produces goes to
# the vault note the module names, never here. Declared LAST for the same
# line-anchor reason as the constants above.
WATCHES_DB = DATA_ROOT / "watches" / "watches.db"
# The autoresearch proposal census (`scripts/autoresearch/proposal_census.py`): one
# dated `autoresearch-proposal-census-<YYYY-MM-DD>.md` per run. Report-only, and the
# run creates the directory itself (`mkdir(parents=True)` on the artifact's parent), so
# it is not in `RUNTIME_STATE_DIRS`.
#
# WHY THIS IS NOT THE TRACKED `eval/measurements/` INSIDE THE CHECKOUT (#5238). That
# directory holds the RECORD of measurements somebody read and chose to commit; a
# census run produces a NEW dated file, so while the default pointed into the tree
# every hand-run deposited one more `??` stray there — and `git merge --ff-only`
# aborts over an untracked twin whatever its bytes (#5194), while the automod
# `dirty_paths ∩ changed_paths` guard refuses any round that would track it. The
# artifact was unlandable by construction: round SM_20261214_053339's `gate.json`
# records `preflight ok=False` naming exactly this path. The same split #2455 made
# for the djev name-prior probe: the tree is what an instrument READS, this module is
# where it WRITES. Declared LAST for the line-anchor reason given above.
EVAL_MEASUREMENTS_DIR = DATA_ROOT / "eval" / "measurements"
# The constraint-conflict producer (`scripts/autoresearch/constraint_conflict.py` and
# its scope wrapper): one dated `.json` summary plus `.trials.jsonl` per run. NEW run
# output goes here, under the data root — never into the tracked checkout. The
# committed baseline bundles under LLOYD_HOME/eval/constraint_conflict/baselines/ are
# historical evidence other tests read in place and stay exactly where they are; only
# the producer's default destination moved (#5391). Declared LAST for the line-anchor
# reason given above: inserting this mid-file shifted every later line number and
# broke the architecture-doc anchors at app/paths.py:227 and :310 (round
# SM_20261224_031514's tests rung, 12 new failures).
CONSTRAINT_CONFLICT_BASELINES_DIR = EVAL_BASELINES_DIR / "constraint_conflict"
# The automod hygiene journal (`scripts/automod/hygiene.py`): one JSON line per action
# its `apply` and `empty-trash` take — a scratch checkout removed, a stray renamed into
# `~/lloyd-work-trash/<stamp>/`, an `automod/` branch deleted with the sha it pointed
# at — so every one of them can be found and undone. Declared LAST for the line-anchor
# reason given above.
AUTOMOD_HYGIENE_JOURNAL = DATA_ROOT / "automod" / "hygiene.jsonl"
