---
title: qmd — the vault search engine, Lloyd's fork, and how it runs
status: implemented
date: 2026-12-21
---

# qmd — the vault search engine, Lloyd's fork, and how it runs

qmd (upstream `tobi/qmd`) indexes markdown into SQLite and answers hybrid
queries: BM25 over an FTS5 table, cosine over chunk embeddings, fused, optionally
cross-encoder reranked. Lloyd runs **one build of it**, a fork, as a long-lived
daemon on GPU 0 (GPU 4 from 2026-11-10 to 2026-12-08). This doc is qmd itself: the fork, the daemon, the index and its
config, the API Lloyd depends on, the jobs that keep it healthy, and how it
fails. How `vault_recall` *uses* it — the pool, djev ranking, the gold set and
every measured change — is `architecture/retrieval.md`.

## 1. One build: the fork in `~/lloyd/qmd`

- **A separate clone, not a submodule.** `~/lloyd/qmd` is gitignored by this repo
  (`/qmd/` in `.gitignore`, no `.gitmodules`). Branch `lloyd`, pushed to
  `origin` = `alansrobotlab2/qmd`; upstream is `tobi/qmd`. `WORKLOG.md` and
  `GAMEPLAN.md` are force-added to the branch and carry the fork's own history.
- **Everything runs it.** The daemon, the watcher, the nightly cleanup timer, task
  #81, the regression pin and the `qmd` on PATH (`~/.local/bin/qmd` →
  `~/lloyd/qmd/bin/qmd`) all execute `~/lloyd/qmd/dist/cli/qmd.js`. The published
  `@tobilu/qmd` was uninstalled on 2026-09-19 because a second build is a second
  definition of how the index is written; `tests/test_qmd_single_build.py` pins it.
- **Fork changes are human-landed.** No automod round may edit `qmd/**`: the gate
  never builds or tests the fork, the review cannot see it, and a rollback cannot
  revert it. The landing path is: the fork's build, then its suite
  (`node scripts/test-all.mjs`), then a commit on `lloyd`, then a push, then
  rebuilding `dist/` in `~/lloyd/qmd` and restarting the daemon.
  `python -m scripts.qmd_fork_landing --fork <a cp -a copy>` answers whether a fork
  sha is in that state (never point it at the live checkout: the build rewrites
  the served `dist/`). Since #3030 the word is wider than HEAD: the `unpushed` leg
  walks `refs/heads` and asks `rev-list --count refs/heads/<b> --not --remotes` per
  branch, so a commit reachable from no remote fails the fork **even on a branch
  checked out in a linked worktree** — the 2026-09-21 shape, where the check printed
  `LANDED: branch lloyd @ ea2187e…` while `lloyd-perf` @ `feabdff` stood beside it
  with no upstream (round SM_20260921_120120, finding 3).
- **Editing `src/` changes nothing live.** The daemon serves `dist/`, and a node
  process keeps what it loaded until it restarts.

What the fork adds over upstream, newest first. `WORKLOG.md` covers the 09-07
and 09-19 work in §6–7 and the two 2026-09-21 changes (fork commits `fa71e57`
and `db52729`) in §8, the 2026-09-24 cache fix (`d01b049`) in §9, and the
2026-09-25 fusion depth (`079c9c9`) in §10:

