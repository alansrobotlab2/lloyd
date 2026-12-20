---
segment: architecture
tags: [architecture,subliminal,memory,prefetch]
type: architecture
updated: 2026-12-20
status: implemented
---

# Context Injection & Prefetch System

## Overview

Automatic context retrieval injected before every LLM call. The agent sees relevant
skills, facts, vault documents, recent sessions, backlog tasks, and background
signals without explicit tool calls.

The load-bearing constraint: **the system prompt stays byte-stable across turns so
vLLM's prefix cache hits.** All dynamic context is prepended to the *user message*
instead. Putting it in the system prompt — which is what the first implementation
did — invalidates the cache and forces a full re-prefill of the system prompt every
turn. This is why there is no timestamp in the platform hint.

Three layers of context injection operate independently:

1. **System prompt** (per-session, static): SOUL.md + memories + skills index +
   goal/plan/todos
2. **Prefetch** (per-message, dynamic, ≤300 ms): skills, facts, vault, sessions,
   backlog refs, ambient signals, IDE state, open loops (human turns only)
3. **Agent tools** (on-demand): `vault_recall`, `vault_search`, `fact_get`,
   `skills_search`, `memory_read`

## Architecture

```
User message arrives at app/routers/messages.py (or voice.py)
    │
    ├─→ build_system_prompt(todos, plan, goal, session_id)  [per-session, static]
    │   ├─ SOUL.md (identity + operating contract, and since 2026-09-08 the
    │   │   only home of the anti-compliance rules — the Python
    │   │   ANTICOMPLIANCE_DIRECTIVE that used to be prepended ahead of it
    │   │   was a second, already-diverged copy of the same six rules, and
    │   │   only the vault one was reachable by the promotion path (#465))
    │   ├─ <memory> — MEMORY.md + USER.md
    │   ├─ <available_skills> — names, plus a ≤100-char description on the
    │   │   30-day most-used skills since 2026-09-25 (`skills.index.descriptions:
    │   │   true`, budget 12,000 chars; `eval/measurements/skills-index-2026-09-25.md`)
    │   ├─ <goal> / <plan> / <active_todos>
    │   ├─ Platform hint  ← deliberately timestamp-free (prefix cache)
    │   ├─ Background-bash contract
    │   └─ Turn-discipline clause  ← pairs with IV stall rescue
    │
    ├─→ prefetch_context_async(text, session_id, plan_mode)   [per-message]
    │   │
    │   ├─→ drain_ambient_prefetch(session_id)      [loop thread, before any guard]
    │   │
    │   ├─→ drain_next_session_notes()              [loop thread, before any guard]
    │   │   The file-backed sibling of the ambient queue (#1516), gated on
    │   │   `is_user_session` since #2598 so a worker turn cannot eat the
    │   │   overnight brief — see [[ambient-context-injection]]
    │   │
    │   ├─→ SessionFocus.update(text)               [loop thread, in-memory]
    │   │   Accumulate weighted keywords, decay old by 0.75/turn
    │   │
    │   └─→ asyncio.to_thread → ThreadPoolExecutor(max_workers=6)  [≤300ms hard budget]
    │       ├─ Worker 1:  _search_skills()          Token overlap, metadata-hit required
    │       ├─ Worker 2:  _search_facts()           Entity extraction → fact lookup
    │       ├─ Worker 3a: _search_vault(lex)        QMD lex leg, short AND terms — lands when warm
    │       ├─ Worker 3b: _search_vault(lex+vec)    QMD hybrid; starts after 3a returns,
    │       │                                       straggles, result carried to next turn
    │       ├─ Worker 4:  _search_recent_sessions() Temporal queries only
    │       └─ Worker 5:  _search_backlog_refs()    #NNN / bare-number task IDs
    │       ⤷ stragglers abandoned at the deadline, left running detached
    │
    ├─→ _format_ide_state()                         [in-process MC state mirror]
    ├─→ open_loops_block()  [own 1-thread pool from t0, same wall; human turns] — assistant.md
    │
    ├─→ Memory nudge injection            [stream path only, every 20 user turns]
    │   <system-reminder> nudge to capture undocumented decisions
    │
    ├─→ log_turn_prompt_budget(prefetched_text)     [one PROMPT_BUDGET line/turn]
    │
    ├─→ persist role="subliminal" session entry     [#306, UI visibility]
    │
    └─→ run_query(messages, options)
        │
        ↓
    LLM sees: [system prompt] [history] [<context> block + user msg]
              ←── prefix-cached ──→     ←── uncached (~2-8KB) ──→
```

`prefetch_context_async` is awaited from [messages.py](../app/routers/messages.py)
(the `POST /api/message/stream` handler — `POST /api/message` was deleted in
`6a866ae1`, so there is one chat call site now) and
[voice.py](../app/routers/voice.py). Its cheap half
(ambient drain, next-session-notes drain, focus update) runs on the event-loop
thread in request order; the
budgeted search phase runs in a worker thread via `asyncio.to_thread`, so the
loop keeps serving other sessions, SSE streams, and Inner Voice while it waits.
Before 2026-09-03 the sync call blocked the loop for the full budget on every
message. Callers pass `plan_mode` through, and since #3082 the read that parameter
was threaded through to avoid happens only while something still needs the file: the
#2598 platform gate needs the session JSON exactly when the next-session store holds
a note, and the plan-mode fallback needs it only when the caller supplied no flag. So
a turn neither always reads that file nor never reads it — `_prefetch_prepare` asks
the note store first, which costs a lock and a parse of a document whose steady state
is an empty list, and reads the session JSON only if a reader can still be reached.
A store it cannot inspect counts as one that may hold a note, never as an empty one:
the failure this skip could introduce is a brief that is never drained, and that
leaves no log. Ambient turns (`build_ambient_turn`) skip prefetch.
The sync `prefetch_context` remains for scripts and tests.

Two things follow from *where* the call sits that are easy to miss. Nothing in
the *retrieval* half of this path gates on platform, and every session-backed
worker source posts to `/api/message/stream` — so an `autocode`, `autotriage`,
`youtube-digest` or `deep-research` turn is prefetched exactly like a chat turn
and leaves a
`role="subliminal"` row of its own. (A direct-path run — `run_prompt_on_primary`,
`autonomy.run_task` — calls `run_query` itself and is prefetched by nothing; see
[[background-runs]].) The one exception is the notes drain: #2598 gated it on
`is_user_session` precisely because worker turns *do* arrive here, and consuming
that channel is deleting it. And the 20-turn memory nudge lives in the **streaming**
handler only: the voice path calls `prefetch_context_async`
without it, so a session driven entirely through voice never sees one.

## Latency budget

`PREFETCH_BUDGET_MS = 300` is a **hard wall**. Workers are submitted to a
`ThreadPoolExecutor` and collected with `wait(..., FIRST_COMPLETED)` in a loop
against the remaining budget. Anything unfinished at the deadline is dropped for
this turn and logged:

```
prefetch budget=300ms exceeded, dropped=facts
```

**A leg that failed is not a leg that found nothing** (2026-11-10). Each worker
runs through `_tracked`, which hands back the failure the leg recorded on its
own thread (`_note_leg_failure`) beside its still-empty result. `_search_vault`
records `QmdUnavailable` instead of silently returning `[]`, and a leg that
raises is named rather than swallowed. The run logs

```
prefetch failed=vault:QmdUnavailable,vault_vec:QmdUnavailable
```

(the per-leg warning is rate-limited to one a minute per leg and exception
class), and when a source failed AND contributed nothing the block carries one
`<retrieval_unavailable>` line naming it, so the model does not read an outage
as evidence that nothing relevant exists. The vault is reported only when both
of its legs failed. A crash in the budgeted half itself no longer reaches the
route as a 500: `_recover_from_run_failure` puts the ambient entries and
next-session notes it had already drained back, and the turn runs with the
bare message.

The pool is deliberately **not** used as a context manager — `with` blocks on
`__exit__` until every future finishes, which would defeat the whole point.
`pool.shutdown(wait=False)` lets stragglers finish detached; Python GCs the pool
once their threads return.

Measured 2026-09-03 on this host (warm process, 189 retrievable skills from
208 dirs / 192 on disk, 1,235 backlog files,
QMD daemon on GPU 0):

| Worker | Before | After | Note |
|---|---|---|---|
| skills | ~83 ms | ~0.2 ms | token sets memoized on the cached skill dicts (re-counted 2026-10-20: 210 skill dirs in `~/obsidian/skills`, 12 quarantined by `status:` → ~198 retrievable; `~/lloyd/skills` still does not exist) |
| backlog (index refresh) | ~216 ms every 60 s | ~1.2 ms | incremental mtime scan (re-counted 2026-10-20: 3,018 `backlog/*.md`, ids 9–3080, not 328/498/1,235 — a full scandir+stat pass over them now measures 8.7 ms, which is what the 60 s re-stat costs; only changed-mtime files are re-parsed) |
| facts | ~5 ms warm | ~5 ms | ~150 ms once per process (entity index) |
| sessions | <5 ms | <5 ms | temporal queries only |
| vault lex leg | — | 6–50 ms warm; 0.5–1.3 s per cold term | 1–4 short calls; soft-waited 150 ms, then carried over |
| vault lex+vec | 1.1–2.6 s at 456 docs; ~2.5–3.0 s at the 2026-09-20 corpus | 52 ms p50 / 57 ms p90 after the lex leg (2026-09-24, fork `VecIndex`) | waited on in budget and fused with lex on the same turn; carried over only when a busy daemon makes it miss |

Before the fix every one of the last 20 logged turns hit the wall (301–348 ms):
vault was dropped 20/20 and facts 12/20. The vault number was structural — the
vec leg's query embedding costs 1.1 s even on a repeated query and 2.4–2.7 s on
a novel one, so the "~290 ms warm" that the old code comment cited was never
achievable. Facts (5 ms of work) were being starved: skill scoring re-tokenized
1.5 MB of skill bodies every turn and the backlog index re-read and YAML-parsed
328 files once a minute, both holding the GIL inside the budget window.

Two QMD facts shape the vault design:

- **The daemon serializes requests.** It is one node process; a lex query
  fired 50 ms after a vec query waits ~1.2 s behind it. So the hybrid leg is
  started only after the lex leg has returned (`after=` future), never
  alongside it.