| change | what it does | since |
|---|---|---|
| `QMD_FUSION_DEPTH` (#1475) | under global fusion each leg is fused this deep instead of cut to the candidate limit before RRF; unset keeps the old cut. Lloyd serves 100 | 2026-09-25 |
| a re-index keeps `llm_cache` (#1366) | `qmd update`, `qmd collection add` and SDK `update()` no longer empty the rerank cache; keys are content-addressed, the prune to 1,000 newest bounds it | 2026-09-24 |
| `update` counts pending against the configured model | the hint printed pending against the built-in default, so a non-default embed model read every hash as unembedded — 10,745 of them — on every watcher cycle | 2026-09-21 |
| `lexMode: "or"` | a lex search ORs its terms; AND stays the default | 2026-09-21 |
| `collectionFloor` map | under global fusion, each named collection's best N per search join the candidates | 2026-09-19 |
| `fusion: "global"` | one ranking across collections by score, instead of one RRF list per collection | 2026-09-19 |
| `meta` on `/query` | `reranked`, `rerankFallback`, `ms`, `phases`; `/health` counts rerank fallbacks | 2026-09-19 |
| incremental vector-index refresh | a write no longer forces a full in-memory rebuild on the next query | 2026-09-19 |
| in-memory exact vector index (`src/vecindex.ts`) | sqlite-vec brute-forced every `MATCH` and could not scope to a collection | 2026-09-07 |
| `rerankWindowChars`, rerank/idle knobs, `skipRerank` on REST | see §3 | 2026-09-07 |

## 2. The daemon and its index

```
supervisord program agent-qmd-daemon
  /usr/bin/node ~/lloyd/qmd/dist/cli/qmd.js mcp --http --port 8181      (GPU 0)
  index  ~/.cache/qmd/index.sqlite        (the default index name, "index")
  config ~/.config/qmd/index.yml          (collections + models)
  REST   POST /query, GET /health          MCP  /mcp
  log    ~/lloyd-data/logs/services/agent-qmd-daemon.err — one line per /query with phase ms
```

- **Binds `[::1]:8181` only.** An IPv4-literal probe cannot see it
  (`scripts/service_health_check.py` asks both).
- **The index** holds `documents` (path, title, hash, collection, active),
  `content` (whole file text by hash), `documents_fts` (FTS5 over path, title and
  body; BM25 weights 1.5 / 4.0 / 1.0), `content_vectors` + `vectors_vec` (one
  vector per chunk, keyed `hash_seq`; `content_vectors` itself is keyed
  `(hash, seq)` and carries the `model` + `embed_fingerprint` that decide what
  still counts as pending — §3), `llm_cache` (cached rerank scores and query
  expansions, pruned to the 1,000 newest) and `store_config` (the config hash it
  last synced). Scores survive a re-index: both cache keys are
  content-addressed (rerank on `{query, model, chunk}`, expansion on
  `{query, model}`), so a changed document simply gets new keys and its old
  score ages out, and since fork `d01b049` (#1366) neither `qmd update`, `qmd
  collection add` nor the SDK `update()` empties the table — upstream wiped it
  on every re-index, so a score lived one watcher cycle. The bound is the prune
  to the 1,000 newest inside `setCachedResult` (it fires on ~1% of writes, so
  the table can run a little past 1,000); the explicit clears are `qmd cleanup`
  (§5) and `store.clearCache()`.
- **What gets indexed.** Every `*.md` under a collection's path, **except any
  path with a dot-prefixed component** (`skills/.archived/**` is never indexed).
  Front matter is NOT stripped: it is in the FTS body and in chunk 0's embedding.
  The title is the first `#` or `##` heading anywhere in the file (a fork branch,
  `title-fix`, prefers front matter and the H1 and was measured neutral once the
  OR keyword leg landed, so it is not merged).
- **Collections** (16): the 12 the recall names (`memory`, `knowledge`,
  `projects`, `personal`, `work`, `skills`, `architecture`, `lloyd`,
  `autonomy`, `backlog`, `people` and `plans`) plus `autonomy-runs`, `sessions`,
  `subliminal` and `lloyd-architecture`. `plans` is the sixteenth, indexed
  2026-11-26 (#4276) over `~/obsidian/plans` at `pattern: "**/*.md"`; it nests
  under the same vault root `subliminal` covers, and because that one is
  root-level only no plan is indexed a second time under another collection's
  name — the invariant #2180's narrowing bought, and the reason widening
  `subliminal` back is still forbidden. The recall never names the first three of
  those four, so they cost it nothing — but the twelfth name is not a fixed
  count: `VAULT_SEGMENTS` is rewritten at import by `architecture_collections()`,
  so the deployed `vault_search.architecture: both` expands the `architecture` slot
  to `architecture` + `lloyd-architecture` and the fan-out is **13 names over 16
  collections**, still one `/query` request (`vault.VAULT_SEGMENTS`, measured
  2026-12-21). `lloyd-architecture` is the checkout's own `~/lloyd/architecture/*.md`,
  added 2026-11-10 and named apart from the vault's `architecture` so a hit's path says
  which tree it came from; which of the two recall answers from is the config setting,
  not a property of the index. `subliminal` is the vault
  root at `pattern: "*.md"` — root-level only, the loose notes that sit in no
  segment directory and nothing else — because the 2026-10-07 ruling on #2180
  narrowed it to that rather than retiring the eleven: under the old vault-wide
  `**/*.md` glob every note a segment collection owns was indexed a second time
  under this collection's name. That narrowing is in the tracked template
  (`agent-services/conf/qmd-index.yml`) as of #2728, and the operator leg ran on
  2026-10-15, so the tracked template and the daemon's own
  `~/.config/qmd/index.yml` both now carry `pattern: "*.md"` and the nightly
  `config_drift` has no `pattern` row to report for it. A hit arriving through
  `subliminal` is folded back onto its segment path by
  `agent_mcp/vault.py::_qmd_normalize_global`. The three are still embedded, so
  they count toward every re-embed. The vault's
  `architecture/` is an old OpenClaw-era set, and the current docs in
  `~/lloyd/architecture/` **are** a collection now (`lloyd-architecture`, 2026-11-10):
  the "not a collection" reading that `architecture/retrieval.md` §4 measured is
  retired, and a reader who wants the live docs must check the mode rather than assume
  the vault copy is all there is.
- **Paths come back percent-encoded** (`encodeQmdPath`, per segment). Lloyd
  decodes them at `agent_mcp/vault.py::qmd_query` (`qmd_file`), the one door.

## 3. Models, and the one place they are set

| role | model | where it runs |
|---|---|---|
| embed | Qwen3-Embedding-0.6B Q8_0 (since 2026-09-21; embeddinggemma-300M before) | every query's vec leg; every `embed` |
| rerank | Qwen3-Reranker-0.6B Q8_0 (cross-encoder) | only when a request asks for `rerank` — the recall's fallback path, `vault_search`, backlog dedupe |
| generate | qmd-query-expansion-1.7B | qmd's own `query` expansion; Lloyd's REST calls never ask for it (measured, not adopted) |

- **`models:` in `~/.config/qmd/index.yml` is the switch**, and it beats the
  `QMD_EMBED_MODEL` variable (`src/llm.ts::resolveEmbedModel`). The daemon, the
  watcher, task #81 and the cleanup timer all read it. A named index reads its
  own `~/.config/qmd/<name>.yml` (`QMD_CONFIG_DIR` redirects the directory): the
  regression pin reads `evalpin.yml`, which must name the same embed model,
  because the pin serves a copy of production's vectors. The committed template
  is `agent-services/conf/qmd-index.yml`; task #81 reports template↔live drift.
- **Changing the embed model is a full re-embed, and it starts by itself.**
  Pending is counted *per configured model* — `getHashesNeedingEmbedding` joins
  on `model` + `embed_fingerprint`, not on the content hash — so the moment
  `models:` names a different embed model every hash in the index reads as
  unembedded, and the watcher's next `embed` begins rewriting the live index
  beside the running daemon — the watcher has no cap of its own, so it is still
  the first responder to that edit (#1367 leaves it open). Task #81's backfill
  refuses it instead: `scripts/maintenance/qmd_index_maintenance.py` compares
  `pending_embeddings()` with the `documents` count the same job reports and, past
  `EMBED_PENDING_MAX_RATIO` — `0.25`, a quarter of the index — invokes no
  `qmd embed` at all, recording `model_change_suspected` with the pending count,
  the denominator it used and the configured embed model in its dated report, and
  exiting 0 because a refused guard is the check working. A deliberate switch is
  still run by hand (or as a side copy, as below); the cap protects the
  unattended path, not the operation. Two models cannot share `vectors_vec`: it
  is keyed `hash_seq` with no model column, and a dimension change is the only
  case that gets caught, as a
  hard error where the vec0 table is created (768 → 1024 for Qwen3) — an
  interrupted same-dimension re-embed simply leaves both models' vectors in one
  table. A changed *title* does not change a content hash, so re-titling alone
  never re-embeds anything. That is why the 2026-09-21 switch was built as a side
  copy with every collection re-embedded (~45k chunk vectors at the time, ~1 h at
  15–25 chunks/s on the 3090), caught up with `update` + `embed` against a scratch
  config, and swapped the files with the watcher and daemon stopped; that Gemma-era
  copy is gone, unlinked by the nightly retention rule at 2026-10-07T05:00:51, the
  2026-09-19 copy beside it going in the same run (§5). For the live count, read
  `GET /health → vecIndex.vectors` off the daemon rather than any figure here.
- **Daemon knobs** live in `agent-qmd-daemon.conf`'s `environment=` and nowhere
  else (the regression pin reads them from there):
  - `QMD_RERANK_WINDOW_CHARS=1200` — the reranker reads a 1200-char window of the
    best chunk (MRR 0.504 against 0.484 for whole chunks, and faster);
  - `QMD_RERANK_CONTEXT_SIZE=2048` — enough for that window, ~0.9 GB less VRAM;
  - `QMD_RERANK_PARALLELISM=4` — NOT a speed knob: 4/8/16 contexts measure the
    same, the cross-encoder is compute-bound on the 3090;
  - `QMD_LLM_IDLE_TIMEOUT_MS=0` — models stay resident;
  - `QMD_FUSION_DEPTH=100` — each global-fusion leg fused 100 deep, not 20
    (`architecture/retrieval.md` §3.6).

## 4. The API Lloyd uses

`POST /query` with pre-expanded searches (Lloyd never asks qmd to expand):

| key | meaning |
|---|---|
| `searches` | `[{type, query}]`, type `lex`, `vec` or `hyde` — single-line, no `-term` on vec (sanitize first) |
| `collections` | names to search; omitted means all |
| `limit`, `candidateLimit` | rows returned; rows fused before any rerank. Set both explicitly |
| `rerank` / `skipRerank` | cross-encoder on/off; absent means on. The recall and the dedupe set it explicitly |
| `fusion: "global"` | one score-merged ranking across the named collections |
| `collectionFloor` | a number or `{collection: n}` — floor rows are appended after the fused head |
| `lexMode: "or"` | OR the lex terms (default AND) |
| `lexWeight`, `minScore`, `intent`, `rerankWindowChars` | tuning; Lloyd leaves them unset |

The reply carries `results` (`file` as `qmd://collection/path`, encoded; `title`,
`snippet`, `score`) and `meta` (`reranked`, `rerankFallback`, `ms`, `phases`).
`GET /health` carries uptime, rerank counters and `vecIndex` (vectors, full builds,
incremental refreshes). Callers in Lloyd:

Every **query** request Lloyd's processes send goes through one door,
`agent_mcp/vault.py::qmd_query`: it posts the caller's payload unchanged, folds the
reply's `meta` into `app/qmd_health.py`, and decodes each result's `file`. A
payload with no `rerank` key counts as a rerank request, as it is to qmd (the
REST handler skips only on `rerank: false`). The door is the `/query` door, and
only that one: two processes do open sockets against the daemon to ask what it *is*
rather than what it found — `app/doc_corpus.py::health_url_for` derives a `/health`
URL out of the recall's own URL so a probe cannot answer about :8181 while the recall
was served by the pin on :8182, and `scripts/maintenance/qmd_index_maintenance.py`'s
`DAEMON_PROBE_URL` is `…/mcp` — and neither is folded into `qmd_health`, because
neither carries a `meta`. Callers:

- `agent_mcp/vault.py` — the recall doc leg (`recall_doc_leg_shape`), `vault_search`,
  entity lookups, through `_qmd_post` (rows shaped for the recall);
- `agent_mcp/backlog_similar.py::semantic_candidates` — write-time dedupe (vec only,
  reranked, `backlog`), sanitized with `_qmd_sanitize`;
- `app/routers/memory.py::memory_search` — Mission Control's memory search (lex +
  vec, no `rerank` key, so the daemon's default rerank), sanitized the same way
  and run off the event loop;
- `scripts/automod/evalpin.py` — the regression pin's warm-up
  (`production_payload`, read from the recall's own shape). It talks to the pin
  daemon, not production, and is outside the door on purpose.

Until #1498 (2026-09-25) the dedupe and memory-search callers opened their own
`urllib` requests and read only `results`, so a rerank that could not run on
either path was counted nowhere and rule A of the dedupe degraded to the lexical
rule silently; `memory_search` also sent the raw query. `tests/test_qmd_health.py`
pins both through the door, `tests/test_qmd_query_shape.py` the sanitizing.

## 5. Keeping it healthy

- **Watcher** (`agent-qmd-watcher`, `agent-services/scripts/qmd-watcher.sh`):
  inotify on three trees — the vault, the session export tree, and `~/lloyd/architecture`
  (the `lloyd-architecture` collection's own path, watched since that collection was
  added 2026-11-10, which is why editing a doc in this checkout needs no manual
  `qmd update`) — with a 2 s debounce (capped at 10 s)
  and a 60 s cooldown between `qmd update` + `embed` runs. A no-op `update` re-hashes
  every file its collections cover before it finds the one that changed, and the walk
  is dated rather than remembered: 7.5 s as measured on 2026-09-19, then median 2 s,
  mean 1.8 s and max 39 s read off the watcher's own supervisor log on 2026-10-22. It
  is the 39 s tail, not the 2 s median, that the minute of cooldown is insurance
  against, and neither figure is today's cost on its own — the script's cost block
  states the derivation, so the next reader can produce today's instead. The debounce
  alone bounded nothing: it only waits for a quiet gap, and the automod loop writes
  continuously.
- **Nightly cleanup** (`lloyd-qmd-cleanup.timer`, 04:45): `qmd cleanup` prunes
  orphaned vectors, drops inactive document records and orphaned content hashes,
  **empties `llm_cache`** and vacuums — the unit's own log for 2026-09-22 reads
  3,932 chunks, 48 documents, 24 hashes and 58 cached responses. This is now the
  only routine emptying of the cache (a re-index keeps it since #1366, §2), so
  rerank scores live up to a day, pruned to the 1,000 newest in between. Unpruned, the
  vectors once reached 99.5% of rows and a 24 GB index, and they displace real
  results.
- **Task #81** (`scripts/maintenance/qmd_index_maintenance.py`): orphan prune,
  embedding backfill, template↔live drift report. It no longer stops the daemon
  (it did on 8 of 8 runs, for one to four documents the watcher would have
  embedded anyway). It also reports vec0 occupancy (live rows over allocated
  slots, from the sqlite-vec shadow tables) with a `need_capacity` verdict the
  orphan ratio cannot give, and the footprint as main + `-wal` + `-shm` (#844).
  Neither cleanup nor VACUUM reclaims a dead vec0 slot, and the job rebuilds
  nothing itself — but "the verdict is report-only" stopped being true on
  2026-09-30: since #1897 `_exit_code` returns 1 whenever
  `need_capacity` fires, so the nightly goes red every night from there until a
  person performs the hand side-copy-and-swap. What *is* notice-only is the
  lead-time signal #3072 put in front of it (2026-10-20): `capacity_approaching()`
  is true for `CAPACITY_OCCUPANCY_TRIGGER` (0.25) ≤ occupancy <
  `CAPACITY_APPROACHING_OCCUPANCY` (**0.50**), same dead-MiB floor, disjoint from
  the red band by construction, and deliberately unread by `_exit_code`. It exists
  because the red trigger is the first notice a person otherwise gets of a
  side-copy rebuild measured at 37 minutes: occupancy walked 0.822 (2026-10-06, the
  morning after the swap) → 0.3285 (10-20) → **0.3128 with 536 MiB dead and
  `capacity_approaching: true` in the nightly of 2026-10-22** — read it back with
  `scripts/maintenance/qmd_index_maintenance.py --dry-run`, whose report carries
  `vec0.occupancy` and the `capacity_approaching` key — i.e. 0.0134–0.0189
  occupancy/night and roughly twelve nights of warning inside the band. **That
  warning has since been spent, twice over, and as at 2026-11-21 the band was NOT
  firing**: read at
  2026-11-21 the live index sits at occupancy 0.6691 with 174.7 MiB dead and
  `capacity_approaching: false`, because the nightly of 2026-11-20 both built and
  swapped a copy unattended (see §5's third swap). **The band fires again as of the
  nightly of 2026-12-21**: `capacity_approaching: true` at occupancy 0.4165 — the
  0.6691 → 0.4165 walk across those thirty nights is ~0.008/night, so roughly eight
  more nights to reach what the swap may act on — and a copy (`rebuild-20261216`) is
  on disk that each night reuses rather than rebuilds. The swap still declines it:
  `side_copy_swap` records `attempted: false` with `skipped: "occupancy 0.4165 is at
  or above the 0.35 swap ceiling"`, so a night reading between 0.35 and 0.50 builds
  or holds a verified copy it is not permitted to move in. That interval is #4638's
  owed question in today's numbers, not a new mechanism. Read the decay rate as dated, not
  as a law: the 0.0134–0.0189 figure is the 10-06 → 10-20 walk, and the cycle that
  closed on 11-20 decayed 0.4669 → 0.3419 across eleven nights (~0.011/night) against a
  1020 MiB allocation — the rate is a function of the allocation, which a swap halves,
  so #3978's ceiling and this sentence are both calibrated against a shape the current
  index no longer has (#4475). What the rebuild is owed now is calibration, not a run.
  That rebuild is a route of the same script that only a person
  invokes (#1992): `--rebuild-side-copy <name>` copies the live config to
  `~/.config/qmd/<name>.yml`, runs `update` and `embed` with `--index <name>`
  (so the database is `~/.cache/qmd/<name>.sqlite`), and verifies: the side copy
  holds at least the live index's non-orphan vectors, nothing is pending, and one
  real vsearch against it returns hits. It opens the live index read-only and
  nothing else. `--swap`, on the same command line, is refused unless that
  verification passed in the same invocation; it holds `regression.lock`, stops
  the watcher and the daemon, renames the live database with its `-wal`/`-shm` to
  `index.sqlite.bak-<stamp>`, moves the side copy in, starts both and runs one
  retrieval. Since #3314 the two halves cost what each one costs:
  `--rebuild-side-copy NAME` re-embeds the copy, stops no service and moves no exit
  code, so it is the half a schedule could run to have one ready, while `--swap` on a
  command line where that copy is already there verifies it in that invocation and moves
  it in, in seconds, running no rebuild. `--swap` with no copy present still builds
  first, and the old form — `--swap` on a line that also builds — pays the re-embed again
  for a copy that exists, which is the duplicated cost the split removes. `--dry-run`
  prints the commands it would actually run, and runs none. No command line passes
  `--swap` without a terminal: the rail (#2458) refuses it with exit 2 before it names a
  service or renames anything, and no flag, environment variable or marker file lifts it.
  Exactly one unattended swap exists as of #3978 — Alan's ruling on #3119 — and it is not
  a command line: `scheduled_side_copy_swap` is called in-process by the nightly run, for
  the copy that same run built or topped up. The condition that reaches it is the
  intersection of two gates, and conflating them is what #4475's rewrite of this passage
  got wrong. The caller's gate is `capacity_approaching`: `CAPACITY_OCCUPANCY_TRIGGER`
  (**0.25**) ≤ occupancy < `CAPACITY_APPROACHING_OCCUPANCY` (**0.50**), with dead at or
  above `CAPACITY_DEAD_MIB_FLOOR` (**256 MiB**) — the run-up to the red trigger, disjoint
  from a fired verdict by construction. Inside that band the callee then applies
  `SWAP_OCCUPANCY_CEILING` (**0.35**) as a strict upper bound. Both bounds together leave
  the occupancy a nightly can hand the swap as the interval **[0.25, 0.35)**, so a fired or
  red night runs neither the scheduled build nor the scheduled swap, records neither
  `side_copy_build` nor `side_copy_swap`, and leaves the whole route to whoever reads
  `capacity_owed_to_a_person`; a night reading at or above **0.50** sits outside the band
  the other way and enters neither block either. (#4484, correcting #4475: read on its own
  the function tests no lower bound — a test can and does hand it occupancy 0.20, a value
  `main()` can never pass — and from that the rewrite concluded a red night swaps too. The
  lower bound is real; it belongs to the caller. The doc is rewritten from the code here,
  not from `skills/qmd-index-maintenance/SKILL.md`, whose own formula for
  `capacity_approaching` still omits both the 0.25 floor and the dead-MiB floor.) The swap
  keeps its own checks — an interactive caller, a known occupancy, the ceiling, and that
  this run built or reused the copy — and a post-swap
  check that fails puts the backup back by itself and exits 1 (see
  `scheduled_side_copy_swap`). The BUILD is scheduled as of #3460 — the
  nightly run whose report reads `capacity_approaching` and finds no copy on disk
  launches `--rebuild-side-copy rebuild-YYYYMMDD` itself, the name derived from the run
  date so it can never be refused as somebody else's copy. What it does with that name
  changed twice since this section was first written. **The cost is now priced, not
  assumed**: since #4957 `fresh_build_projection` prices a fresh build from the
  pending-hash count the run measured (the two committed witnesses span 0.2711–0.4142
  s/hash and the projection is their mean, printed with both endpoints), so
  `SCHEDULED_BUILD_BUDGET_S` (**2400 s**) is the budget the projection is compared
  against *and* the fallback price for a run that measured no pending count — the
  fallback is what the 2026-12-21 nightly's own `window` block used (`priced_with_s:
  2400` beside `hashes_measurable: false`, on the copy it reused). A fresh build's
  pending count is ~the whole corpus, which projects past 2400 s, so the budget is
  essentially never met by a fresh copy any more. **And an over-budget build is no
  longer a person's step**: since #4654 `scheduled_side_copy_build` re-execs that same
  line through `spawn_detached_side_copy_build` in its own session, so the build
  outlives the pool timer that would otherwise abandon it (task #81's own timer is
  3000 s) while the nightly gets on with the prune, the WAL checkpoint and its dated
  report; the child is given `QMD_ENV` explicitly rather than the parent's environment,
  which is what keeps it embedding on the card qmd lives on (#4572), and the sentinel
  `~/.cache/qmd/.rebuild-inflight.json` fences the next night out of minting a second
  copy beside one still embedding. One guard reads the clock:
  `scheduled_build_window` refuses to start a build whose priced cost would put its end inside the nightly hours **22:00–04:00**
  (`SCHEDULED_BUILD_WINDOW_HOURS`, which is the hour set `{22, 23, 0, 1, 2, 3, 4}` —
  hour 4 is *inside*, so the window the guard tests runs to 05:00 and the shorthand
  "04:00" names its last guarded hour, not its close; the test that pins this sentence
  walks both endpoints out of that set rather than asking for this shorthand, which
  survives here as prose only and is no longer a pin (#4476)), printing and recording
  the reason, and a run that
  finds a copy already waiting launches nothing and reuses that copy's name in seconds —
  the name is the decision the swap then acts on, so at most one re-embed is in flight at
  a time — the sentinel is what holds that to one across a detached build — and the swap
  takes the earlier copy rather than a fresh one, on whatever night its occupancy first
  falls inside the reachable band. The measured nightly start of 05:01 ends 05:41, which is
  41 minutes past the close of that window. It is the only branch on `.hour` in
  `scripts/maintenance/qmd_index_maintenance.py`: everywhere else the route is refused
  by a failed verification or a busy embed lock, never by the time of day. It has been
  run for real since the route landed, three times, and the third one is the first
  that was not a person: the nightly of **2026-11-20** reached `scheduled_side_copy_swap`
  at occupancy 0.3419, in band under the 0.35 ceiling. The report of that run — the
  nightly's own, which is the only document carrying the scheduled swap's keys — reads
  `attempted: true, swapped: true, retrieval_ok: true, retrieval_hits: 5` over a `before`
  snapshot of occupancy 0.3419 and 1,020 MiB allocated
  (`$LLOYD_DATA/_pipeline/reflection/qmd-index-maintenance-2026-11-20.json`), with the
  replaced database left in the `.bak` series as the entry this review's date reads back
  as the series' newest. The copy that went in the other way occupied 0.7511 of a 464 MiB
  vec0 and answered a real vsearch with 5 hits
  (`$LLOYD_DATA/_pipeline/reflection/qmd-side-copy-rebuild-20261108-2026-11-20T050054.json`).
  The swap halved the allocation (1020 MiB → 528 MiB), and the next morning the live index
  read occupancy 0.6691 on that smaller 528 MiB footprint
  (`$LLOYD_DATA/_pipeline/reflection/qmd-index-maintenance-2026-11-21.json`) — reclaiming
  dead slots shrinks the denominator faster than the live row count, which is the
  mechanism, not noise. The two hand runs follow. The
  2026-10-04 invocation built a side copy and verified it but stopped short of
  swapping (`$LLOYD_DATA/_pipeline/reflection/qmd-side-copy-rebuild-20261004-2026-10-04T113501.json`);
  the 2026-10-05 one rebuilt and swapped
  (`$LLOYD_DATA/_pipeline/reflection/qmd-side-copy-rebuild-20261005-2026-10-05T072250.json`),
  and its report says `swapped` and `retrieval_ok` true with 5 hits, the replaced
  database left behind as `index.sqlite.bak-20261005-075912`. What the swap
  reclaimed is legible in the nightly series' `before` snapshots rather than in
  the route report: vec0 dead 445.3 MiB at occupancy 0.2723 in
  `$LLOYD_DATA/_pipeline/reflection/qmd-index-maintenance-2026-10-05.json`, run
  before the swap, and 37.0 MiB at 0.822 in
  `$LLOYD_DATA/_pipeline/reflection/qmd-index-maintenance-2026-10-06.json`, the
  morning after it. (The route report's own `live_before` is 444.4 MiB at 0.2786:
  the same index read two hours after the nightly one, with 1,275 more live rows
  in it.) Both caveats survived the run and both are still the mechanism. The
  embed lock is per directory, so the side embed and the watcher exclude each
  other and the route retries — each of the two runs logged `embed` twice, 1801 s
  then 272-297 s — and a swap's backup joins the `.bak` series the nightly
  retention bounds to its newest, which is where
  `index.sqlite.bak-20261005-075912` now sits.
- **A copy a person wants kept is kept by a data file, not by a sentence (#2420).**
  #2323 made naming a `.bak` candidate in any `*.py`/`*.ts`/`*.sh`/`*.yml` a violation,
  and markdown was never in that scan, so afterwards nothing this job reads could say
  *keep this one*. That is how §3's Gemma-era copy and the 2026-09-19 copy beside it
  were both unlinked at 2026-10-07T05:00:51 — 2,577,571,840 B, `held: []`, and
  `deleted_bytes` the only trace of a decision nobody had made. The run now reads
  `$LLOYD_DATA/_pipeline/reflection/qmd-stray-keep-list.json` (entries of `name` or
  `glob`, each with a `reason` and a `source` item) before it classifies a candidate: a
  match keeps the main file and its `-wal`/`-shm` out of the plan, and every held file
  comes back under `held_for_person` carrying that reason and source, so the next reader
  can lift the hold instead of re-deleting the file. An absent or blank file changes no
  figure at all; one that will not parse holds the whole series and reports the error,
  because a rule that failed open would unlink the copy someone was reaching for. The
  newest copy is kept by the rule itself either way, so the named file above survives
  until a newer swap lands — after that only this file can stop it.
- **A stray with an open handle is running infrastructure, not an abandoned copy (#2481).**
  Nothing outside the `index.sqlite.bak*` series is ever deleted, but until 2026-10-09
  every such file was filed into the one bucket whose stated reason is #844's "deleting
  someone's backup database is not a code round's call". That queue of *abandoned copies
  awaiting a person's delete decision* therefore contained `evalpin.sqlite` —
  720,035,840 B in the 2026-10-09T05:02:09 nightly report, plus its `-wal`/`-shm`, the
  database of the pin daemon alive at that instant as pid 1867286
  (`mcp --http --port 8182 --index evalpin`), which unlinks its own database at teardown
  and had done so by 05:16 — and beside it `rebuild-20261004.sqlite-shm`, stamped 2.7
  days after its own main file. The bucket now splits on a measurement:
  `open_handle_holders` walks `/proc/<pid>/fd` and compares by inode, and a file whose
  database carries a descriptor goes to `stray_retention.live_side_indexes` with that
  database's `-wal`/`-shm` beside it (a sidecar is in use exactly when the database it
  belongs to is, and never otherwise), while everything else keeps the `held_for_person`
  entry and reason it already had. Names decide nothing: `perfbench.sqlite` and the
  side-indexes `eval/` names are untouched, and a database no file in this tree mentions
  changes bucket the moment something has it open. Neither bucket was made deletable by
  this — `apply_stray_retention` refused every name outside the backup series, as it had
  since #2420 — so what changed was which queue a person reads, and the morning line now
  counts the four reasons a file survives apart: measured reader, keep-list, live handle,
  outside the series. Whether `rebuild-20261004.sqlite` should be deleted at all was left
  as #844's ruling to make; #2680's owed entry made it on 2026-10-14, and the next bullet
  is the channel that carries it.
- **A delete somebody ruled is a data file too, and the nightly sweep is what performs it
  (#2723).** The mirror of the keep-list above, because the ruling that #2481's owed entry
  got — `Delete it`, owed-check `20261013_221241_owedcheck_4fc7`, routed into #2680 — had
  nowhere to live. Ruling a delete in prose and naming an executor for it is how 506,781,794 B
  of the 2026-10-14T05:00:34 report's `held_for_person` sat uncollected for nine days while
  three items closed over it: #2686's fix shipped at `7006dc07` and never ran for the same
  reason, and #2680 was closed with the work routed here rather than to a person. So
  `RELEASED_STRAYS` in the module, merged with the optional
  `$LLOYD_DATA/_pipeline/reflection/qmd-stray-release-list.json` beside the keep-list (entries
  of `name` — a side copy's stem — each with a `reason` and a `source`), is what a delete
  ruling now is. A released stem's paths are *derived*, never listed: `side_index_path`, that
  database's `-wal`/`-shm`, and `side_marker_path` inside the index directory, plus
  `side_config_path` in `~/.config/qmd`, each re-checked through `_check_side_name` and
  required to be a regular non-symlink file where it is found. The live `index.sqlite` triple,
  `~/.cache/qmd/models/`, `dist.prev-*`, a `.bak` the series rule does not already allow, and any stray the
  stem does not name are unreachable by construction, and a released config goes only after
  its database is gone. Rulings never outrank measurements: #2481's open-handle read and
  #2119's sidecar-current-open test both hold a released name, and `release.blocked` says the
  stem was ruled and why it stayed. A release is deliberately *not* gated on
  `code_reference_hits`: this page's own prose and this module's own docstrings name
  `rebuild-20261004.sqlite`, so that gate could never pass — and those sentences stay, because
  they are the evidence that the file was read. Fail-closed the same way the keep-list is: an
  entry with no `reason` or no `source`, from either channel, or a list that will not parse,
  releases NOTHING and reports the error. The seed carries `rebuild-20261004` (all five paths,
  `#2680`) and `rebuild-20261005` (its config only — the swap that shipped the fix renamed that
  name's database into the live index, so it moves no stray byte and reports apart from the
  byte total).
- **An acting run resets the WAL it has been reporting (#2709).** The
  nightly report's `footprint` main + `-wal` + `-shm` (#844) sat at 99.5–100.6 %
  WAL-to-main on all fourteen reports 2026-10-01…10-14 — ~1.87 GB of real footprint
  against a 0.93 GB main file — with the 10-14 run's `before` and `after` byte-equal.
  The acting path no longer leaves that file alone: `checkpoint_live_wal()` runs above
  the work gate (not inside the mutating section, because on 10-14 both `need_prune`
  and `need_embed` were False and the night in question would have been skipped), on a
  connection opened on `INDEX`, daemon up, no TTY — which is what distinguishes it from
  the checkpoint that already existed inside `swap_side_copy` against the *side* copy,
  behind the interactive-stdin gate of #2458. Two conditions must hold before it fires:
  `footprint.wal` past 50 % of `footprint.main` (`WAL_TRUNCATE_TRIGGER`), and past a
  16 MiB absolute floor (`WAL_TRUNCATE_MIN_BYTES`), because a TRUNCATE takes the WAL
  write lock on a serving daemon and a kilobyte-scale WAL is not worth that — which is
  also what keeps this job's older rule, that the live trio is not its to touch, true
  for every small WAL. `--dry-run` never reaches it.
  The report gains a `wal_checkpoint` block whose numbers come from SQLite rather than
  from decoded file bytes: the `(busy, log, checkpointed)` triple the PRAGMA itself
  answers, plus before/after `footprint.wal`, both gate values and the observed ratio.
  `attempted: false` plus a sentence is what a run that did nothing reports, so an
  unchanged footprint can no longer be read as an action. A busy result is a refusal,
  not a failure: the job still exits on daemon health, the daemon is not stopped, and
  `holders` names what `/proc/<pid>/fd` measured at that instant — or the string
  `no holder found`, which is the honest reading on this box, where a `/proc/*/fd` scan,
  a `/proc/*/maps` scan and `fuser` all came back empty on 2026-10-14 with the WAL
  pinned at 100.5 %. Whether the resident WAL costs query latency is still unmeasured,
  and whether such a stall should be charged to the transport instead of the task is
  still owed.
- **A rerank that could not run says so.** No VRAM for a ranking context used to
  be an HTTP 200 with fusion-order results; `meta.reranked` is false, the daemon
  counts it and never caches a fallback score, and `app/qmd_health.py` logs and
  announces it. Read the counts at `/state.qmd` on the aggregator or
  `curl localhost:8181/health`.

## 6. Eval pins

`scripts/automod/evalpin.PinnedCorpus` snapshots the index (`VACUUM INTO`) and
serves it from a second daemon on its own port with production's program
environment, so an eval measures a frozen corpus. The snapshot carries every
collection (`/query` filters on `documents.collection`); the pin's
`~/.config/qmd/evalpin.yml` only shapes `store_collections` and names the
models. #1485 (2026-09-25) made it a copy of `index.yml` (it was `collections:
{}` before that), and **a hand-kept copy is what it was, not what it is**: since #3158
`evalpin.sync_pin_config` regenerates it from `index.yml` on every pin — the live bytes
copied verbatim under a header naming the job that owns the file — so nobody re-copies
it by hand and an edit aimed at the pin survives one pin run at most. It was not a
generated file for 27 days: #2728's operator leg narrowed subliminal to
`pattern: "*.md"` in the live file on 2026-10-15, the copy kept the pre-#2180 vault-wide
glob, and the pair measured `collections_match: false` / `missing_collections: []` /
`embed_match: true` on 2026-10-22 with mtimes 2026-10-15 against 2026-09-25. That is
precisely what the copy exists to prevent, because `store_collections` is what qmd
scopes and resolves paths against, `syncConfigToDb` (qmd/src/store.ts)
rebuilds it from this file on every `serve --index evalpin` whose parsed config hash
differs, and the `eval/` arms build their own configs from this same text
(`eval/embed_side_index.py:66`, `eval/contextual_full_corpus.py:58`). Two things name
the drift now that one boolean never did. `pin_config_report` returns
`collections_drift`, one row per collection-and-field naming both values —
`{"collection": "subliminal", "field": "pattern", "pin": "**/*.md", "live": "*.md"}` —
while `missing_collections` keeps its meaning and stays the only thing `PinnedCorpus`
refuses on (the config step records a `sync_refused` reason rather than raising, so a
pin with no readable `index.yml` still serves, with the refusal in its provenance). And
the nightly `config_drift` (`scripts/maintenance/qmd_index_maintenance.py`) compares the
pin's copy against the live file with the same per-collection rows it emits for the
tracked template, tagged `pair: pin/live` and recommending `retake_pin`, since the
template re-sync cannot reconcile that pair; until #3158 that job published
`in_sync: true` over exactly this drift because the pin's file was in nobody's compared
set. Report-only like template drift, and it never moves that job's exit code. A pin shares qmd's card with
production (it takes the daemon conf's environment, so GPU 0 since 2026-12-08); the regression runner's pins ran 42% of wall time on 2026-09-21 and
slowed production's reranks ~1.8×. Experiments use their own index name and port
(`reap_stale` matches only its own), and prepared snapshots (a re-embedded or
re-titled copy) are served by patching `snapshot()` — the pattern
`architecture/retrieval.md` §2 describes. A candidate fork build is measured
the other way round: the pin serves the same snapshot, and a patched
`production_daemon()` swaps the `qmd.js` path for the candidate worktree's
`dist/cli/qmd.js` and adds any environment it needs. That is how #1475's
fusion depth was measured before the fork change landed. Run the candidate
once with no new setting first; it has to reproduce production's numbers, or
the build rather than the setting is what changed.

## 7. Performance (2026-09-21)

- **Fusion alone** (rerank off, global, ~32 rows): ~50–200 ms per request,
  phases in the daemon log (`fts`, `embed`, `vec`, `chunk`). Re-checked
  2026-09-25 with `QMD_FUSION_DEPTH=100`: 119–140 ms warm. The first query
  after a daemon restart pays ~2 s of embedding-model load.
- **Cross-encoder**: ~56 rows/s on a quiet 3090 — 40 rows ≈ 1.8 s, 240 rows ≈
  5–7 s under the GPU's normal load. A rerank costs rows × window, so at loop
  depth 4 several 240-row recalls queued on one daemon for 20–60 s each, past
  the 15 s client timeout — that is what moved the recall off it. The recall no
  longer pays it except on its fallback path; djev orders the pool on GPU 2
  instead (on the 87-query pinned eval ~0.5 s against ~2.2 s, equivalent on
  every metric; [[retrieval]] §3.1). SETUP.md Part 6 is how to build and revert
  the fork; `qmd/WORKLOG.md` section 7 is the fork's own long version.
- **Any write to the index** used to force a full blocking rebuild of the
  in-memory vector index on the next query (+0.85 s, ~1 s at 37k vectors); since the incremental
  refresh it is ~165 ms for a small change.
- **Measurement traps** — do not time qmd while something else owns its card (GPU 0
  since 2026-12-08, shared with the desktop; GPU 4 from 2026-11-10; before that GPU 0
  with the desktop and the TTS), and
  read `meta.phases` and `nvidia-smi` before believing a number: on GPU 0 a TTS restart ran a ~4 min compile
  that made qmd read 4× slow; an eval pin on qmd's card does the same to production;
  repeated query text is answered from the rerank cache in ~0.1–0.25 s (a fresh
  cross-encoder recall of the same shape: ~7 s cold, ~4 s rerank), and since
  #1366 that hit survives watcher cycles until the nightly cleanup (§2, §5) — so
  a "warm" number is a cache hit unless the query text is new, however many
  vault writes came between.

## 8. Files

- `~/lloyd/qmd` (fork): `src/store.ts` (indexing, FTS, fusion, `structuredSearch`),
  `src/vecindex.ts`, `src/llm.ts` (models), `src/mcp/server.ts` (REST), `WORKLOG.md`
- `agent-services/supervisor/conf.d/agent-qmd-daemon.conf`, `agent-services/scripts/qmd-watcher.sh`
- `agent-services/systemd/lloyd-qmd-cleanup.service` + `.timer` (the user-scope pair symlinked into `~/.config/systemd/user/`)
- `agent-services/conf/qmd-index.yml` (template), `~/.config/qmd/index.yml`, `~/.config/qmd/evalpin.yml`
- `scripts/maintenance/qmd_index_maintenance.py`, `scripts/qmd_fork_landing.py`, `scripts/automod/evalpin.py`
- `app/qmd_health.py`, `agent_mcp/vault.py`
- `eval/qmd_contention.py` — the join that prices contention on qmd's own card by parsing the daemon's own `/query` lines (§2's log) against the regression runner's windows. The card is whatever `agent-qmd-daemon.conf` pins — GPU 0 since 2026-12-08 (GPU 4 from 2026-11-10) — and since `evalpin.production_daemon` takes that conf's environment the pin sits on the same card, so the join measures a real contention; only the card's number moved when the stack did, and the docstring named the card it left until `3c64711c` (2026-11-24) said otherwise (#4474). Two tenants are co-resident with production qmd on that card, not one: the eval pin, and `agent-qmd-watcher`, which sets the same `CUDA_VISIBLE_DEVICES` in its own conf and re-embeds there — the join puts that load in both arms and cannot separate it, which `eval/measurements/qmd-contention-gpu4-2026-11-27.md` §8 states as a caveat (#4631). Read §7's measurement trap before quoting its figure.
- tests: `test_qmd_single_build.py`, `test_qmd_index_template.py`, `test_qmd_index_maintenance.py`, `test_qmd_fork_landing.py`, `test_qmd_query_shape.py`, `test_qmd_health.py`, `test_qmd_maintenance_health.py`, `test_service_health_check_qmd.py`, `test_qmd_doc_claims.py`, `test_qmd_contention.py`, `test_qmd_watcher_rerun.py`

## Review log

- **2026-10-22 — `stale`.** Full pass against the tree, both live configs and the running
  daemon (`vecIndex.vectors` 62,938, `rerank.fallbacks` 0, `[::1]:8181` only — an
  IPv4-literal `curl` still returns 000). The mechanisms all still run and the fork is
  unchanged (`lloyd` @ `079c9c9`, level with `origin/lloyd`, clean tree, no `src/` newer
  than the served `dist/`), and the 14 collections, the 11 `VAULT_SEGMENTS`, the three
  models, BM25 1.5/4.0/1.0, the five `QMD_*` knobs plus `QMD_FUSION_DEPTH=100`, watcher
  2/10/60 s, cleanup 04:45 with its timer enabled and active, `EMBED_PENDING_MAX_RATIO`
  0.25, the WAL gates 0.5 and 16 MiB, the keep- and release-list seeds and §8's paths all
  re-read true. Four sentences were not current. **§5** said the vec0 capacity verdict
  "is report-only": true until 2026-09-30, but #1897 made `_exit_code` return 1 on a
  fired `need_capacity`, and #3072 (2026-10-20) added the `capacity_approaching` band
  0.25 ≤ occ < 0.50 that is the notice-only half — the band is firing today (0.3128,
  536 MiB dead), so §5 now says which verdict reds the run and which one warns. **§6**
  said the pin's `evalpin.yml` "is a copy of `index.yml`": it stopped being one on
  2026-10-15 when #2728 narrowed subliminal in the live file alone, measured
  `collections_match: false` (#3158). **§4** said "every request" crosses
  `qmd_query`: the door is `/query` only, and `app/doc_corpus.py` and the maintenance
  script both hold sockets on `/health` and `/mcp` by design. **§1** described
  `qmd_fork_landing`'s verdict before #3030 widened `LANDED` to every local branch,
  linked worktrees included. §8 gained `eval/qmd_contention.py` and
  `test_qmd_contention.py`. Filed: **#3158** (the pin's drifted config, and a drift
  report that cannot say what drifted), **#3160** (the module-level list
  `app/routers/memory.py` kept beside its own `_VAULT_SEGMENTS` binding named
  `agents`, which is not a collection — a probe against it returns `{"results": []}`
  with HTTP 200, never an error — and omitted `architecture`, `lloyd`, `autonomy`,
  `backlog` and `people`, so Mission Control's memory search had five silently dead
  segments; the same list drove the `/api/memory/stats` walk and
  `app/routers/mc_ui.py::_summarize_memory`'s file count, so both under-reported the
  vault too. Fixed the day it was filed: both routers now bind
  `agent_mcp.vault.VAULT_SEGMENTS` themselves, which is what makes §2's "the 11 the
  recall searches" the searchable set rather than three hand-synced copies of which
  seven were really searched), **#3161** (`qmd-watcher.sh`'s cost comment still says 15
  collections / ~15,800 files where both configs declare 14 and `documents` holds 9,042;
  #2089's fix-shape applies) and **#3119**'s rebuild, to which this pass appended today's
  occupancy. Nothing in §2 or §7 was contradicted by the tree; §7's numbers stay
  2026-09-21-dated and are read as such.

- **2026-10-14 — §5 only: the WAL reset #2709 added.** One new bullet, describing
  `checkpoint_live_wal()` in `scripts/maintenance/qmd_index_maintenance.py` — where it
  runs in the acting path, the two conditions that gate it (a 50 % WAL-to-main ratio and
  a 16 MiB absolute floor), the `wal_checkpoint` block it writes, and why a busy result
  is recorded rather than fatal. Everything else on this page still carries the
  2026-09-25 date below; nothing outside that bullet was re-read on this pass. The
  claim it does NOT make is the important one: whether a resident WAL costs query
  latency has never been measured, so the bullet says the file is reset and stays quiet
  about what resetting it buys beyond the ~0.9 GB of disk.

- **2026-09-25** — `current`. Re-checked against the tree, both configs and
  the running daemon: fork at `079c9c9` on `lloyd`, level with `origin/lloyd`;
  the six `QMD_*` knobs in `agent-qmd-daemon.conf` (now including
  `QMD_FUSION_DEPTH=100`, §1 and §3); the 14 collections and the 11 the recall
  searches (`VAULT_SEGMENTS`); the three models in `index.yml` and
  `evalpin.yml`; BM25 weights 1.5 / 4.0 / 1.0; watcher 2 s / 10 s / 60 s;
  cleanup at 04:45; `EMBED_PENDING_MAX_RATIO = 0.25`; the kept Gemma backup;
  every path in §8. Corrected: §4 cited #302 for the two callers that bypass
  `_qmd_post`, but #302 is an older, closed rerank item that the finding had
  been merge-appended into, so the gap was unowned; it is #1498 now, and
  `semantic_candidates` has since started sanitizing. §8 was missing
  `test_qmd_maintenance_health.py`. Added: §6's candidate-build pin pattern and
  §7's warm figure at fusion depth 100. #1367 put its cap on task #81 only;
  the watcher still has no guard of its own, as §3 says.
- **2026-09-22** — `current`; the mechanism still runs (fork at `db52729` with
  `dist/` rebuilt and pushed to `origin/lloyd`, daemon serving `[::1]:8181` off
  that tree, #81 `up_next`, template↔live drift reporting 2 items) but three
  sentences were wrong, and all three were about *when work starts on its own*:
  pending embeddings are counted **per configured model**, so an embed-model edit
  is a trigger rather than inert and task #81's backfill had then no cap at all —
  it has one now, `EMBED_PENDING_MAX_RATIO` in §3 (#1367);
  `update()` empties `llm_cache` whole on every watcher cycle, so the cache both
  §2's retention and §7's measurement trap rely on is empty in practice — 0 rows
  after 13 h and 83 reranked documents (#1366; fixed 2026-09-24 in fork
  `d01b049`: a re-index keeps the cache, pruned to the 1,000 newest); and `_qmd_post` is not the one
  door, because `app/routers/memory.py` and `agent_mcp/backlog_similar.py` open
  their own sockets and read only `results` — their rerank fallbacks go uncounted
  and `memory_search` sends an unsanitized query (#302). Corrected too: the
  nightly cleanup also empties the cache and drops inactive documents and orphaned
  hashes, not only vectors; `lexMode` and the `update` pending-hint fix had no
  `WORKLOG.md` section (added as §8 on 2026-09-24); `agent-qmd-daemon.conf`'s
  documented one-line revert names the published `@tobilu/qmd` that was
  uninstalled on 09-19 (#1368); and §8 was missing `test_qmd_query_shape.py` and
  `test_service_health_check_qmd.py`. No vector or document count is pinned here
  any more — §3 says to read `GET /health → vecIndex.vectors`.
- 2026-11-21 — **stale**. The mechanisms all still run (daemon, watcher, cleanup timer,
  task #81, the side-copy route, the eval pins: `/health` answers `status: ok` with 95,723
  vectors, the cleanup timer fired 04:47:57 with exit 0, and both `/api/*/health` routes
  returned a genuine 7-day window — `window_clamped_to_hours` and `oldest_input` both
  null). What had moved under the prose: **§2** counted 14 collections and said the
  checkout's own docs were "not a collection" — `lloyd-architecture` was added 2026-11-10,
  so it is 15, and with the deployed `vault_search.architecture: both` the recall fans out
  over 12 names (`vault.VAULT_SEGMENTS`, re-measured). **§5** said the capacity band "is
  firing now and the rebuild is owed": the nightly of 2026-11-20 built **and** swapped a
  copy unattended — the first swap not performed by a person, and the reason the band is
  now silent at 0.6691 — so the swap count went from two to three, the decay rate is
  labelled as dated, and the paragraph's `22:00–04:00` shorthand is reconciled with its own
  arithmetic by naming the hour set the guard actually tests (hour 4 is inside, so the
  window closes at 05:00). Also corrected: the swap gate was given a lower occupancy bound
  it does not have, two retired `path:N-M` line citations (#3292) that had drifted off their
  functions, §8's contention join was still priced on GPU 0, and the first unattended swap's
  report was **not** cited at that date because its bytes had no committed witness — the
  doc's own rail refused the citation mid-edit, which is the point of it. Filed: #4473 (the
  cleanup unit
  still pins `CUDA_VISIBLE_DEVICES=0`), #4474 (`eval/qmd_contention.py` still said GPU 0,
  which `3c64711c` fixed on 2026-11-24),
  #4475 (no lower swap bound, and the first threshold night refutes the 0.35 calibration),
  #4476 (a test pins the literal `04:00` it parses as hour 4), #4478 (the missing fixtures —
  since landed, so §5 now cites all three of that night's reports by name).
  Verified unchanged: 15 collections' worth of template/live agreement (`drift_count: 0`),
  `qmd cleanup`'s three effects including `llm_cache` (`runCleanup` → `deleteLLMCache`),
  the 04:45 timer, the GPU-4 pin on the daemon and watcher, and task #81's `preferred_hours: [5]`.
- **2026-12-21 — `stale`.** Full pass against the tree, both configs, the fork, the live
  daemon and today's nightly report. The mechanisms all still run: fork unchanged at
  `079c9c9` on `lloyd` with BM25 1.5/4.0/1.0 still in `qmd/src/store.ts`, the five `QMD_*`
  knobs and `QMD_FUSION_DEPTH=100` still the daemon conf's `environment=`, `CUDA_VISIBLE_DEVICES="0"`
  on the daemon, the watcher and the cleanup unit (the #4473 fix landed), the 04:45 timer
  active and firing 04:47:39 today, every constant in §3 and §5 equal to
  `scripts/maintenance/qmd_index_maintenance.py` (`EMBED_PENDING_MAX_RATIO` 0.25, the WAL
  gates 0.5 / 16 MiB, 0.25 / 0.50 / 0.35 / 256 MiB, `SCHEDULED_BUILD_BUDGET_S` 2400, the
  hour set `{22,23,0,1,2,3,4}` and its single `.hour` branch), `config_drift` at
  `drift_count: 0` across template/live/pin, `qmd_query` still the only `/query` door,
  and §8's paths all present — including the two `eval/` pin-config citations. The WAL
  bullet is confirmed by the live run rather than by the 10-14 one: today's
  `wal_checkpoint` truncated a 1,676,815,312 B WAL to 0 with `need_prune` and `need_embed`
  both false, which is exactly the gate placement the bullet claims. Five statements had
  moved. **§2** counted 15 collections and a 12-name fan-out: `plans` was indexed
  2026-11-26 (#4276), so it is 16 and 13. **§5** said the build is priced by
  `SCHEDULED_BUILD_BUDGET_S`: since #4957 the guard tests a projection off pending hashes
  and the 2400 s constant is the fallback, and since #4654 an over-budget fresh build is
  spawned *detached* behind `~/.cache/qmd/.rebuild-inflight.json` instead of waiting for a
  terminal — so "a cycle holds one full re-embed" became "at most one in flight". **§5**
  also said the capacity band is NOT firing; today it fires (`capacity_approaching: true`
  at 0.4165, copy `rebuild-20261216` held and reused, `side_copy_swap` skipping at the
  0.35 ceiling), which is #4638's owed question in current numbers rather than a new
  mechanism, so it is appended there rather than filed twice. **§5**'s watcher watched two
  trees; `qmd-watcher.sh` watches three since the `lloyd-architecture` collection landed,
  which is the only reason a doc edit in this checkout reaches the index by itself. §8's
  test list was missing `test_qmd_watcher_rerun.py`. One finding is not this file: the
  comment closing the fan-out list in `agent_mcp/vault.py` still calls `plans` "not yet
  indexed" although `/query` answers through that collection today, so it is filed rather
  than fixed here. Filed: #5365. Appended: #4638.