- **The vec leg cannot be made to fit.** Rather than drop it every turn (and
  waste the daemon's GPU work), its result is stashed on the `SessionFocus` and
  injected on the *next* turn, labelled as such. See Worker 3.

- **A term the daemon has never seen is expensive.** The first lex query
  containing a new term costs 0.5–1.3 s (FTS pages cold); the same term is
  6–50 ms afterwards. So the lex leg is waited on for only
  `VAULT_LEX_SOFT_WAIT_MS` (150 ms) once every other required worker is in.
  If it is still running it straggles like the hybrid leg and its result
  carries over — the first turn on a new topic pays ~150 ms instead of
  pinning at 300 ms for nothing, and the second turn sees both legs' hits.

Because the daemon is serial, any other QMD client holding it — the previous
turn's hybrid straggler if turns come faster than ~3 s, or an autonomy task
calling `vault_search` with reranking on — pushes the lex leg past the budget
for that turn; the carried-over result from the previous turn still lands.
**Neither vault leg can ever appear in `dropped=`.** The drop list is built by
skipping both of them by name, because a straggling leg is not a loss — its
result carries over — so the only names that line can carry are `skills`,
`facts`, `sessions` and `backlog`. A lex leg that missed the wall shows up in
the debug line instead, as `vault=N(lex-straggling)`.
The wait loop only waits on the required
workers, so a turn ends as soon as the slowest of them returns rather than
sitting at the wall; the debug line `prefetch NNNms: ... landed=skills@1ms
facts@6ms vault@140ms` shows when each one arrived.

## Prefetch workers

### Worker 1: Skill search

- **Source:** the roots in `agent_mcp/skills.py::SKILLS_DIRS` — the one builtin
  root (`~/obsidian/skills/`) unioned with whatever `config.yaml
  skills.directories` names, deduped (#1294). `~/lloyd/skills/` was a second
  builtin root until 2026-11-09 (`e9e2d20e`): it never existed on this box, so
  the entry has been deleted from `_BUILTIN_SKILL_DIRS` rather than skipped at
  walk time, and `SKILLS_DIRS` is one path long on this host. Re-counted
  2026-12-20: 229 dirs, 218 retrievable, 11 quarantined by `status:` (218 dirs / 208
  retrievable / 10 quarantined on 2026-11-19). One walker decides
  what a live skill is: `prompt_builder` imports `iter_active_skills` and
  `is_quarantined_skill_file` from that module and takes its walk roots from
  `SKILLS_DIRS` rather than carrying its own copy, so the advertised index and
  the retrievable set cannot drift.
- **Method:** `_score_skill(skill, tokens, require_metadata_hit=True)` —
  `name×3.0 + desc×2.0 + tags×1.5 + min(body_hits, 4)×0.3`, plus
  `pseudo_query_hits × weight` when the #1490 Skill2Query arm is on
  (`skills.pseudo_queries.enabled`; the key is **absent from `config.yaml`**, so
  the code default — off — is what applies, and the cache
  that arm reads — `SKILL_PSEUDO_QUERIES_PATH` at `app/paths.py:227` — has never
  been generated, so the effective formula is the four terms above).
- **Metadata-hit gate:** a skill with zero name/desc/tag overlap scores 0.0
  regardless of body accidents (a pseudo-query hit counts as a metadata hit when
  the arm is on). Fixes #311, where generic stopword queries pulled
  powerpoint/youtube skills into graph-classifier sessions. Body hits are a
  tiebreaker, not a qualifier.
- **Output:** first skill full body (≤6000 chars), second skill excerpt (≤500 chars),
  planned together by `_skill_injection_plan`. `prefetch.skills.push` (P5's pull arm,
  shipped **true** on this host) is the kill switch for the whole plan: false injects
  neither body nor excerpt, leaving the index and `skills_read` as the only route, and
  the offer rows are still written with `landed: false` (#3305's attribution)
- **Thresholds:** ≥3.0 for the first, ≥4.0 for the second
- **Cache:** in-memory skill list, rebuilt only when a `SKILL.md` mtime changes
  (a `(dir, mtime)` signature over the walk roots is re-checked at most every 15 s,
  ~1 ms). The cache itself moved out of this module on 2026-11-09 (`e9e2d20e`):
  it is `agent_mcp/skills.py::load_skills_cached` with its own
  `SKILL_CACHE_CHECK_S = 15.0` (`agent_mcp/skills.py:389`), shared with
  `skills_search`, and `prefetch._get_skills_cached` is a thin wrapper kept
  because the eval runners and tests patch that name. Name/description/tag/body token sets are memoized on each cached dict
  by `skills._skill_token_sets` under a private `_tok` key, so scoring the
  whole set is one set intersection per skill (~0.2–1 ms; 283 skills when
  this was measured, 218 on 2026-12-20) instead of re-tokenizing 1.5 MB of bodies
  per turn.
- **Quarantine:** a skill whose frontmatter `status:` is one of `inactive`,
  `archived`, `disabled`, `retired`, `quarantined` is excluded from retrieval
  entirely while staying on disk. This is the lever for pulling a misbehaving skill
  out of circulation without deleting it — e.g. auto-generated bash-runbook skills
  the model echoes verbatim instead of acting on. The norm is `status: active`.
- **Plan mode pins the skill:** when the turn is in plan mode,
  `_pin_skill(skills_result, PLAN_MODE_SKILL)` binds `plan-mode-authoring` to the
  turn regardless of what the user typed — bound, not matched. (The older
  token-union augmentation this bullet used to describe is gone.)
- **Embedding re-order (chat only):** `_search_skills_for_turn` re-orders the
  lexical top offers with `app.skill_embed_rank` when `skills.embed_fusion` is on
  and the session is not background-shaped (2026-11-09: hit@1 0.510 → 0.686 on
  the 51-turn set). Scores stay lexical, so the injection gate is unchanged.

### Worker 2: Entity fact search

- **Source:** the fact tree at `_pipeline/vault-derived/facts/<Entity>/`
  (`app.paths.VAULT_FACTS_ROOT`, overridable by `LLOYD_FACTS_ROOT` so a
  rebuild can extract into a fresh tree). It was `~/obsidian/facts/` until
  the 2026-09 store migration moved the derived half out of the vault — see
  [[knowledge-graph]].
- **Method:** `_extract_entities_from_query()` ranks known entity *directories*
  against the query — task-id dispatch first (`#299`, `backlog_18` →
  `Task #N`), then verbatim-name substring, then squared token overlap
  normalized by both token counts, with deterministic tie-breaks →
  `_get_facts_sync(entity)` → drop expired/invalidated → sort by confidence
  (or, with `prefetch.facts.rank: relevance`, by `retrieval.fact_score`
  against the query's tokens with confidence as the tie-break — the zero-read
  scorer `fact_get`'s query path uses; no usable token falls back to the
  confidence order; #1482 rider 1, measured on LloydMemEval, see
  `eval/measurements/lloydmemeval-2026-09-25.md`).
  Both helpers live in `agent_mcp/retrieval.py` since the #340 module split
  and are re-exported from `agent_mcp/facts.py` under their old underscore
  names, which is what prefetch still imports.
- **Output:** top 2 entities × 3 facts each = ≤6 fact lines, each dated `(YYYY-MM-DD, conf c)` when its record has a date — `event_date`, then `valid_at`, a date in `source_doc`, then `created_at` (`prefetch.facts.dates`, code default on and absent from `config.yaml` here, with `LLOYD_PREFETCH_FACT_DATES` as the eval arm's override; +5 chars a line) — else `(confidence: c)` as before
- **Query (#4032, shipped on):** this leg and the skills leg search the raw message
  unless the turn is a short follow-up. A message carrying fewer than
  `FOLLOWUP_MAX_CONTENT_WORDS` (8) noise-filtered content words is handed to both legs
  as `focus.enrich_query(text)` instead — the arm exists because "and what about the
  other one?" reduces the skills query to the token `other` while the fuzzy entity
  matcher answers `one` with `Checkmate-in-One` and `Capital One`. It is **on** in
  `config.yaml` (`followup.focus_legs: true`), adopted on a ruling whose numbers are
  published, not one whose numbers were never written down: the A/B the arm was parked
  for — `eval/run_prefetch_followup_eval.py --arm raw,focus` over
  `eval/prefetch_followup_queries.yaml` — was run twice, byte-identical, on 2026-11-27
  by #4296's owed-check, was re-run on 2026-12-20 and came back with the same table; the
  focus arm won on both target rates (facts 0/3 → 2/3, skills 8/9 → 9/9, must-be-empty
  outcomes unchanged), which is every clause of the adoption rule that item carries.
  `eval/measurements/prefetch-followup-2026-11-27.md` holds those figures, the rule and
  the bound on it — the unchanged-must-be-empty clause is unfalsifiable at this n, so
  the adoption rests on the two target rates. The runner declares the singular `--arm`
  (`dest="arms"`), so a plural there exits 2 and buys no numbers — both prose cites of
  this command said the plural until #4394. `_search_recent_sessions` and
  `_search_backlog_refs` never take the enriched query — a temporal regex and a `#NNN`
  extraction are not topic searches. The default in `app/prefetch.py` stays False, so a
  config that omits the key keeps the raw message for all four legs.
- **No LLM:** pure regex + file reads

### Worker 3: Vault search (QMD)

- **Source:** QMD daemon on `:8181` — BM25 (`lex`) + vector (`vec`) search
- **Collections:** `memory, knowledge, projects, lloyd, work, sessions,
  architecture, autonomy, backlog` — nine **slots**, and the `architecture` one is
  filled by the switch the next bullet describes, so the request this host sends is
  **ten collections**. facts and skills are excluded (dedicated
  workers); personal and people are left to the explicit tool. The last three
  were added 2026-09-03: 8 of 20 eval queries expect docs there, and the
  agent's own design docs and task notes are what it needs mid-task. Warm lex
  cost for 6 → 9 collections: +5–30 ms. The tenth was measured on 2026-11-20 despite the
  daemon serializing: **+0.2 ms mean** on the lex leg, 86/86 inside the 300 ms budget and
  inside `VAULT_LEX_SOFT_WAIT_MS` warm and cold, hybrid unchanged.
  This list is also what keeps prefetch on qmd's **per-collection** path, and
  since #504 so does everyone else's: `_qmd_daemon_search` used to send
  `collections: []` for a caller whose list was a superset of `VAULT_SEGMENTS`
  (one global ANN scan instead of eleven exact ones, 2026-09-09), and that
  widening is now **reversed** — an unrestricted search names `VAULT_SEGMENTS`
  outright, because a global top-k starved the small collections (`autonomy` is
  ~1% of the corpus and lost 5 of 5 expected docs at a 40-row pool). Prefetch's
  list omits `personal`, `people` and `skills` at every mode — widening the
  architecture slot to two names cannot make it a superset of `VAULT_SEGMENTS` —
  and adds `sessions`, so it is a scope-restricted request either way: its own
  subset, `[:limit]` back with no fold, its pool equal to its answer, and none of
  the global fusion or per-collection-floor payload the recall path sends. That
  is the intended trade, not an oversight — prefetch is scoped deliberately and
  is on a latency budget.
- **Which `architecture` corpus it means** (`vault_search.architecture`, #1662,
  2026-11-10; the prefetch half of it fixed by #4392, 2026-11-20): the shipped value
  is `both`, and `agent_mcp.vault.architecture_collections` is now the one place
  that turns that setting into names — `["architecture"]` for `vault`,
  `["lloyd-architecture"]` for `repo`, both for `both`. Both lists are built from
  that one call: `apply_architecture_collection` edits
  `agent_mcp.vault.VAULT_SEGMENTS` (the explicit tools' fan-out, twelve names on
  this host) and `app.prefetch` splices it into `VAULT_COLLECTION_SLOTS` in place of
  the architecture slot. So under `both` the leg that injects `<vault-context>` into
  every turn searches **both** corpora: the qmd `architecture` collection —
  `~/obsidian/architecture`, 32 `.md` files on disk re-counted 2026-12-20 and still
  roughly a third shorter than the live tree (its newest file is `knowledge-graph.md`,
  2026-12-03), a clone of these docs refreshed only in patches, whose `subliminal.md`
  is still the 9,791-byte file dated 2026-08-23 — and `lloyd-architecture`,
  `~/lloyd/architecture`, this checkout's live pages (37 `.md` on 2026-12-20), edited
  and landed as code and re-indexed on a landing by `qmd-watcher.sh`. Before #4392 `app.prefetch` mapped mode→name
  itself with a `== "repo"` ternary that honoured one of the three modes, so under
  `both` every turn was handed the stale clone and none of the live docs. The
  widening
  changed no request shape — the list is still not a superset of `VAULT_SEGMENTS`,
  so the ask stays pool-equals-limit, which
  `tests/test_prefetch.py::test_vault_leg_sends_both_architecture_corpora_to_the_daemon`
  reads off the wire. What it cost is measured, on both paths. The recall path was
  priced first (+0.061 mrr_doc over the 79 doc-gold queries,
  `eval/measurements/architecture-collection-2026-11-10.md`); #4392's owed-check then
  re-ran the prefetch eval over the then-current gold set with and without the tenth
  name on 2026-11-20: merged doc_hit 0.186 → 0.233 and MRR 0.100 → 0.124, hybrid alone
  0.151 → 0.198, 4 paired gains and 0 losses, slots/query 3.33 → 3.30 — McNemar
  p=0.125, so at that n the gain is not significant and one of the four gains is a
  scorer substring coincidence. Ruling: **keep** `both` for prefetch permanently, the
  widening free on latency (`prefetch-4392-AB-20261120-105424.json` and
  `prefetch-4392-latency-20261120-105325.json`, both under `EVAL_BASELINES_DIR`).
- **Two legs, sequenced:**
  - **3a `lex` only** — 6–50 ms per call once the terms are warm, 0.5–1.3 s
    on a term's first sight. Waited on for at most 150 ms after the other
    workers land; if still running it straggles and stashes its result for
    the next turn (`_search_vault_lex_and_stash`). No new call starts within
    90 ms of the 2 s straggle deadline.
    Injected as this turn's `<vault-context>`. QMD's lex leg is FTS5 with
    implicit **AND**: every term must match, `OR` is not passed through, and
    one unmatched term returns nothing ("alfie servo shoulder pid" → 2 hits,
    plus "zzzqqq" → 0). A long focus-enriched query therefore returned
    nothing lexically. The leg now runs up to three short sub-queries (the
    message's own terms ordered by focus weight, the top focus keywords, up
    to two Tier-2 topic phrases; ≤4 terms each) and, when one returns
    nothing, drops its lowest-weight term and retries down to 2 terms (or 1,
    when the query itself is a single term like "qmd") — at most 6 daemon
    round-trips, fewer when the deadline is near. Results are merged by file,
    best score kept. Measured end to end: 21–25 ms on warm-term turns, ~150 ms
    on cold-term turns, with every other worker in by ~6 ms.
  - **3b `lex+vec` hybrid** — started only after 3a returns (the daemon
    serializes requests). **Since 2026-09-24 it lands on the same turn**: it
    costs 52 ms p50 / 57 ms p90 after the lex leg (the fork's in-memory
    `VecIndex` replaced the exact scans that made it 1.1–3.0 s), so the wait
    loop holds the turn for it up to the budget, and `_fuse_fresh_vault`
    merges it with 3a's hits. The two are not a superset of each other — on
    on the 2026-09-24 prefetch eval lex alone scored doc_hit 0.140, hybrid alone
    0.151, fused 0.221 (the 2026-11-20 re-measure of the same legs, tenth collection
    in scope, reads 0.093 / 0.198 / 0.233) — so neither replaces the other. Replaying the real
    `_prefetch_run` over the gold set as a first turn: hybrid landed 86/86,
    doc_hit 0.151 → 0.221, MRR 0.093 → 0.114 (7 queries better, 1 worse),
    turn p50 27 → 62 ms and p90 301 → 89 ms (the old path pinned 14 of 86
    turns at the wall behind a lex+hybrid pair it did not wait for). While 3a
    is still running on cold terms both legs get only the 150 ms soft wait.
    When 3b misses the budget behind a busy daemon it is stashed on the
    session's `SessionFocus` and merged into the **next** turn's
    `<vault-context>`, deduped against that turn's hits and rendered with
    `semantic hit from the previous turn's query` — the fallback, no longer
    the normal path. Its two legs get
    different text: the lex leg the message's short term list (AND
    semantics), the vec leg the focus-enriched sentence — with one string for
    both, the hybrid's lex component returned nothing on enriched queries.
    In the merge, `VAULT_CARRIED_MIN_SLOTS` (2) of the 5 slots are reserved for
    carried hits when there are any: lex scores are normalized per query, so a
    page of confident-looking lex misses used to evict the one semantic hit
    the previous turn found. A stash older than
    `VAULT_CARRY_MAX_AGE_S` (15 min) is discarded. When 3b lands in budget
    the stash it wrote is consumed on the same turn.
  - Why carry over rather than drop (the fallback): across five sample queries the vec leg
    contributed 1–4 results above the 0.5 floor that lex alone missed (e.g.
    "inner voice observer stall rescue": hybrid 4 hits, lex 0). Consecutive
    turns share most of their focus-enriched query, so a one-turn delay keeps
    most of that recall at zero added latency and zero added daemon load — the
    hybrid request was already being fired and thrown away every turn.
- **Query:** stopword-stripped on *both* legs — conversational framing ("tell
  me about X") drifts the vec embedding away from content, so the strip is not
  a lex-only concern. The two legs no longer get the same *text*: `lex_query`
  overrides the lex leg with the short AND-friendly term list while the vec leg
  keeps the focus-enriched sentence (see 3b). Before that they shared one
  string and the hybrid's lex component returned nothing on every enriched
  query.
- **Self-transcripts are dropped (#1511).** The `sessions` collection holds
  every chat's own export, so a prompt sent before retrieved the note holding
  it — prompt, tool result and answer — at score 1.00, and a re-run regression
  probe could pass from its own last answer. `_drop_self_transcripts` removes,
  from both the fresh and the carried hits, a `sessions/` note that is this
  session's own export or whose user turn repeats this message near-verbatim
  (`agent_mcp/transcript_self_hit.py`: ≥ 0.8 of its word 3-shingles and ≥ 0.95
  of its words; under 6 words never). Gold set unchanged; the four probe
  re-runs lost their echo 4/4. `prefetch.exclude_self_transcripts: false` is
  the switch; `eval/run_transcript_self_hit_audit.py` re-measures.
- **`skip_rerank=True`** in prefetch. The reranker rarely changes top-1 and
  mostly shuffles within top-5 — not worth the tax on a latency-critical path.
  Explicit `vault_recall` calls keep reranking on.
- **Output:** top 5 results, ≤500-char snippets, minimum score 0.5 (0.3 was too
  noisy)
- **Focus enrichment:** the query is augmented with conversation focus keywords
  (below)
- **Gating:** the `VAULT_MIN_QUERY_LEN` floor applies to the **hybrid leg
  only**. It is checked against the *effective* (focus-enriched) query inside
  `_search_vault`, and the lex ladder calls that function with
  `min_query_len=1` and `focus=None` — it has already built its own short term
  lists, and laddering a two-word query down is the whole point of 3a. So a
  12-character message still gets lexical hits and gets no semantic ones.

### Worker 4: Recent-session search

- **Gate:** only fires when `_TEMPORAL_RE` matches — "today", "yesterday",
  "earlier", "what did we", "last session", "discussed", "decided", …. Avoids
  adding session noise to non-temporal queries.
- **Method:** load the session index for the last 3 days, score with
  `_score_session` plus a +0.3 temporal baseline. A pure-temporal query with no
  content tokens ("what did we work on today?") returns the most recent sessions
  by date.
- **Output:** top 3, ≤200-char snippets

### Worker 5: Backlog task-ID refs

Task IDs in user text ("what's left on #294", "302 is resolved") consistently lose
the fact-lookup competition to entities sharing common words. This is a
precision-first parallel source that sidesteps that entirely.

- **Method:** regex `(?:#(\d{2,6})(?!\d)|(?<!\d)(\d{3,4})(?!\d))` casts a wide net;
  the precision gate is **existence in the live backlog index**. Unknown numbers
  are dropped silently. Both arms end in the right-boundary lookahead `(?!\d)`,
  so a digit run longer than the arm's budget yields **no** candidate rather
  than a truncated one: the pre-#4393 `#(\d{2,4})` had no right boundary, so a
  hashtagged date or timestamp matched its own first four digits and, the id
  space being dense, the existence gate confirmed that truncated id as a real
  but unrelated task. The `#` arm's budget is 6 digits because `#` makes an id
  unambiguous; the **bare** arm is deliberately left capped at 3-4 digits,
  because a bare 5-6 digit run is usually a year, a port or a timestamp and
  nothing tells it apart. What the boundary does not reach is a date written
  with separators: `#2026-04-21` and `dated 2026-04-21` each still capture
  `2026`, an open precision hole recorded on #4393.
  Live IDs span 9–5324 (9–387 when this was written, 9–3080 on 2026-10-20, 9–4391
  on 2026-11-19 — roughly a thousand new ids a month), which collides with HTTP status codes and millisecond
  values, so a **bare** number is also rejected when followed by a unit
  (`300ms`, `512mb`, `3 sec`) or preceded by code/port context (`HTTP 302`,
  `returned a 404`, `port 8080`, `BUDGET_MS = 300`). `#NNN` is never filtered.
- **Source:** `~/obsidian/backlog/*.md`, indexed by leading task ID. The
  directory is re-stat'ed every 60 s (5,261 `.md` files on 2026-12-20, 4,329 on
  2026-11-19, 3,018 on 2026-10-20; a full scandir+stat pass over today's 5,261 measures
  16.1 ms, so the minute boundary averages ~0.27 ms/s of
  GIL-held time) and only files whose
  mtime changed are re-read and parsed; the old rebuild re-parsed every file
  (~216 ms of GIL-held CPU landing inside the budget once a minute). A stale
  cache is retained on rescan failure rather than breaking prefetch.
  Frontmatter parsing is deliberately silent — several backlog files have malformed
  YAML and a warning per rebuild would flood `server.err`.
- **Output:** ≤3 refs, each with current title / status / priority / board plus a
  ≤300-char body excerpt. More authoritative than fact-store snapshots, so it
  renders ahead of `<facts>`.

## Ambient signal drain

Background producers (autonomy tasks, cron, Inner Voice) push
`AmbientPrefetchEntry` objects into a per-session in-memory queue via
`enqueue_ambient_prefetch`. `prefetch_context` drains it **first**, before the
`MIN_MESSAGE_LEN` guard — a short message shouldn't suppress an injection a
producer already decided was worth showing.

- `dedup_key` collapses repeat entries from the same producer (newest wins).
- Queue caps at `AMBIENT_PREFETCH_CAP = 5` per session; oldest evicted.
- At most `AMBIENT_PREFETCH_DRAIN_MAX = 3` are injected per turn; overflow is put
  back for the next turn. The drain sorts **newest first**, so what gets held
  over is the oldest — a producer that fired twice while the user was typing
  surfaces its fresher entry this turn, not its stalest.
- Entries carry `expires_at`; expired ones are evicted silently on drain.
- Rendered **first** in the context block, framed explicitly as passive: *"The user
  did NOT ask — reference them only if naturally relevant."*
- Each line carries `_server clock when queued: <stamp>`, the server's own reading
  of `enqueued_at` (#1197) — never a date the producer composed.

### The next-session-notes sibling (#1516)

The same `_prefetch_prepare` also drains a **file-backed** channel,
`drain_next_session_notes()` → `<next-session-notes>` inside the same `<context>`
envelope, rendered second (after ambient, before skills). It exists because the
ambient queue is per-session and in-memory: a 03:00 pass with no session to name
has nothing to enqueue into. Three differences matter — it survives a restart, it
holds a note for **exactly one turn** (consuming it is deleting it), and since
#2598 the drain is gated on `is_user_session` so an overnight worker turn cannot
eat the brief meant for the first human one. Caps, TTL, and the write doors are
[[ambient-context-injection]]'s to state. Its badge in `_messages_subliminal.py`
is `notes`, filed between `ambient` and `skills` because that is where
`_format_context` renders it, so the persisted row names the single-use brief the
turn consumed (#3081).

## Conversation focus tracking

Per-session keyword accumulator that maintains awareness of what the conversation is
about. Solves the "stateless prefetch" problem — without it, "what about the PID
gains?" produces garbage vault results; with it, the query inherits "alfie servo
shoulder joint" from earlier turns.

### Tier 1: Keyword accumulator (zero cost)

In-memory `SessionFocus` per session:

```python
class SessionFocus:
    keyword_weights: dict[str, float]  # word → cumulative weight
    turn_count: int
    topics: list[str]                  # secondary-model topic phrases
    topics_turn: int
    last_access: float
```

- **Update:** each message decays all existing weights by `FOCUS_DECAY = 0.75`,
  evicts anything below 0.1, then adds this message's keywords at +1.0. Trailing
  punctuation is stripped first so a sentence-final `servo.` accumulates onto
  `servo` rather than a separate key.
- **Thread safety:** the tracker is mutated from the loop thread (`update`,
  topic extraction) and read from prefetch worker threads (`enrich_query`, the
  vault carry-over stash), so every access takes the instance lock; the registry
  itself is guarded by a module lock around LRU eviction.
- **Output:** `enrich_query()` appends extracted topics + top-6 focus keywords
  (weight ≥ 0.3, excluding words already in the message) to the hybrid vault
  query; `lex_subqueries()` builds the short term lists for the lex leg.
- **Noise filtering:** ~150-word `_FOCUS_NOISE` set stripped before accumulation.
- **LRU eviction:** max 50 tracked sessions; least-recently-accessed evicted.
- **State:** in-process only, lost on restart. Acceptable — focus rebuilds within
  2–3 turns.

### Tier 2: Secondary-model topic extraction (background, async)

Every 5 turns (after ≥3 turns of context), `_maybe_extract_focus` fires a background
call extracting 3–5 topic phrases from the last 10 user/assistant messages:

```
User messages → secondary model → ["servo PID tuning", "Alfie shoulder joint", "motor temperature"]
```

- **Endpoint:** `_endpoint(job)` in `app/secondary_models.py` picks the alias per
  job and passes it through `resolve_model_alias("secondary")`. **There is no
  secondary slot on this box any more:** `secondary_enabled` is **false** as of
  2026-09-20 (`551e9044`, "Retire the secondary slot and put DiffusionGemma
  (djev) on GPU 2"), the llama.cpp Qwen3.6-35B-A3B at port `:8091` is not running
  (`curl :8091/v1/models` → no connection), and GPU 2's 24 GiB card carries the
  djev engines instead (`:8010` vLLM / `:8011` structured — a 24 GiB card is
  single-tenant for either, so the two flags are an either/or and
  `start-djev.sh` refuses on the VRAM check). So every one of these calls — focus
  topics, capture summary, fact extraction — resolves `secondary` → `primary` and
  lands on vLLM at `:8096`. That is the designed behaviour, not a degradation
  (`server.py` reconciles the supervisord process against the flag on every boot),
  and the rewrite logs itself once per name. Two riders: `title` is pinned to
  `primary` independently of the flag by `JOBS_ON_PRIMARY` (#551's measured
  routing, `eval/secondary-routing/decisions.yaml`), and when a job lands off its
  *decided* engine, `_endpoint` says which one at INFO (#1445) — because when the
  slot was retired, `voice` moved with every guard green and nothing named it.
  The queueing sentence below is still true, it is just a queue behind the user's
  own turns now rather than behind a second engine's jobs.
- **Timing:** background `asyncio.ensure_future()` after the turn completes — zero
  user-facing latency.
- **One-turn delay:** results are available on the NEXT message, not the current one.
- **Filtering:** injected context blocks (`<context>`, `<system-reminder>`,
  `<memory>`, `<daily_notes>`) are stripped from the transcript so the extractor
  doesn't summarize its own prior injections.
- **Prompt:** "Extract 3-5 short topic phrases (2-4 words each), one per line"
- **Temperature:** 0.0. **Timeout:** 15 s, non-fatal. Kept only if 2–6 words.
- **Attempt accounting:** `mark_topic_attempt()` is called whether or not
  topics came back. Previously an empty or failed extraction left
  `topics_turn` untouched, so the model call re-fired on every subsequent turn
  instead of every 5. Both outcomes now log at INFO. Note the tracker is
  in-process: a backend restart resets `turn_count`, so a session has to reach
  5 turns without a restart before Tier 2 fires at all.

### Focus example

```
Turn 1: "lets look at the alfie servo configuration"
  Focus: [alfie, servo, configuration]

Turn 3: "try increasing the D term to reduce oscillation"
  Focus: [pid, gains, shoulder, oscillation, alfie, servo]

Turn 5: "what about the PID gains?"  ← only 25 chars
  Enriched query: "what about the PID gains? pid gains motor temperature alfie servo"
  Vault finds: Alfie Shoulder GPIO Setup, Closed-Loop Stepper Control
```

## Context block format

Sections render in this order (`_format_context`):

```xml
<context>
<ambient-signals>
Background producers queued these signals for you. The user did NOT ask —
reference them only if naturally relevant to what they're saying now.
- **[autonomy:task-42]** Nightly reflection finished with 2 config fixes
  _server clock when queued: 2026-10-20 04:12 UTC_
  > [≤800 char body]
</ambient-signals>
<next-session-notes>
A background pass left these notes for the next session, and this turn is the
first to read them — the channel holds them exactly once, so they will not
appear again. …
- **[nightly-reflection]** QMD index rebuilt with the decoded-path fix
  _written: 2026-10-20 03:40 UTC_
  > [≤ NEXT_SESSION_CONTENT_MAX char body]
</next-session-notes>
<skill name="autonomy-error-handling" score="14.5">
[full skill body, ≤6000 chars]
</skill>
<skill name="upstream-bug-triage" score="13.5" excerpt="true">
[excerpt, ≤500 chars]
</skill>
<backlog-refs>
- [Task #294] "Harness stall rescue" — in_progress, high priority, lloyd board
  [≤300 char body excerpt]
</backlog-refs>
<facts>
- [Lloyd] Vault search added to prefetch pipeline (confidence: 0.75)
- [QMD] QMD is installed at version 1.0.8 (confidence: 1.0)
</facts>
<vault-context>
- **Alfie Servo Settings** (score: 0.93, file: projects/alfie/servo-settings.md, line: 41): PID gains shoulder=0.8/0.1/0.05...
- **2026-04-13 Daily Notes** (score: 0.56, file: memory/2026-04-13.md): Discussed servo tuning approach...
</vault-context>
<recent-sessions>
- [2026-09-02T11:19] (primary, 24 msgs): servo tuning | shoulder oscillation
</recent-sessions>
<skill-hint>No skills matched automatically. If this looks like a repeatable
workflow, call skills_search before proceeding.</skill-hint>
<ide_state>
  open_folder: /home/alansrobotlab/lloyd
  visible_file: app/prefetch.py
  open_tabs: [app/prefetch.py, config.yaml]
</ide_state>
</context>

[original user message]
```

**Skill hint** fires only when no skill matched AND the message isn't a
continuation. `_CONTINUATION_RE` matches openers like "ok", "yes please", "let's
go", "continue", "sounds good"; messages under 15 chars also count. Only the
closed forms of "please …" and "let's …" count — "please review the module" and
"let's build a new feature" start new work and keep the hint. Continuations
never start a new workflow, so the nudge would be pure noise. The old
low-confidence branch (hint when a skill matched but scored below
6.5 — the constant has since been removed) was dropped — the model trusted low-confidence
auto-picks ~95% of the time regardless, so it cost ~65 tokens per firing for
nothing.

**IDE state** is read from the in-process MC state mirror (`app.mc_state.get_ide_snapshot`)
— no HTTP round-trip — and spliced in just before the closing `</context>` tag.
Only for a session that is not background-shaped (2026-11-10): the IDE is the
human's, and a worker turn — most of prefetch traffic — was being handed
whatever file Alan had open as if it were its own context.

**`<retrieval_unavailable>`** is spliced the same way when a source failed and
contributed nothing (see "Latency budget").

**What is searched vs what is shown.** `prefetch_context(_async)` takes an
optional `query_text`: the text retrieval searches and the focus tracker learns
from, while the returned message still ends with the caller's `text`. The voice
route passes the transcript with its `[Speaker]: ` tags stripped
(`voice.strip_speaker_tags`, `livekit.voice_turn.prefetch_strip_speaker`, on):
on the 81-query prefetch eval (2026-11-10) the `[Alan]: ` prefix cut merged
doc_hit 0.210 → 0.148 and MRR 0.113 → 0.064, because the name became a query
term every spoken turn and took the top focus weight.

**The clock is not here.** A `<now>` line rides on the turn tail
(`prompt_layout.clock_line`, `harness.prompt_layout.clock`), after the user's
text, not in this block — see `architecture/harness.md` P1.

## Subliminal capture (#306)

The injected prefix is ephemeral: it goes to the harness but the session JSON would
otherwise never see it. `app/routers/_messages_subliminal.py` recovers it by
diffing `prefetched_text` against the original `text` and persists it as a
`role="subliminal"` message right after the user message, so the chat UI can show
what the agent actually saw.

Five injection shapes are classified (first match wins), in this order:

| Kind | Marker |
|---|---|
| `memory_nudge` | leading `<system-reminder>` (checked before `prefetch`, so a nudge+`<context>` combo surfaces as the nudge) |
| `ambient_envelope` | leading `<ambient ` (text is *inside* the wrapper, so the whole thing is the injection) |
| `prefetch` | leading `<context>` |
| `session_state` | leading `<session_state>` |
| `memory_delta` | leading `<memory_delta>` |

Source badges are detected by tag presence, in rendering order: `ambient`,
`notes`, `skills`, `backlog`, `facts`, `vault`, `sessions`, `hint`, `ide`, `loops`,
`state`, `memory_delta` — twelve names over the ten section tags in
`prefetch.CONTEXT_SECTION_TAGS`, the two extras being `state` and `memory_delta`,
which ride the P1 turn tail rather than the context block. `notes` is
`<next-session-notes>`'s badge: #3081 found the section rendered since #1516 with
no entry in the list at all, so a turn that consumed an overnight brief persisted
without naming it. `tests/test_prefetch.py::test_every_rendered_context_section_has_a_badge`
now asserts every tag in `CONTEXT_SECTION_TAGS` has a marker here (`skill`
matched as `<skill `, since `<skill>` never renders), so the two lists cannot
drift in silence again. Scripts that filter by role skip these entries for free.

The prefix is recovered by stripping `"\n\n" + text` from the end of the
prefetched text; a single `"\n"` separator is accepted too. Without that, a
memory nudge firing on a turn with no `<context>` block (nudge + `"\n"` + text)
fell through to the envelope branch and the user's own text was persisted as
part of the "injection".

**A `subliminal` row is a record, never an input.** It is written to the session
JSON *after* the user message and is read back by nobody who talks to the model.
`load_and_compact_session` filters to `user`/`assistant`/`tool`/`system` before
it counts a single token, and `_prepare_messages_for_harness` filters again to
`user`/`assistant`/`tool` — so the injected block reaches the engine exactly
once, inside the turn that built it, as the prefix on that turn's user message.
That is the point: the prefix is rebuilt fresh every turn from the current
message and the current focus, and replaying last turn's would be both stale and
paid for twice. The same two filters are why a script that walks a session by
role skips these entries for free.

**`role="thinking"` is the same trick, used again.** `_messages_thinking.py`
follows this module's precedent deliberately — one entry per reasoning phase,
a role no transcript producer has a branch for, `content` left empty as a
second layer — and it lands on the same side of both filters. See [[harness]].
The one place the two roles used to share a fate: the `/compact` slash command
rewrote `data["messages"]` to the conversation-only set, discarding every
`subliminal` and `thinking` row in the session. Since D11 (2026-09-24) it is a
queued turn that folds into the persisted `data["compaction"]` record and never
rewrites the messages, so both kinds of row survive it (see [[harness]], D11).
Sessions compacted before that lost them for good.

The same prefix is passed to Inner Voice as `subliminal_context`, trimmed to
`_SUBLIMINAL_PROMPT_CHAR_CAP` (4000) chars so the observer can tell when the
primary is following documented procedure rather than freelancing — see
[[inner-voice]]. The trim is two-stage and head+tail at both stages: each
`<skill>` body is windowed to 1800 chars *first*, then the whole block to 4000.
A single head-only cut used to spend the entire budget on one skill body and
drop exactly the small sections — facts, vault hits, IDE state — that tell the
observer what the primary actually knew.

## Post-session enrichment

Background tasks fired via `asyncio.ensure_future` after a turn completes
(`app/post_capture.py`):

### `_post_session_capture`

1. Skips already-`captured` sessions — but **only for the summary half.** Since
   #1159 fact extraction has its own per-session `fact_watermark` and is *not*
   suppressed by `captured`; a summary is written once, extraction follows the
   turns that arrive after it. The gate is 3 human turns past the watermark —
   `FACT_EXTRACT_MIN_NEW_USER_MSGS` at `app/post_capture.py:323` — the same
   threshold the old `_MIN_TURNS_FOR_EXTRACTION` carried, but applied to the human
   turns **past the
   watermark** rather than to the session total, which is what makes it an event
   gate instead of a per-turn one — and since #1647 it counts human turns
   (`_human_user_messages` / `_machine_user_row`, which exclude `[System: Background task ...`
   rows), because a watchdog's injected turn used to arm extraction on a session
   nobody spoke in.
2. Exports the session as searchable markdown — **on every pass**, not only the
   first (2026-11-10). The export used to live inside the once-only summary
   half, so the `sessions` collection held each chat's opening and nothing
   after it (47 of 106 exports with a surviving JSON were short, 163 of 301
   user turns unsearchable). An already-`captured` session is now re-exported
   each turn, written only when the rendered text changed so an idle pass does
   not wake the watcher; `scripts/maintenance/reexport_sessions.py` repaired the
   exports written before. A user session goes to
   `vault-derived/sessions/` — which is why `sessions` is a QMD collection the
   vault worker searches — and a background one to
   `vault-derived/sessions-background/`, which qmd does not watch. The watcher
   *embeds* on every change, and the background sessions that reach this task
   are ~70 a day (479 in the week to 2026-09-10, against 99 chats; re-counted
   2026-10-20 the other way round — 17 chats and 2,932 background files touched in
   the last 8 days, because autocode and the triage agents are now the bulk of the
   tree). Either way the ratio is the argument for step 3 below. A
   background session then stops here, marked `captured`, without steps 3–5:
   the summary, the daily note and fact extraction are about the user's day.
   Only chat-path turns fire this task, so what arrives is the session-backed
   workers; an autonomy or `run_prompt_on_primary` run's record is its session
   JSON. See [[background-runs]].
3. Builds a ≤4000-char transcript and asks the secondary alias for a summary —
   which today means the primary, see Tier 2. A
   `TRIVIAL` verdict marks the session captured and stops.
4. Appends the summary to the daily note.
5. Past the turn gate, extracts durable facts and writes them through
   `_fact_add` into `_pipeline/vault-derived/facts/<Entity>/` under category
   `session-extracted`. Confidence 0.75, provenance `EXTRACTED`, linked to
   the source session. Cuts fact-extraction latency from the 11-hour nightly cycle
   to seconds.
6. Marks `captured` via `mutate_session` — never writes the stale snapshot back,
   because the model call can take 10+ seconds during which new turns may append.

### `_maybe_extract_focus`

Tier-2 topic extraction (above).

### Memory preservation nudge

- **Trigger:** every 20 user turns within a session
- **Method:** `<system-reminder>` prepended to the (already prefetched) user message
- **Content:** reminds the agent to call `memory_add` or `fact_add` for undocumented
  decisions
- **Purpose:** prevents context loss during compaction

## Tuning constants

| Constant | Value | Purpose |
|----------|-------|---------|
| `PREFETCH_BUDGET_MS` | 300 | Hard wall on the parallel phase; stragglers dropped |
| `MIN_MESSAGE_LEN` | 10 chars | Skip search workers (ambient still drains) |
| `SKILL_THRESHOLD_FIRST` | 3.0 | Min score to inject first skill |
| `SKILL_THRESHOLD_SECOND` | 4.0 | Min score to inject second skill (excerpt) |
| `SKILL_BODY_MAX` | 6000 chars | Max first skill body |
| `SKILL_EXCERPT_MAX` | 500 chars | Max second skill excerpt |
| `SKILL_CONSTRAINTS_MAX` / `SKILL_EXCERPT_CONSTRAINTS_MAX` | 1000 / 300 chars | Hard-constraint lines (uppercase MUST/NEVER/…, outside fences) carried from past the cut (#657) |
| `_BODY_HITS_CAP` | 4 | Cap on body-token hits in skill scoring |
| `FACT_MAX_ENTITIES` | 2 | Max entities to look up |
| `FACT_MAX_PER_ENTITY` | 3 | Max facts per entity |
| `VAULT_MAX_RESULTS` | 5 | Max vault results |
| `VAULT_SNIPPET_MAX` | 500 chars | Max chars per vault snippet |
| `VAULT_MIN_SCORE` | 0.5 | Min vault relevance score |
| `VAULT_MIN_QUERY_LEN` | 25 chars | Skip vault for short queries (post-enrichment) |
| `SESSION_PREFETCH_LIMIT` | 3 | Max recent sessions |
| `SESSION_PREFETCH_DAYS` | 3 | Session lookback window |
| `SESSION_PREFETCH_SNIPPET_MAX` | 200 chars | Max chars per session snippet |
| `BACKLOG_MAX_REFS` | 3 | Max backlog refs per turn |
| `BACKLOG_CACHE_TTL` | 60 s | Backlog index rescan interval |
| `BACKLOG_BODY_EXCERPT_MAX` | 300 chars | Max backlog body excerpt |
| `AMBIENT_PREFETCH_CAP` | 5 | Max queued ambient entries per session |
| `AMBIENT_PREFETCH_DRAIN_MAX` | 3 | Max ambient entries injected per turn |
| `FOCUS_DECAY` | 0.75 | Per-turn keyword weight decay |
| `FOCUS_TOP_K` | 6 | Focus keywords used to enrich vault query |
| `FOCUS_MIN_WEIGHT` | 0.3 | Min weight for a keyword to be used |
| `FOCUS_EXTRACT_INTERVAL` | 5 turns | Topic extraction frequency |
| `FOCUS_MAX_SESSIONS` | 50 | Max tracked sessions before LRU eviction |
| `VAULT_CARRY_MAX_AGE_S` | 900 s | Max age of a carried-over hybrid vault result |
| `VAULT_LEX_MAX_TERMS` | 4 | Terms per lex sub-query (AND semantics) |
| `VAULT_LEX_MIN_TERMS` | 2 | Ladder floor when a sub-query returns nothing |
| `VAULT_LEX_MAX_CALLS` | 6 | Cap on lex round-trips per turn |
| `VAULT_LEX_DEADLINE_MARGIN_S` | 0.09 s | No new lex call this close to the ladder deadline |
| `VAULT_LEX_SOFT_WAIT_MS` | 150 | Max extra wait for the lex leg once other workers are in |
| `VAULT_LEX_STRAGGLE_MAX_S` | 2.0 s | Ladder deadline once the lex leg is straggling |
| `VAULT_CARRIED_MIN_SLOTS` | 2 | Vault slots reserved for carried-over hits |
| `SKILL_CACHE_CHECK_S` | 15 s | How often the skill-dir mtime signature is re-checked. Lives in `agent_mcp/skills.py:389` since 2026-11-09 — it was `_SKILL_CACHE_CHECK_S` in `app/prefetch.py` until the cache moved |
| `FOLLOWUP_MAX_CONTENT_WORDS` | 8 | Content-word floor below which the facts and skills legs may get the focus-enriched query, when `prefetch.followup.focus_legs` is on (#4032; on since 2026-12-20) |
| `PROMPT_BUDGET_CHARS` | 80,000 | Shared system+injected budget `log_turn_prompt_budget` measures the turn against (`prompt_builder`). Nothing is truncated at it — an overrun is a loud `over_budget=True` in the `PROMPT_BUDGET` line, not a silently cut identity file |

## Files

| File | Purpose |
|------|---------|
| `~/lloyd/app/prefetch.py` | Prefetch layer: 5-worker parallel search under a hard budget, `SessionFocus`, context formatting, IDE state |
| `~/lloyd/app/prompt_builder.py` | System prompt assembly (SOUL.md + memories + skills index + goal/plan/todos + turn discipline) |
| `~/lloyd/app/routers/messages.py` | Integration: prefetch call, 20-turn memory nudge, subliminal persistence, post-session task dispatch |
| `~/lloyd/app/routers/voice.py` | Same prefetch call on the voice path |
| `~/lloyd/app/routers/_messages_subliminal.py` | #306 injected-prefix extraction, classification, and `role="subliminal"` entry shaping |
| `~/lloyd/app/post_capture.py` | Post-session capture, markdown export, fact extraction, focus topic extraction |
| `~/lloyd/app/secondary_models.py` | Secondary-model endpoint resolution + capture/fact/focus prompts |
| `~/lloyd/app/sessions_io.py` | Ambient prefetch queue (`enqueue_ambient_prefetch` / `drain_ambient_prefetch`) |
| `~/lloyd/agent_mcp/vault.py` | `_qmd_daemon_search`, `_qmd_strip_stopwords`, QMD payload construction |
| `~/lloyd/agent_mcp/retrieval.py` | `extract_entities_from_query`, `get_facts_sync` — the real home since the #340 split; `agent_mcp/facts.py` re-exports both under their `_`-prefixed names, which is what prefetch imports |
| `~/lloyd/app/compaction.py` + `app/routers/_messages_harness_adapter.py` | the two role filters that keep `subliminal` (and `thinking`) rows out of the prompt |
| `~/lloyd/agent_mcp/skills.py` | `_iter_skills`, `_score_skill`, `_tokenize`, `_query_tokens` |
| `~/lloyd/agent_mcp/session.py` | `_load_session_index`, `_score_session` |
| `~/lloyd/agent_mcp/subliminal.py` | **Removed 2026-09-03, in `f5789b71`.** Legacy `subliminal_recall` tool (keyword extraction + a full SOUL.md dump). Zero calls across the 40 sessions on disk, and SOUL.md is already in the system prompt. The `subliminal` QMD collection in `qmd-index.yml` is unrelated and stays. |
| `~/lloyd/eval/run_prefetch_eval.py` | Prefetch-path retrieval eval: lex leg, hybrid straggler, and their merge, scored against `vault_recall_queries.yaml` expect_docs |
| `~/lloyd/tests/test_prefetch.py` | Hermetic tests: capture helpers, focus tracking, task-ref precision, skill-score memo, budget drop + carry-over, leg ordering, session-index window, incremental backlog index |

## Infrastructure

| Service | Port | GPU | Purpose |
|---------|------|-----|---------|
| QMD daemon | 8181 | GPU 0 | Hybrid BM25 + vector search, embedding model (`Qwen3-Embedding-0.6B-Q8_0` since 2026-09-21, `embeddinggemma-300M-Q8_0` before; the fork in `~/lloyd/qmd`). Single node process — serializes requests. **Vec-leg timing was corpus-proportional under the exact per-collection scans: 2.5–3.0 s at the 2026-09-20 index (15,850 files / 38,907 chunks). The fork's in-memory `VecIndex` removed that: 52 ms p50 / 57 ms p90 for prefetch's hybrid call on 2026-09-24, so the leg lands in budget.** The one thing that does NOT scale with corpus is the *fixed startup tax*: `embed ≈ vec ≈ chunk+1` ms on every query, warm, any text, any leg (39 ms on a 6-char word). 3.0 s is the worst case for a straggler, so a 500 ms carry-over is safe; lex leg 10–80 ms and AND-only |
| vLLM primary (Qwen3.8-Flash-Next-nvfp4, 262,144 ctx) | 8096 | GPU 1 (RTX PRO 6000, `--gpu-memory-utilization 0.9345`) | Main agent model, and since 2026-09-20 the *only* chat-completions engine: it serves capture/fact/focus/title extraction too, because the `secondary` alias rewrites to it |
| djev (DiffusionGemma 26B-A4B) | 8010 vLLM / 8011 structured | GPU 2 (RTX 3090) | What replaced the llama.cpp secondary slot in that GPU's memory (`551e9044`, `secondary_enabled: false`). Structured decisions only — rank/classify/triage — **not** a chat alias, so no Tier-2 job routes here; the two engines are an either/or on a 24 GiB card. Not Inner Voice either: the observer is pinned to `primary` in config.yaml after a 4B briefly landed in this GPU's slot and intervened on 40% of judged events |
| Qwen3-TTS (qwen3-tts) | 8093 | GPU 3 | Voice output, vLLM-Omni (`--omni`), `livekit.tts.api_url`, `agent-tts-omni`. The **vendored** server at `:8090` was retired 2026-11-10: nothing listens there now, `livekit.tts.fallback_url` has been `""` since (so a clause the primary cannot speak is logged "not heard" rather than retried elsewhere), and the guardian's watch moved from `agent-tts` to `policy.TTS_PROGRAM = "agent-tts-omni"`; see [[voice]] |
| lloyd-mcp aggregator | 8500 | — | All agent tools |

## Evaluation

`eval/run_eval.py` + `eval/vault_recall_queries.yaml` — hand-written queries over
the live personal vault, scored for `entity_hit` / `doc_hit` / `topk_overlap`
against expected entities and documents. Written to baseline retrieval before and
after graph-vote re-ranking changes. The gold set is **88 queries** re-counted
2026-12-20 (single 19, multi-hop 19, hard 12, technical 18, fuzzy 11, recent 9), not the 20
this page counted on 2026-09-20 — it stood at 81 until `15bc6fc5` (2026-11-10)
added the five extra `technical` ones, and #4357 (2026-11-24) took it 86 → 88 with two
rows naming `plans/` documents — and `run_prefetch_eval.py` loads the same
file, so its "dev set of 20" is 88 too. The size is self-declared in a `GOLD SET SIZE`
comment in the yaml and `tests/test_eval_corpus_guard.py` re-counts it against the rows,
so a growth is loud rather than silent. #1552 re-pointed every `expect_docs` path that had gone
unreadable, so any comparison against an artifact older than that is void.

**Baselines left the repo:** `app.paths.EVAL_BASELINES_DIR` is now
`~/lloyd-data/eval/baselines/`, and what lives there is **nightly** — one
`nightly-YYYYMMDD-*.json` a day at ~06:00 UTC, 126 artifacts as of 2026-10-20.
`baseline-20260920-005445.json` no longer exists on disk (#2846 swept it), so the
table below is history, not a current reading: doc_hit was 15/20 on a
**20-query** set and `entity_hit` 1.00 counted facts, not docs. Current nightly
(`nightly-20261020-20261020-060645.json`, `leg=dev`, 81 queries,
`matches_production_defaults: true`, avg 848 ms against a 4,800 ms nightly
budget): **doc_hit 0.704 · mrr_doc 0.527 · entity_hit 0.877**, and by category
doc_hit is fuzzy 0.909, technical 0.818, single 0.684, recent 0.667, multi-hop
0.632, hard 0.500 — the same shape as the old table, with fuzzy/technical
near-solved and the misses in hard + multi-hop.

The 2026-09-20 artifact, on the 20-query set (`leg=prod-defaults`, the only one
that advertised `matches_production_defaults: true` — the graph-vote artifacts
carry `expand_graph: true` and do not), rerun after the #380 Phase 0b expectation
audit voided all prior baselines for entity-side metrics:

| Metric | Value |
|---|---|
| Overall MRR | 0.497 |
| entity_hit | 0.50 |
| ent_recall | 0.40 |
| fER | 0.375 |
| multi-hop MRR | 0.513 (4th of 6 categories — the weakest is `technical` at 0.237) |
| Latency | 4,281 ms |

Two things to be honest about:

1. **Both headline claims this table carried from 2026-08-06 were measurement
   bugs, and neither is a quality finding any more.** The 0.022 multi-hop figure
   came from `eval/run_eval.py` bucketing those queries under `"multi-hop"` while
   `eval/vault_recall_queries.yaml` labels them `multi_hop` (underscore), so the
   category was scored out of a bucket nothing read; measured correctly it is
   0.513, mid-pack, and the real weakest category is `technical` (0.237) for the
   source-file reason above. And `entity_hit`/`ent_recall`/`fER` sat pinned at
   0.50/0.40/0.375 across all 16 nightly artifacts 2026-09-03→09-20 because 9 of
   46 `expect_entities` named entity directories that do not exist —
   unsatisfiable-by-construction expectations, the same defect the corpus-census
   bullet describes. The #878 guard (`997a244`, 2026-09-20) landed *after* this
   reading, so the entity trio is pre-fix and moves on the next nightly: re-read
   the newest artifact rather than these four lines.
2. This measures `_vault_recall`, the *explicit tool path* with reranking on — not
   the prefetch path, which uses `skip_rerank=True`, a 300 ms budget, and
   focus-enriched queries. The prefetch path has its own eval (below); the two
   are not comparable — different limits, score floors, and query text.

### Prefetch-path eval

`eval/run_prefetch_eval.py` runs the `vault_recall_queries.yaml` set (81 queries
on 2026-11-10, the day this section's first table ran; 88 re-counted 2026-12-20 — it was 20 when
this section was first written, and the second table is from then) through the vault leg as
deployed, as a *first turn* (fresh `SessionFocus`, no prior context — the
hardest case), and scores `doc_hit` / MRR against `expect_docs` for the lex
leg, the hybrid straggler, and their merge (what the next turn injects). Run it
twice back to back to see cold-term and warm-term latency; hit rates are the
same either way. Outputs land in `eval/baselines/` (gitignored). `--prefix`
prepends a string to every query — `--prefix "[Alan]: "` is the voice shape.

| 2026-11-10, 81 queries | lex doc_hit | hybrid doc_hit | merged doc_hit | merged MRR |
|---|---|---|---|---|
| plain | 0.099 | 0.160 | 0.210 | 0.113 |
| `[Alan]: ` prefix | 0.074 | 0.086 | 0.148 | 0.064 |

| Metric | 2026-09-03 before | after (cold terms) | after (warm terms) |
|---|---|---|---|
| lex doc_hit | 0.20 | 0.35 | 0.35 |
| hybrid doc_hit | 0.20 | 0.50 | 0.50 |
| merged doc_hit | 0.25 | 0.60 | 0.55–0.60 |
| merged MRR | 0.127 | 0.253 | 0.24–0.25 |
| lex p50 / p90 | 940 / 1462 ms | 1336 / 1641 ms | 39–41 / 76–695 ms |
| lex landed in budget | 25% | 10% | 85–95% |
| hybrid p50 | 2.35 s | 2.18 s | 1.32 s |

"Before" is the first run, with 6 collections, one enriched string for both
hybrid legs, a 2-term ladder floor that skipped single-term queries, and no
reserved carried slots. The hit-rate gain comes from the three added
collections and the per-leg hybrid queries; the latency gain is the soft wait
(cold-term turns no longer sit at the wall) plus warm FTS pages. Known
remaining misses: expectations under `skills/` (excluded by design — the
skills worker covers them), `technical` queries whose expected docs are source
files (`agent_mcp/…`, `app/…` — the vault leg does not grep code; the explicit
tool does), and `technical`-style entity misses. Multi-hop is no longer on
this list: the 0.022 that justified it was a bucket-name bug (see Evaluation).

The #380 Phase 0b audit is worth remembering as a methodology note: 9 of 46
`expect_entities` were *unsatisfiable* — no entity directory contained the string —
so they silently capped `ent_recall`/`fER` and masked graph changes. The rule
applied was to remove an expectation only when factually wrong, and replace it only
with the genuinely correct answer, never an easier target.

## History

- **2026-03-24:** Phase 3 deployed via `appendSystemContext` in OpenClaw — cache
  invalidation discovered
- **2026-03-27:** Cache problem analyzed; design doc for context event migration
- **2026-03-28:** Phase 3.5 — `context` plugin hook added to OpenClaw core,
  subliminal migrated to ephemeral injection
- **2026-04-05:** Lloyd migration — system moved off OpenClaw; subliminal replaced
  by `app/prefetch.py`
- **2026-04-14:** Active Memory (#289) — vault search added as a third parallel
  worker, conversation focus tracking, inline fact extraction, memory nudge
- **2026-04-20:** qmd `searchVec` patch + embedding LRU cache; `PREFETCH_BUDGET_MS`
  hard budget introduced with drop-on-timeout
- **2026-06:** Ambient signal drain (#295 Mechanism 1); subliminal capture as
  `role="subliminal"` session entries (#306)
- **2026-07:** Skill scoring `require_metadata_hit` gate (#311); low-confidence
  skill-hint branch removed
- **2026-08-06:** Retrieval eval expectation audit (#380 Phase 0b); new official
  baseline
- **2026-08:** Backlog task-ID ref worker; recent-session worker; IDE state block;
  plan-mode synthetic skill tokens
- **2026-09-03:** Doc rewritten against the code — worker count corrected 3 → 5,
  latency budget, ambient/backlog/session/IDE sources, #306 capture, eval baseline
  and its scope caveat documented
- **2026-09-03 (perf/efficacy review):** prefetch moved off the event loop
  (`prefetch_context_async`); skill token sets memoized + mtime-gated skill
  cache; incremental backlog index; vault split into lex leg (lands) + hybrid
  straggler carried to the next turn, sequenced because QMD serializes; bare
  task-number unit/code exclusions; session-index cache keyed on window; focus
  keyword punctuation, locking, and topic-attempt accounting; single-newline
  nudge capture; `ide` badge; `tests/test_prefetch.py` added. Follow-ups the
  same day: `agent_mcp/subliminal.py` deleted (`f5789b71`); observer subliminal cap made
  head+tail with `<skill>` blocks trimmed first; continuation regex no longer
  swallows "please X" / "let's X"; memory-nudge turn counter ignores ambient
  and background-task rows; `eval/run_prefetch_eval.py` added with a first
  baseline. The eval then drove a second round: three more collections,
  per-leg hybrid queries, the single-term ladder floor fix, a 150 ms soft
  wait with lex carry-over, and reserved carried slots — merged doc_hit
  0.25 → 0.55–0.60
- **2026-09-08:** `ANTICOMPLIANCE_DIRECTIVE` deleted from `app/prompt_builder.py`
  (#465 — SOUL.md's own copy is the only one now); `log_turn_prompt_budget`
  added to `app/prefetch.py` so the injected half of the turn is measured against
  `PROMPT_BUDGET_CHARS` beside the system half (#466)
- **2026-09-11:** audited against the code again. Corrected: the fact tree
  moved out of the vault to `_pipeline/vault-derived/facts/`; the secondary
  slot is live and is a 35B on llama.cpp, not a stopped gemma-4B; `dropped=`
  can never name a vault leg; the 25-char floor binds the hybrid leg only;
  the two hybrid legs no longer share a query string; 20 eval queries, not
  21; backlog ids now span 9–890. Added: what becomes of a `subliminal` row
  after it is written (both role filters, and the hard compaction that
  destroys it), the `role="thinking"` sibling, worker turns being prefetched
  exactly like chat turns, and why prefetch keeps qmd's per-collection path
- **2026-11-01:** (#3471) the source-badge list above stayed eleven names in the
  same order, but a name is now claimed only when its marker OPENS a line of the
  row's text (`re.search(r"(?m)^" + re.escape(marker), …)`) instead of appearing
  anywhere in it. Every section the list names is emitted at column 0 — the
  renderer joins its parts with newlines inside `<context>`, and the
  `<ide_state>` splice lands on text ending in a newline — so no rendered section
  lost a badge, while a tag a producer merely QUOTED stopped charging the row for
  a section that never arrived: 72 of 13,272 persisted rows over-reported on the
  2026-10-27 corpus (`facts` 51, `ambient` 45, `hint` 37, `sessions` 33, `notes`
  14, `skills` 1), one of them a `<vault-context>` bullet quoting
  `<next-session-notes>` in backticks. The property is "the marker opens a line",
  not "this section was rendered" — prose that quotes a tag at column 0 still
  mints it, and the detector cannot be tightened further, because
  `_section_spans` builds its regex from `CONTEXT_SECTION_TAGS` and so never sees
  `state` or `memory_delta`

## Review log

- **2026-09-20 — stale.** Corrected in place: the eval baseline table had drifted a full point on every row it printed (MRR 0.359→0.497, entity_hit 0.65→0.50, ent_recall 0.47→0.40, fER 0.392→0.375, latency 5,063→4,281 ms) and its headline "multi-hop MRR 0.022 / retrieval effectively does not work" was a bucket-name bug in `run_eval.py` (`"multi-hop"` vs the query set's `multi_hop`) — measured correctly it is 0.513, and the entity trio is itself pinned by unsatisfiable `expect_entities` until the #878 guard's next run. Also: the QMD vector leg's 1.1–2.6 s was a 456-doc world and reads ~2.5–3.0 s on the current 15,850-file index (it is corpus-proportional; only the ~39 ms startup tax is constant); the corpus sizes in the latency section (283 skills / 328 backlog) are roughly half- and quarter-true (189 retrievable, 1,235). Filed #1298 (committed qmd template drifts from the live `~/.config/qmd/index.yml`, two collections point at non-existent paths), #1299 (`sessions-background/` exports are indexed by nothing while the indexed session corpus runs 21 user files against 1,593 background files per week), #1300 (the nightly retrieval-eval reader averages baselines across a query-set change with no corpus gate). Activity notes left on #407 and #1064, where auto-dedupe merged two unrelated findings.
- **2026-09-24 — recall research pass** (`architecture/recall-research-2026-09-24.md`).
  The hybrid leg's 1.1–3.0 s was measured again and is gone: 52 ms p50 / 57 ms
  p90 after the lex leg on the 86-query prefetch eval, because the qmd fork's
  in-memory `VecIndex` replaced the per-collection exact scans. The leg now
  lands on the same turn and is fused with the lex leg (`_fuse_fresh_vault`);
  carry-over is the busy-daemon fallback. First-turn doc_hit 0.151 → 0.221.
  - **2026-10-20 (`stale`):** Re-checked every path, number and flag against the
    tree. Mechanism claims held (budget, constants, worker table, carry-over,
    fusion floor 5, filters, the two role filters, the `subliminal`-is-a-record
    rule). Corrected: **the secondary slot is retired** — `secondary_enabled:
    false` since `551e9044` (2026-09-20), nothing serves port `:8091`, djev's
    DiffusionGemma owns GPU 2, so Tier 2 runs on the primary and `title` is pinned
    there by `JOBS_ON_PRIMARY` (#551); the infra table now says so. qmd's
    **global-scan widening is reversed** (#504): an unrestricted search names
    `VAULT_SEGMENTS` instead of sending `collections: []`, so the superset sentence
    is gone. The **`POST /api/message` sync chat path no longer exists**
    (`6a866ae1`) — one chat caller plus voice — which also retires the "sync path
    has no nudge" clause; the platform-neutrality claim is now scoped to the
    retrieval half, because #2598 gated the notes drain on `is_user_session`. Added
    the **`<next-session-notes>` drain** (#1516/#2598) to the flow and the section
    list, and the five shapes + ten badges in `_messages_subliminal.py`. Corpus
    counts re-measured: 210 skill dirs / ~198 retrievable / 12 quarantined, 3,018
    backlog files with ids 9–3080, a full backlog stat pass at 8.7 ms, 17 chat vs
    2,932 background session files touched in the last 8 days. Evaluation section:
    the gold set is **81 queries**, `eval/baselines/` is now
    `~/lloyd-data/eval/baselines/`, the cited `baseline-20260920-005445.json` has
    been swept, and the live reading is the nightly (doc_hit 0.704 / mrr_doc 0.527
    / entity_hit 0.877 on 2026-10-20). `#1299` verified still open. Filed **#3081**
    (the notes section is invisible to the subliminal badge list) and **#3082**
    (`_prefetch_prepare` re-parses the whole session JSON on the event loop for one
    `platform` field, which voids the `plan_mode` pass-through this page still
    claims saves that read).
- **2026-10-20 (#3081, code).** `_SUBLIMINAL_SOURCE_TAGS` has a `notes` entry for
  `<next-session-notes>`, filed between `ambient` and `skills` because that is
  where `_format_context` renders the section, so a turn that consumed a nightly
  brief persists one. The list is now **eleven** names against the nine tags in
  `prefetch.CONTEXT_SECTION_TAGS` (the two extras being the turn-tail `state` and
  `memory_delta`), which supersedes the "ten badges" count in the entry above.
  `tests/test_prefetch.py` pins the badge, its rendering position read off
  `_format_context`'s own output, and a guard that fails the suite on a section
  added to the renderer without a badge — the drift nothing caught until the page
  was re-read against the code and filed as #3081. The enumeration sentence in
  *What the persisted row carries* is itself read now:
  `tests/test_architecture_coverage_doc_claims.py::test_the_subliminal_page_enumerates_the_badge_tuple_the_code_carries`
  extracts it and compares it, name for name, to the tuple.
- **2026-10-20 (#3082, code).** `_prefetch_prepare` now reads the session JSON only
  while one of its two readers can still be reached: it peeks the next-session store
  first and parses the session file iff a note is pending or the caller passed no
  `plan_mode`, so the steady-state chat turn parses nothing at all. This supersedes
  the parenthetical in the filing entry above — the pass-through saves that read
  again — and the size of it is measured, not the 2026-09-03 stall class: on
  2026-10-20 `json.loads` of the median session (132,251 B) cost 0.38 ms and of the
  largest live file (2,570,184 B) 7.55 ms, median of 7 in-process calls, while the
  peek that stands in for the read costs 0.051 ms on a drained store — all against
  `PREFETCH_BUDGET_MS = 300`. The session-file count was ~12.4k that day and grows
  daily, which is why the entry quotes sizes rather than a census.
  The gate is untouched and still asks `is_user_session` whenever a note waits, which
  is why `tests/test_next_session_notes.py` needed no edit, and each reader now does
  its own read-if-absent so whichever runs first pays for the parse once.
  `tests/test_prefetch_session_meta_read.py` pins zero `_read_session_meta` calls on
  the supplied-flag/empty-store turn through both `_prefetch_prepare` and
  `prefetch_context_async`, exactly one when a note is waiting, one when
  `plan_mode=None`, the drained empty-notes store shape read cross-process, and a peek
  that raises treated as pending rather than empty. The sentence above is itself
  pinned now:
  `tests/test_architecture_coverage_doc_claims.py::test_the_subliminal_page_states_the_read_rule_the_prefetch_code_enforces`
  extracts it, requires it to name both readers and the decider, refuses the two
  retired claims it has carried, and re-observes all three outcomes against the live
  function so the prose cannot drift from the code.
- **2026-11-20 — stale.** Every mechanism claim held against the tree at
  `3372e01b` (the 300 ms wall and the 6-slot non-context-manager pool, all 38 tuning
  constants and their values, the nine prefetch collections, eleven badges over nine
  section tags, the carry-over age and `VAULT_CARRIED_MIN_SLOTS` 2-of-5, both role
  filters, the notes-drain `is_user_session` gate, the background-session IDE gate,
  the 20-turn nudge on the stream path only). Corrected: the skills worker's second
  builtin root `~/lloyd/skills/` is **gone** from `_BUILTIN_SKILL_DIRS` (`e9e2d20e`,
  2026-11-09), so `SKILLS_DIRS` is one path here and the inventory is 218 dirs / 208
  retrievable / 10 quarantined; the skill cache is `agent_mcp.skills.load_skills_cached`
  with `SKILL_CACHE_CHECK_S` at `agent_mcp/skills.py:389`, not `_SKILL_CACHE_CHECK_S`
  in this module; `skills.pseudo_queries.enabled` is absent from `config.yaml` rather
  than set false; the fact-extraction gate is `FACT_EXTRACT_MIN_NEW_USER_MSGS` over
  `_human_user_messages`, not `_MIN_TURNS_FOR_EXTRACTION` / `count_human_user_turns`;
  the vendored TTS server on `:8090` is retired (2026-11-10) with
  `livekit.tts.fallback_url: ""`, so the fallback chain names no lowest-priority
  link; the gold set is 86 queries (`15bc6fc5`, 2026-11-10), which also reconciles
  this page's own 81-vs-86 disagreement; backlog is 4,329 files with ids spanning
  9–4391. Added: `prefetch.followup.focus_legs` (#4032 — off, A/B unrun) and what
  `vault_search.architecture: both` does and does not reach. Filed **#4392**
  (prefetch's vault leg names only the vault's stale `architecture` clone, never
  `lloyd-architecture`, under the shipped `both`) and **#4393** (the `#`-arm of the
  task-ref regex has no right boundary, so `#20260421` cites Task #2026 today and
  every 5-digit id will cite a wrong task from ~2027-04); both confirmed by running
  `_search_backlog_refs` and the two live collection lists, not by reading.
- **2026-12-20:** re-read against the tree; **stale** — the mechanisms all still hold
  (badge tuple 12/10, budget, the #4392 `architecture_collections` single mapper, the
  #4393 right boundary, #4267's one session walk, the 15 s skill cache and its
  still-absent pseudo-query cache all re-verified), and what moved was measurements and
  two claims the tree has since answered. Corrected: the skill inventory (229 dirs /
  218 retrievable / 11 quarantined), the backlog store (5,261 files, ids to 5324, and a
  re-stat pass re-measured at 16.1 ms — the averaged-GIL figure was a factor of ten off),
  the gold set (86 → 88 queries, `technical` 16 → 18, #4357 the growth), and the vault's
  `architecture` clone (32 files, newest 2026-12-03; the "qmd reports 36" parenthetical
  was the *repo* collection's count, dropped as unresolvable). Both #4392 owed legs
  landed on 2026-11-20, so the tenth collection is no longer "unmeasured" and the
  `both`-for-prefetch cost is recorded rather than open. `prefetch.fact_date` was a
  phantom key — the real switch is `prefetch.facts.dates` — and `prefetch.skills.push`,
  the live kill switch for the whole skill-push plan, is now named. The `focus_legs`
  bullet no longer says the A/B is unrecorded: it was run on 2026-11-27 and the focus
  arm won on both rates, which is the filed item, not a doc fix.
