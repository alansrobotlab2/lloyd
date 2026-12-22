---
relations:
  related-to:
  - architecture/memory.md
  - architecture/autonomy.md
segment: architecture
summary: 'Knowledge graph: markdown fact files as the fact layer, one SQLite store
  (app.kg_store) for edges, aliases, the entity registry and the fact index, the
  extraction chain that writes them, the declared-identity gate in front of it,
  and the rules that came out of the 2026-08-22 wipe and the 2026-09-03 merge
  incident.'
tags:
- architecture
- knowledge
- memory
type: reference
updated: 2026-12-17
status: implemented
---

# Knowledge Graph

Atomic facts with provenance and temporal grounding, a typed entity edge graph,
and the retrieval built on top. Facts stay human-readable markdown, browsable
in Obsidian. Everything structural lives in one SQLite file.

**Two principles, and they are not the same one:**

1. *The markdown fact files are the fact layer.* They can be read, edited and
   diffed by a person, and the store's index is derived from them.
2. *The store is the only write path for structure.* Edges, aliases and the
   entity registry are not derivable from the markdown, and nothing outside
   `app.kg_store` opens the database.

---

## Layout

```
_pipeline/vault-derived/
├── facts/<Entity>/<Entity>-<category>.md   # THE FACT LAYER (49,472 files, 2026-11-17)
│                                            # YAML frontmatter + generated body
└── kg.sqlite                                # THE STORE (190 MB, WAL, 2026-11-17)
    ├── entities   name, kind, definition, source_hash, timestamps
    ├── aliases    surface -> canonical, with kind and origin
    ├── edges      typed, with provenance, evidence, supersede chain
    ├── facts_idx  derived from the markdown; `facts_idx.reindex()` rebuilds it
    └── meta       schema_version, last_reindex, migrated_at
```

There is no `kg` command. The index is rebuilt by calling
`store().facts_idx.reindex(root=…)` — what `kg_rebuild.py`, `repair_fact_ids.py`,
`entity-resolution-sweep.py` and `kg_migrate_to_sqlite.py` each do at the end of
a pass. Two comments in `agent_mcp/facts.py` once told a reader to run
`kg reindex`; `15bc6fc5` (2026-11-10) removed them, so no comment now points
at a command that does not exist.

Derived and rebuildable at any time: `facts_idx`, `_pipeline/relations-index.json`
(document co-occurrence — written by `scripts/memory/rebuild_index.py` and by nothing
else, #1148), `_pipeline/relations-index-typed.json` (typed frontmatter relations —
written and read by `scripts/memory/next-gen-memory/relations_index.py`),
`_pipeline/content-hashes.json`, entity overview files, QMD vector collections.
The two relation indexes are separate files on purpose: until 2026-09-21 both
writers wrote the same path with different schemas inside scheduled task #24, and
the second overwrote the first every cycle.

Not derivable, and therefore backed up: the edge graph, the alias table, merge
history and hand-review state. Fact *content* can be re-extracted from the vault;
the fact that two entities are related, and who decided so, cannot.

### Scale (table: 2026-09-04 → 2026-09-11)

| Metric | Count | 2026-09-08 | 2026-09-04 |
|---|---|---|---|
| Entity directories | 25,155 | 23,812 | 23,571 |
| Fact files | 68,834 | 62,410 | 61,394 |
| Indexed facts | 284,146 across 25,159 registered entities | 222,532 / 23,816 | 205,573 / 23,567 |
| Edges | 59,061 total, 46,114 active | 18,753 / 14,049 | 6,703 / 4,029 |
| Nodes with ≥1 edge | 12,825 — 51% coverage | 6,564 — 28% | 3,304 — 14% |
| Aliases | 3,919 (2,541 case, 1,268 punct, 61 suffix, 49 semantic) | 3,874 (… 1 semantic) | unchanged |
| Entity kinds | 16,732 system, 4,204 entity, 1,245 unclassified, 1,057 concept, 709 skill, 659 doc, 448 task, 59 person, 18 project, 17 subsystem, 14 pipeline, 1 model | 16,678 / 4,171 / 951 / 703 / 631 / 425 / 256 / 1 | |
| Fact files with duplicate IDs | 0 | 0 | 15,825 |
| Provenance coverage | 27.9% (79,293) | 7.9% (17,687) | 0.37% (755) |

Read the columns as a rate, not a snapshot: the pipeline runs 6x/day and these
numbers move between two queries in the same session.

Re-measured 2026-09-18T04:30Z, same queries: **26,110 entity dirs · 71,868 fact
files · 314,613 indexed rows over 27,528 indexed entities · 78,606 edges with
53,002 active · 14,086 nodes with ≥1 edge (54% of the registry) · 4,028 aliases
(2,541 case, 1,378 punct, 61 suffix, 48 semantic) · kinds: 16,953 system, 4,258
entity, 1,331 concept, 1,271 unclassified, 744 doc, 711 skill, 518 task, 164
person, 87 project, 61 subsystem, 23 pipeline, 1 model · 0 fact files with a
duplicate ID inside them.** Two things in that re-measure are not growth:
`provenance_pct` is now effectively 100% (314,566 of 314,613 rows) because the
gate's own metric counts the column, while the columns it meant to protect —
`created_at` and `source_doc` — are NULL on 204,733 and 204,768 rows (65%), so
two-thirds of the store still cannot be dated or attributed; and a re-run of the
junk gate's own predicate (`looks_like_junk_entity`, `source_doc` unresolved) over
the live tree names **977** entity dirs that
`looks_like_junk_entity` rejects, against a gate that demands 0 — the gate that
was never re-run after the junk was injected (2026-09-09), not a new defect.

**Both of those blocks measure a tree that no longer exists.** The live store
was wiped on 2026-09-22 and re-extracted whole by a completed rebuild that
swapped in on 2026-09-23 (*The rebuild*); the 977 junk dirs, the 4,028
mechanical aliases and the undated two-thirds went out with the old tree.
Re-measured 2026-10-18 on the current one: **15,164 entity dirs · 41,557 fact
files · 161,168 indexed rows · 85,416 edges with 50,558 active · 15,200
registered entities · 239 aliases · `created_at` and `source_doc` NULL on 0
rows.** Re-measured 2026-11-10 (read-only): 17,024 entity dirs · 48,049 fact
files · 197,898 indexed rows · 101,748 edges with 60,195 active · 17,029
registered entities · 281 aliases. Re-measured 2026-11-17
(read-only): **17,480 entity dirs · 49,472 fact files · 204,814 indexed rows ·
105,666 edges with 62,514 active · 17,485 registered entities · 292 aliases**,
with `created_at`/`source_doc` NULL on 6 rows again — bench-scratch residue
indexed from `/tmp` paths outside the fact tree, filed **#4227**. Re-measured
2026-12-17 (read-only): **19,971 entity dirs · 57,578 fact files · 247,316
indexed rows · 126,638 edges with 74,988 active · 19,977 registered entities ·
357 aliases**, with `created_at` NULL on 0 rows and `source_doc` NULL on 4. Those
4 are not the #4227 residue — 0 indexed rows now name a `/tmp` path, so that
residue is gone — but one file in the extraction tree, under the data root at
`_pipeline/vault-derived/facts/Bash/Bash-tool-contract.md`: four STATED
facts an autonomy session wrote naming no document. `facts.py` requires a
`source_doc` only when the provenance is machine-derived, so the STATED default can
be written without one, while `kg_rebuild.py`'s `provenance_pct` gate wants 100 and
carries STATED facts through `fact_add` on its own way to that number — filed
**#5281**.
The provenance gap this section called outstanding is closed — that is
exactly what the rebuild bought. What the swap did not re-grow is the
mechanical alias table (the sweep rebuilds it tier by tier) and the
conversation-origin edges (#51 below).

The 09-04 column is not history for its own sake: everything between it and
09-08 was **one day of the pipeline running again**. #24 had been paused since
2026-09-04 by a `kg_rebuild.py freeze` whose rebuild never passed its gate, and
nothing un-paused it, so the graph simply stopped growing and the only record
of that was a `status:` line in a vault file. Edges nearly tripled and node
coverage doubled on the first day back. Treat a flat edge count as an outage
signal, not a quiet week. The three days to 09-11 are what that looks like
sustained: edges tripled again and node coverage passed half the registry.

Provenance *was* the outstanding one until the 2026-09-23 swap: the rebuilt
tree carries `created_at` and `source_doc` on every indexed row (0 NULL on
2026-10-18), and the 0.37% floor — every fact written before the extractor
started recording those columns, which could never be dated after the fact —
went out with the deleted tree, so the rebuild was the repair, not more
dilution. Until then the column had outrun its own metric: as of 2026-09-18
`provenance_pct` read ~100% (314,566 of 314,613 rows carry a `provenance`)
while `created_at` was NULL on 204,733 rows and `source_doc` on 204,768, so
two-thirds of that store could not be dated or reverted. A one-word column is
not the same fact as a date and a source. Duplicate fact IDs used to sit beside it
here; they were repaired in place on 2026-09-08 and the tree has held at zero
since, see *The rebuild*. The semantic-alias jump from 1 to 49 is the one row
that is not growth — see *The declared-identity gate*.

---

## The store

`app/kg_store.py`. One SQLite file in WAL mode, one module, one lock.

Before 2026-09, edges lived in `_relationships.json` and aliases in
`entity-aliases.json`, and six programs across three processes rewrote them
whole with no lock between them. Two incidents came directly out of that shape:

- **2026-08-22** — `nightly_extraction.clean_facts_directory` deleted the fact
  tree and took `_relationships.json` (12,131 edges) and the memory-graph
  working directory with it. There was no backup of any kind.
- **2026-09-03** — a sweep `--apply` ran against a 2-edge graph. Every entity
  looked disconnected, so every suffix pair passed the "a variant has zero
  degree" shortcut, and 151 distinct entities were merged: `Intel Pipeline
  System` into `Intel`, `Triage Agent` into `TRIAGE`.

What the store changes:

| Property | How |
|---|---|
| A write is all-or-nothing | `store.transaction()` — `BEGIN IMMEDIATE`, nestable. A sweep's alias writes and every edge rewrite commit together |
| Two processes cannot lose a write | WAL + `busy_timeout=30000`; tested with two concurrent writer processes and a `kill -9` mid-write |
| An unreadable store is not an empty one | `StoreUnavailable` is raised, never the empty schema. Writers abort; ranking-only readers degrade. Since #1236 that covers an *absent* file too: `_open()` mkdirs and `sqlite3.connect`s, which CREATES a database whose every count answers 0, so the module-level reader `store()` calls `_require_database()` first and refuses a path holding no database, naming the resolved path. `KGStore(path)` and `configure(path)` remain the named routes that provision one — inside the data root only beside the declared store, unless `create=True` (2026-10-29); a cwd-relative path is refused on every route, `create=True` included, since 2026-11-03 (#3734) |
| Nothing is silently overwritten | A merge *expires* each edge and re-adds it, returning `(old_id, new_id)` so a revert is exact. `retype` sets `superseded_edge_id` |
| Every row says where it came from | `kg_store.ORIGINS` — extractor, sweep, semantic, fact_add, fact_relate, seed, classifier, conversation, revert, migration, manual, legacy — are the *known* writers, not a constraint: the column is free-form, and `schema` (the identity gate) is a real origin that predates nothing in that tuple. `aliases.origin` and `aliases.kind` likewise |
| Caches cannot go stale | Adjacency, degree and the alias map memoise on `PRAGMA data_version`, which moves when *any* process commits |
| A backup is a valid database | `sqlite3.Connection.backup()`, not `cp` — a plain copy of a WAL file taken mid-commit is not restorable |

### The API

Nothing outside this module opens the database.

```python
from app.kg_store import store
s = store()

s.edges.add(edge, origin=...)          # dedupes on the active (src,tgt,type) index
s.edges.expire(id, reason)             # never DELETE; history is the audit trail
s.edges.retype(old_id, new, origin=…)  # expire + add + supersede, one transaction
s.edges.rewrite_endpoint(old, new, …)  # merge helper -> [(old_id, new_id)]
s.edges.revert_rewrites(pairs, …)      # the exact inverse
s.edges.adjacency() / .degree()        # cached on data_version

s.aliases.resolve(name) / .set(surface, canonical, kind=…, origin=…)
s.entities.register(name) / .lookup(name) / .kinds()
s.facts_idx.for_entity(name, …) / .reindex(paths=None)
s.facts_idx.for_session(sid) / .count_by_session(sid)   # who wrote it (#1709)

s.export_json(dir)    # legacy shape; called only by the one-shot migration and
                      # the pre-rebuild freeze, into timestamped dirs under
                      # _pipeline/backups/ — never in the tree it describes (#474)
s.backup(path)        # consistent under writers
```

---

## The write chain

```
vault documents                    pipeline_config.yaml sources.paths
  knowledge/ projects/ people/       -- an ALLOW-LIST. 3,106 docs (2026-09).
  personal/ work/ memory/            Edit the config, not the script.
        │
        ▼
nightly_extraction.py  (#24, 6x/day)
        │  content-hash gate; a FAILED extraction is not hashed, so it retries
        ▼
entity_naming.gate_entity_name          THE DECLARED-IDENTITY GATE (#537)
        │  schema / alias / typed_new / candidate / junk — see below
        ▼
fact_extractor.write_fact_file
        │  atomic_write_text inside locked_file(<file>.lock)
        ├──▶ <Entity>/<Entity>-<category>.md      the fact layer
        ├──▶ facts_idx.update_file()              the index (see below)
        └──▶ edges.add(type="mentions", …)        THE GROWTH PATH
                 one per other known entity the fact names,
                 carrying source_doc and the fact text as evidence —
                 unless the pair already holds an active typed edge,
                 which keeps its verdict (#1246; the skip count is in
                 the nightly log, and apply counts a record for such
                 a pair as `already_typed` instead of re-typing it)
        │
        ▼
classify-v4-batch.py + apply-classifications-v4.py  (#74, daily)
        │  mentions -> uses / part_of / depends_on / … via edges.retype
        ▼
entity-resolution-sweep.py  (#48, daily, applies CASE,PUNCT itself)
        │  clusters near-duplicates, runs the semantic gate, prints a plan, then
        │  ends its scheduled run with `--apply --tiers CASE,PUNCT` unattended,
        │  on Alan's ruling on #990 (2026-09-16)
        ▼
   the two mechanical shape tiers land nightly; a SUFFIX merge waits for a human
```

Three other writers:

- **`fact_relate` / `fact_add`** (MCP tools) — a fact or edge stated in a chat
  turn. `provenance: STATED`, `origin: fact_relate`. Its `type` must be in
  `app.kg_store.EDGE_TYPES`, the closed edge vocabulary (#546); anything else
  is refused with the list, because a free-form type had been minting a
  count-1 type per novel word. The health report's `Edge-type cardinality:
  PASS|FAIL` line watches the result (report output only, not an alarm). A new
  entity `fact_add` names is minted through the declared-identity gate, with a
  kind (below). The `remember` and
  `forget` verbs that routed onto `fact_add` and `fact_invalidate` from
  2026-09-09 were retired on 2026-09-23; see `architecture/memory.md`.
- **`conversation_relations.py`** (#51) — co-access pairs from session
  trajectories land as edges **typed by the Stage-2 classifier**, with
  `provenance: INFERRED` and the trajectory as `source_doc`:
  `land_approved_edges()` in `scripts/memory/conversation_relations.py` writes
  `type = p.get("type") or p.get("relation_type") or "co_accessed"`, so
  `co_accessed` is only the fallback for a pair nothing classified (#420,
  2026-09-12) — measured 2026-10-26 through `app.kg_store`, **0** of the 562
  `conversation`-origin edges in the store are `co_accessed`. On the
  pre-rebuild tree it had produced **143
  active edges, 0 expired** and was writing daily (2 on 09-10, 31 on 09-12, 53
  on 09-15, 28 on 09-16, 15 on 09-17, 14 on 09-18). Those edges did not survive
  the 2026-09-23 swap: the carry-over set's `CARRY_EDGE_ORIGINS` is
  `fact_relate`/`manual`, and #1161 measured `origin='conversation'` at 0 rows
  on the new store. The linker writes into the new one daily, and nothing has
  expired an edge. That expression is now the INPUT to `orient_relation()`, which
  owns the direction of the triple it lands (#4914): a verdict spelled with an
  inverse verb (`superseded_by`, `required_by`) is folded onto its canonical verb
  **with the endpoints swapped** — the inverse spellings would land, since
  `kg_store.EDGE_TYPES` admits them, but retrieval lists neither in
  `DIRECTIONAL_EDGE_TYPES` nor `EDGE_TYPE_WEIGHTS`, so one would walk at the 0.3
  default instead of `supersedes`' 0.9 — and a date-decidable `supersedes` or
  `derived_from` pair lands pointing from the LATER-dated note to the earlier. The
  inversion was structural, not the model's: `extract_stage1` sorts each pair
  alphabetically "for dedup", so prompt slot A is always the older of two dated
  notes while every verb in the prompt reads "A … B". Measured 2026-12-06 over the
  proposals file, **14 of 14** date-decidable `supersedes` rows had the older
  document as `source` and **0** the reverse, **5** of them already landed at
  confidence 0.95 — above the 0.85 auto-approve floor, which is a strength signal
  and cannot see a wrong direction at any value. `--fix-directions` corrects the
  landed rows through `Edges.retype` — one active row of the same verb, endpoints
  reversed, confidence and provenance carried over — and re-runs as a no-op. Its
  arbiter is the pair's **path** dates, so a rolling `-latest` name is undecidable
  there and the row stayed as the model left it. #4922 added the fallback: the two
  notes' own front-matter `updated:`/`date:`, read only from the correction command
  and never from `orient_relation`, which stays a pure function of the triple so a
  newly classified pair is never oriented against a file that may later change. It
  fires only for one document's snapshot and its rolling note in the same directory,
  and only when those dates strictly order them. Measured 2026-12-06 over the live
  store — 86 active conversation-origin `supersedes`/`derived_from` rows: **0**
  path-flippable, exactly **1** content-flippable (a `…-20261021.md` snapshot at 0.95
  pointing at the `…-latest.md` note whose front matter reads a month later and whose
  description says the mechanism was corrected there), and the one other same-family
  pair left alone because its two files carry the same `updated:`. The emit seam is
  still path-only, so a NEWLY classified `-latest` pair lands backwards until this
  command next runs.
- **`entity_naming.register_schema_keys`** — writes the declared aliases, and it
  is not the only producer of `origin: schema` rows: `gate_entity_name` mints one
  whenever a raw name matches a declared key spelled differently from the
  canonical (`gate_entity_name` in `app/entity_naming.py`). That is why the live count was 47 against the
  41 aliases the schema file declares. It used to INSTALL only, so **a withdrawn
  declaration was permanent policy**: six `2026-09-10` rows survived the move from
  `extraction_schema.yaml` to JSON — including `Task` → `Entity Resolution Sweep`,
  which the landed schema's own `why` field says was deliberately not declared —
  and `gate_entity_name` answering `alias` before `typed_new` meant a generic word
  routed into the entity-resolution pipeline. It now reconciles as well
  (`_retract_undeclared_schema_rows` in `app/entity_naming.py`): a row goes when
  `_schema_key` — the same fold the gate uses, not a literal pair — does not
  resolve it to the same canonical, or when the surface is one the declaration
  path would refuse (`_brackets_balanced`, which is why
  `Entity Resolution Sweep (Task` goes while `Knowledge Graph (KG)` stays). Only
  `origin='schema'` with a NULL `report_path` is retractable; migration/sweep/
  test/triage rows and #475's apply-provenance rows are not its to touch, and
  entities are never unregistered here. Pinned by
  `tests/test_entity_identity_schema.py::test_a_withdrawn_declaration_is_retracted_by_the_next_register`
  and its four siblings — fold-not-literal, other-provenance, bracket-shape, and
  the extractor's own write path. So the six rows are gone the first time a
  gated write runs against the live store — the nightly extractor does it by
  itself. #1234 itself is closed (`done`); what it left as a person's
  decision is whether `Knowledge Graphs`
  (22 facts) and `Periodic Memory Capture` (1 fact) merge into their old alias
  targets now that nothing routes them there, and which side is intended for
  `periodic memory capture`, where `aliases.resolve` answers `Memory Capture` and
  `aliases.all_lower()` answers `Periodic Memory Capture`.

Measured by origin on 2026-09-18, active edges: extractor 33,091, classifier
16,614, migration 2,898, sweep 248, conversation 143, `fact_relate` 8. (The
`semantic` origin carries 0 rows: #67 proposes, nothing has applied.) Measured
again 2026-10-18 on the rebuilt tree: classifier 34,185, extractor 15,733,
conversation 444, sweep 137, `fact_relate` 47, manual 12, `semantic` still 0 —
the classifier's retypes now outnumber raw mentions, where pre-rebuild they
were half. Re-measured 2026-11-17 (read-only): classifier 42,367, extractor
18,850, conversation 987, sweep 164, `fact_relate` 125, manual 21, `semantic`
still 0; 2026-12-17 (read-only): classifier 50,708, extractor 22,457,
conversation 1,387, sweep 210, `fact_relate` 198, manual 28, `semantic` still 0.
The extractor is still where edges are born, and the classifier is
what makes the graph typed.

`seed_relationship_edges.py` still exists but is a **backfill tool for trees
extracted before the extractor emitted edges**, not part of the nightly chain.

### The declared-identity gate

Added 2026-09-09 (#537). Every name the extractor wants to file under now
passes `app/entity_naming.py::gate_entity_name` first, which returns
`(entity, verdict)` and answers in a fixed order:

| verdict | what happens |
|---|---|
| `schema` | the name is a declared key or declared alias → the canonical |
| `alias` | the store already routes it → the canonical |
| `typed_new` | unclaimed, but the model declared a type → a new typed entity |
| `candidate` | unclaimed and untyped → the sidecar, **nothing created** |
| `register` | unclaimed and untyped, `enforce=False` → the pre-#537 behaviour |
| `junk` | the existing junk predicate rejects it |

**The order is the design.** The declaration is asked *before* the store, so a
human saying two names are one thing outranks whatever a previous extraction
inferred. Nothing in the chain resembles a string metric — the gate exists
because minting on every alias miss produced sibling families (`Knowledge
Graph` plus five variants with one edge among them; `Autonomy Data Pipeline`
plus three), and a similarity rule is what would fuse the pairs that are
genuinely distinct. `tests/test_entity_identity_schema.py` pins that it never
consults one.

**`fact_add` mints through the same gate** (#758, 2026-09-24). It registered a
new name with no kind, and its reindex registered the directory a second time,
also untyped — the source of nearly every `kind IS NULL` row. A new or declared
name now goes through `gate_entity_name` with the caller's optional
`entity_type`, or `app.entity_kind.derive_kind` when none is given: a caller
naming a new thing is declaring it, so the tool gets `typed_new` where the
extractor would get `candidate`. A type the schema does not carry is refused
before anything is written, and the post-write `update_file` passes
`register_entities=False`. Attach is still exact + alias + declaration, never
fuzzy (#340). Whether an unattended caller should be refused an undeclared name
outright is Alan's call and not implemented. `tests/test_fact_add_entity_kind.py`.

`scripts/memory/entity_identity_schema.json` is the declaration: human-edited,
extractor-read-only, and validated on load — a type outside
`app.entity_kind.KINDS` (plus `pipeline`/`subsystem`, the two spellings
`entities.kind` already carries) is refused, as is one surface declared an
alias of two canonicals, because the answer would then depend on file order.
Declared aliases are written `kind='semantic'`, `origin='schema'`, which is the
whole of the scale table's 1 → 49 semantic-alias jump; `register_schema_keys`
is idempotent, so the nightly run installs them without churning `created_at`.

**A refusal is recorded, not swallowed.** `candidate` appends to
`_pipeline/vault-derived/entity-candidates.jsonl` — 432 names on 2026-10-18
(15 when this line was dated 2026-09-18) — for
weekly human review. Refusing to mint is easy and quietly stops remembering
things; the sidecar is the pressure valve that keeps the gate honest.

**A refused subject has no fallback entity (#1999).** The extractor used to
return `primary_entity or "general"` and the nightly fan-out repeated the
`or "general"`, so a document whose primary the gate refused filed every fact
without an entity of its own under an entity named `general`: 365 facts by
2026-10-01, none about anything called general, reachable by no query.
`general` is a category term. Now a refused primary goes to the sidecar (a
`junk` one too, which the gate itself does not record), the result's `entity`
is `""`, a fact whose own entity is `junk` is dropped in the extractor as a
`candidate` one already was, and the fan-out holds back any fact left with no
entity or with the literal `general`, counting it on the document's stdout
line and in the run summary (`N facts held back`). A fact that names no entity
still files under a primary the gate accepted. The 365 already filed were not
re-filed into an entity; `scripts/memory/quarantine_general_facts.py`
(#2303/#2443) has since moved `general` residue out of the live fact tree into
a `facts-quarantine-<ts>` directory, which the retention sweep bounds as store
18.

**Reads opt out, writes cannot.** `enforce=False` is passed only where a name
is being resolved to pull an entity's existing facts into the prompt
(`get_existing_facts`); refusing there would withhold context and degrade
extraction rather than protect the graph. Writes leave it at the default,
because a gate you have to remember to enable is a gate that gets forgotten.

### The index is not optional

The markdown is what a person reads AND what `fact_get`, prefetch's `<facts>`
and `vault_recall` read (`retrieval.get_facts_sync` parses the files); `facts_idx`
is what the entity router, the Memory page, de-duplication and the health report
read. Every
writer of a fact file updates it in the same breath —
`fact_add` through `facts_idx.update_file`, `fact_resolve_apply` and
`fact_invalidate` through `facts.py:_reindex_files()`, in the same call, as
soon as the markdown write returns (`fact_resolve` itself has written no file
since #1326, so it reindexes nothing). `fact_invalidate` did neither until
2026-09-04 — it wrote `expired_at` to the file and stopped, and it was missing
the `locked_file` the other two had — so the file said expired while the Memory
page went on serving the fact as current, and the two disagreed until the next
full reindex. A `StoreUnavailable` here is not fatal — the markdown is written
and `facts_idx.reindex()` rebuilds the index — but a silent skip is, and
since 2026-11-10 it is not one: `_reindex_files` returns a warning that
`fact_invalidate` and `fact_resolve_apply` hand back in their result.

### The duplicate trend carries two denominators (#1942)

`facts_idx.exact_duplicate_stats()` is the #499 trend instrument and the
nightly knowledge-health report prints it. Its exact-twin numbers are keyed on
`text_hash` and read 0 on a store where most active rows re-assert, in other
words, something their own source document already said about that entity.
The same call therefore also returns `active_rows`,
`same_source_paraphrase_groups` and `same_source_redundant_rows`: over active
rows only, the `(entity, source_doc)` groups with more than one row and the
rows in them beyond the first (20,078 groups, 80,990 of 122,556 active rows =
66.1%, read-only on 2026-10-01). The report prints that count over
`active_rows`, never over `rows` (which includes retired ones), and calls it a
population at risk: one document supports many distinct claims, and the share
that is one claim twice was measured on recent writes only (#1487, about a
third), not on this row set.

### The paraphrase gate (#1487, armed in `noop`)

#499 refuses a byte-identical re-statement; a paraphrase walks through it, and
~a third of the writes after the 09-23 rebuild restated a fact the entity
already held in that category. `agent_mcp/fact_write_gate.py` sits after the
verbatim guard in `_fact_add` (so the tool and post-capture) and in the
extractor's `write_fact_file`: the lexically closest active fact it is shown
(token Jaccard ≥ 0.3) is put to djev as one three-way `choice`, and the
write is **NOOP** at P(restated) ≥ 0.8 (nothing written, success returned),
**UPDATE** when P(superseded) ≥ 0.3 *and* every word and number of the old fact
appears in the new one (new appended, old stamped `expired_at` in the same
atomic write), else **ADD**. Every djev failure is ADD; the result carries
`verdict`. `knowledge_graph.write_gate.mode`: `off` | `shadow` | `noop` | `on`
(`LLOYD_FACT_WRITE_GATE` overrides; a caller may pass `write_gate: "off"` —
the rebuild's carry-over does — never on). Production has run **`noop`** since
the 2026-09-25 ship call (`config.yaml`): NOOPs apply, an UPDATE verdict is
logged as ADD and expires nothing, and `on` stays reserved for an explicit
decision plus a measured LloydMemEval `knowledge_update` gain — the 402 logged
`verdict: "update"` rows do not authorise arming it. Decisions log to
`fact-write-gate.jsonl` beside `kg.sqlite`. Held out on 400 writes: 76/77 NOOPs
right, 3/3 UPDATEs safe, djev p50 341 ms on the 37% of writes it is asked
about — `eval/measurements/fact-write-gate-2026-09-25.md`.

**2026-11-28 (#4680): what the gate is SHOWN widened; the bar did not move.** The
pool was one (entity, category) file, so one claim restated under a SECOND category of
the same entity reached an empty shortlist and was written — `Recorded LLM step` holds
21 active rows created in 2026-11, all from one document, spread over five categories,
and that restatement class is 1,159 of the 1,188 pairs the nightly improvement pass
found on 2026-11-28. `gate_write` now also judges the write against
`entity_fact_pool` — the entity's active rows in its other categories, read off
`facts_idx` — and the extractor additionally shows each category group the facts THIS
run kept for the entity in the other groups (`_run_kept`), because a file is indexed
only after it is written and so the store cannot answer that mid-run. Three things did
not change: the thresholds and `SHORTLIST_K = 1`, which the 400-write holdout
calibrated on one same-category candidate, so a pool candidate gets NOOP only at
P(restated) ≥ 0.8 and a fact naming a different value is still an ADD; the fail-open,
now including a pool read that cannot be served, which yields the narrow view rather
than blocking a write; and expire-never, because a candidate from another file is not
in the list `_apply_write` may stamp — a pool-named UPDATE degrades to ADD rather than
retiring a row in a file the write holds no lock on. The interactive `fact_add` path
passes `read_pool=False` and still judges its own category: the 0.8 cutoff was measured
same-category, and widening it there is owed to whoever owns capture.

**2026-12-04 (#4842): a restatement the gate refuses without asking djev at all.** #4680 widened the
pool and its cross-category check did work — it NOOPed a `Recorded LLM step` restatement at
p=0.935 on 2026-12-04 — yet that entity went 21→27 active rows in the five nights after the
landing, one sentence from `ai-engineer.md` re-filed every night. The cause was not what the
item said (`ask()` passing no `samples=`: re-asking the leaked 12-04T04:24 pair returns 0.825
on today's auto policy, so it already suppresses; `samples=8` moves it +0.011) and no cutoff
placement can fix it: re-derived 2026-12-12 with the shipped `content()`/`_RESTATE_IGNORED`
over `ts in [2026-11-28, 2026-12-04T13:13:14.610851+00:00)` — the #4680 landing through the
265 row's own timestamp — **1,337** post-landing writes had normalised content equal to a
shortlisted candidate's, of which **129 were written** and **1,208** were already being
NOOPed. P(restated) on those 129 spans **0.0056 to 0.9996** (lowest 0.005580459 at
2026-12-01T18:30:36; highest **0.999609 at 2026-11-30T20:38:12**) and **7** of them answer at
or above the shipped `NOOP_THRESHOLD = 0.8`, the lowest of those **0.8838** at
2026-12-01T22:46:56 — yet all seven (0.8838 at 2026-12-01T22:46:56, 0.9773 at
2026-11-29T13:00:32, 0.9881 at 2026-12-01T01:03:08, 0.9919 at 2026-12-01T14:08:23, 0.9953 at
2026-12-01T14:08:27, 0.9995 at 2026-12-03T19:37:31, 0.9996 at 2026-11-30T20:38:12) logged
`reason: below_threshold`, because
`verdict_from()` discards an answer whose `label_mass` is under `LABEL_MASS_FLOOR = 0.3`
before the cutoff is read, and those seven hold 0.0879 to 0.2991. The answer was discarded as
untrusted, not below the cutoff, which is why no placement sees them (the seven, with their
`label_mass`, in `backlog/data/2026-12-04.4842-content-equal-written.witness.md`). And the
match is content-set equality itself, so the two sides of those 129 pairs share every content
word:
what the extractor changes is voice, and voice is exactly what the rule is allowed to drop.
So `decide()` now asks nothing:
`same_claim(new, old)` compares each side's content words — everything `_ALNUM` finds minus
`_RESTATE_IGNORED` — the articles, the copula and auxiliary, the prepositions and
demonstratives `_CONTAIN_STOP` has always declared droppable for `contains`, plus the 13
finite modals it lacked — and if every content word of the new fact is
in the candidate's, the verdict is NOOP with reason **`restated_noop`** and `asked` false.
What it keeps is what makes a fact new: every number, because
`OpenClaw released version 2026.3.23 on 2026-03-24` beside
`OpenClaw version 2026.3.2 was released on 2026-03-03` reaches token Jaccard **1.0** — the
`len ≥ 3` floor in `tokens()` drops the version and date fragments, which is why this reads
`_ALNUM`, and why 0 of the 129 content-equal writes differ from their matched candidate in a
number — nothing numeric is in `_RESTATE_IGNORED`, so content equality settles number
agreement structurally rather than by observation, and no token histogram exists for those
rows either; and
every negation, on the raw tokens as well as the content sets, since
`_CONTAIN_STOP` deliberately holds negations out of its drop-list ("a negation is
information") and 0 of the 443 rows with a Jaccard-1.0 candidate split across one.
Two arms, ORed by `same_claim` (`agent_mcp/fact_write_gate.py:324`): the new fact's content inside the
candidate's (`new_c ⊆ old_c`), or the candidate's inside the new fact's with at most
`RESTATE_EXTRA = 1` content word of its own — in code, `old_c ⊆ new_c` and the write's own
extra words within `RESTATE_EXTRA`. Forward is the extractor re-filing one sentence a word
shorter; the reverse arm is the night that ADDS a word, which is the half the leak was made of,
and it is why the cap is about growth and not about length. A write with TWO content words is over the cap
and still goes to djev: `PARAPHRASE + " on every retry"`, which is what #4680's five-node
fixture became — it was `+ " again"`, and the identity rule answers THAT shape in Python, so
no rule can catch the leak and keep the old fixture. Where the cap sits is a chosen boundary,
and it is the boundary #4842's newest row sits on: each of the 129 re-cut rows adds ZERO
content words to its matched candidate — adding nothing is what the match is — while the
12-04T04:24 row (`... A/B prompt ...` beside `... A/B test prompt
...`) adds the single content word `test`, so read from the active row's side that one word
is containment within the cap and **the rule refuses it**. `RESTATE_EXTRA = 0` would spare
that row and nothing else, and the price of 1 is the shape #4680 chose to keep:
`The failing test environment uses Python 3.12.13` beside `The test environment …`, a real
difference, is refused by the rule too — pinned at the function, not by the writer.
Measured on the 09-25 holdout (`replay_k1`): fires on 12 of 400 rows, every one of them
labelled E or S, flipping no UPDATE, so **NOOP rightness holds at 76/77** while catching 4
restatements djev had missed. Replayed over the post-landing log under the shipped two-arm rule
at `RESTATE_EXTRA = 1`, read 2026-12-12 across the live journal and its three monthly rotations,
every written row (`applied` is not `noop`) whose ISO `ts` is in
[`2026-11-28`, `2026-12-04T13:13:14.610851+00:00`) and each tested against its own logged
shortlist, the rule refuses **802 of 4,603 written rows**. At the landing's own clock instant
`18:35` the same scan refuses **746** of the **4,139** that earlier bound returns. **549** of
those **802** is all the forward arm (`new_c ⊆ old_c`) reaches on its own, and the reverse arm
adds the other **253** — so 549 is the figure this page carried as the whole refusal count,
measured before the arm that supplies those 253 shipped: added by #4842's own amend `f7faebe6f`
and reaching HEAD inside that item's squashed landing `f05e36521`, so 549 survives here only as
the forward-arm number it always was. It is a replay and not a log
count, and it has to be read as one: the rule landed at `2026-12-04T13:37:34Z`, AFTER this
window's own upper bound, so **0** of the 12,506 rows in the window carry `restated_noop` — all
**7,903** NOOP rows in it carry djev's own `restated p=…` — and a reader who comes looking for
refusals the gate logged in that window will find none.
It never expires: the target is named for the log line only, and `noop` mode stamps nothing.
`log_decision` used to skip every un-asked decision, which would have made the leak look
fixed in a log recording none of the refusals, so `restated_noop` is now the one un-asked row
it writes.

**The boundary rows, because `RESTATE_EXTRA` is a number and not a principle.** The rule must
never reach these, and each is pinned at `same_claim`: the two `OpenClaw` version rows
(2026.3.23 on 2026-03-24 beside 2026.3.2 on 2026-03-03) are **token Jaccard 1.0 under
`tokens()`** — its `len ≥ 3` floor drops the version and date fragments, so the normaliser the
gate already had cannot tell the two releases apart — while the `_ALNUM` sets this rule reads
keep every digit, which is why `same_claim` is False on them; the
`v2026.6.1-beta.2` / `-beta.3` row differs by one digit; the model-thinking row flips
`no … should be` into `should not be`, where each side keeps the negation the other lacks, so
their content sets differ by exactly `{'no', 'not'}` and containment fails at the set — the
raw-token guard is a second belt, and the case only that belt saves is the pair whose plain
sentence is content-contained inside its own negation (`The write gate is armed in shadow
mode.` / `… is not armed …`). A row with two content words of its own is over the cap and goes
to djev; the same row read the other way, as the shorter text contained in the longer, is
refused — which is what shows the cap is about growth and not about length.

**Still unaddressed, and now counted: the UPDATE that degrades to ADD.** Production runs
`noop`, where a `superseded` verdict is applied as ADD (line above; `_apply_write`), so a
claim that accretes one detail per night is *written* every night and its earlier rows are
never retired — that mechanism, not the voice flip, is the second cause of the same 21→27
trend, and it is the shape `test`-added 12-04 row has. Measured over the rows of
`~/lloyd-data/_pipeline/vault-derived/fact-write-gate.jsonl` whose ISO `ts` prefix is at or
after the #4680 landing **DATE**, `ts >= "2026-11-28"`, through 2026-12-04, read on
2026-12-04: **265 rows**
carry `verdict: "update"` with `applied: "add"` — that store is past the 1 MiB witness ceiling,
so the count is an extract, not a whole-file `wc`. The bound is the DATE and not the landing's
clock time: applying the landing's literal `18:35` to the same field returns **236** rows over
**4,139** written rows, not 265 over **4,603**, so quoting the time silently changes the
population (pinned in
`backlog/data/2026-12-04.4842-vault-derived-fact-write-gate.witness.md`, *Which bound the 265
is pinned to*). Fixing it means arming `on`, which the 402
logged UPDATE verdicts do not authorise (see above) — so it belongs to whoever decides to
measure the LloydMemEval `knowledge_update` gain, not to this round.

---

## What a fact carries

```yaml
- id: stat-014                       # <prefix>-NNN, continues from the file's max
  fact: Lloyd serves models through vLLM on port 8096
  category: state                    # one of 13 in CATEGORY_VOCAB
  confidence: 0.9
  provenance: EXTRACTED              # STATED | EXTRACTED | INFERRED | AMBIGUOUS
  created_at: 2026-09-04T03:12:00Z   # when we learned it
  valid_at: null                     # when it became true, if the fact says
  source_doc: knowledge/lloyd.md     # which document
  source_hash: 8f4343…               # the bytes that were read
  expired_at: null                   # was true, no longer is
  invalid_at: null                   # should not have been recorded
```

`expired_at` and `invalid_at` are different claims and are set by different
things. `fact_invalidate` expires; `fact_resolve_apply` invalidates —
`fact_resolve`'s `auto_resolve` parameter was removed outright by #1326.
Retrieval filters both by default; `as_of` reconstructs a past state.

A third route to `expired_at` is open but unarmed: re-extracting a changed note
can retire the facts its *earlier* bytes produced.
`knowledge_graph.supersede_on_reextract` ships as `dry_run` (2026-11-10) —
`agent_mcp.fact_supersede` journals what it would expire to
`_pipeline/fact-supersede.jsonl` (report `scripts/memory/supersede_report.py`),
nothing is expired, and `apply` is a proposal adopted only on a measured
stale-fact gain.

`valid_at` is filled from the model's `event_date` when the fact dates itself,
and `created_at` stays the extraction time either way — the two answer "when
was this true" and "when did we learn it", and a fact about last April written
this morning needs both. The file's own frontmatter carries `entity`,
`category`, `last_extracted` and `last_updated` around the `facts:` list.

---

## Retrieval

`vault_recall` runs a document search and a fact lookup in parallel, then
optionally expands through the graph.

| Knob | Default | Why |
|---|---|---|
| `graph_rerank` | **False** | Measured 2026-09-04: off scores MRR 0.500 / NDCG@10 0.601; on scores 0.386–0.419 at every alpha tried, and is slower. Was default-on from 2026-05-12 to 2026-09-03 on a measurement never repeated after the graph was rebuilt; `59cd7bf` (2026-09-03) flipped the default off |
| `rerank_alpha` | 0.3 | Only consulted when rerank is explicitly on |
| `graph_top_k` / `graph_hops` | 5 / 1 | Historic |
| `demote_daily_logs` | True | Daily notes match everything |

`eval/run_eval.py` imports these constants, so a bare run measures what
production serves and each record carries `matches_production_defaults`. The
nightly eval used to run a different configuration than production and could
not have detected a regression in the real one.

**God-node handling.** An entity above `FACT_GODNODE_THRESHOLD` (50) facts
needs a query-token match before any of its facts are returned; graph expansion
divides each neighbour's weight by `log(degree + e)`; `fact_get` caps each
category at 10 (it took the cap from `fact_profile`, retired 2026-09-23). `Lloyd` had 5,489 facts when this was written and has 6,642 on
2026-09-11 — without these it answers every question. The same threshold
refuses the pairwise contradiction scan behind `fact_resolve` and `fact_resolve_apply`;
see *Tools*.

---

## Rules that came out of the incidents

1. **A corrupt store is not an empty store.** Any reader that returns "no data"
   on a read failure will eventually let a writer persist that emptiness.
2. **A human applies anything beyond the two mechanical shape tiers.** #48 ends
   its scheduled run with `--apply --tiers CASE,PUNCT` unattended on Alan's ruling
   on #990 (2026-09-16), because a case or punctuation variant of one name is a
   mechanical merge and coverage decayed for weeks while that apply waited on a
   person. What makes those two tiers safe to leave unattended is not the absence
   of risk — the 2026-08-22 wipe and the 2026-09-03 151-merge incident were both
   unattended applies of exactly this shape — but the shape of the apply: the
   degraded-graph refusal (rule 3), the high-value exclusion, one store
   transaction, and an apply report that journals each dir outcome so a kill in
   the gap between the transaction and the fact-file half is finished by
   `--resume <that report>`. A SUFFIX merge needs the semantic gate's unanimous
   verdict *and* a human, and #67 only proposes: a suffix is a claim about meaning,
   so it is never applied on schedule, which is why the tiers are named on the
   command line rather than inferred — and since 2026-11-16 an `--apply` that
   names no `--tiers` refuses outright (#4197), so the flag and not the graph is
   what keeps SUFFIX_SAFE out of the nightly. What waits behind that gate is a
   human queue with no owner: 25 gate-SAFE clusters on 2026-11-16, the oldest
   waiting since 2026-09-24, filed **#4228** (#4009 is the current apply carrier).
   The "no ageing signal" half of that sentence is retired —
   `kg_hygiene.merge_queue_report` (#3407) counts an approval only when the run
   that made it never applied it, and the health report prints its
   `unapproved · oldest · age` as the Merge queue row (2026-12-17:
   `12 · 2026-09-24 (84d) · 106 proposals, oldest 78d`), while
   `write_suffix_review_packet` (#4228, applied-population arms #4369/#4998) writes
   the dated packet a person works from. What survives is the ownership half: the
   row is printed and never alarmed, so an aging SUFFIX queue is visible and still
   nobody's task.
3. **Refuse on a degraded graph.** `--apply` and `backup-graph.sh` both compare
   active edges against `graph-baseline.json` and refuse below 50%. The backup
   half no longer fails open on its own missing input: a baseline that is
   missing, unparseable, or carries no positive `active_edges` is now a refusal
   naming the path, before the tarball is written or the window rotated, and
   every successful run prints the reference's `recorded_at` beside the counts
   (`tests/test_backup_graph.py`). The `--apply` half fails closed the same way now
   (**#2968**): a floor that is absent, unparseable, or carries no positive
   `active_edges` refuses an apply over a store that holds edges — exit 3, the path
   named, the reason printed as *the guard could not run* rather than as a
   degradation, nothing applied. `load_baseline` still answers 0 on any exception; what
   changed is that the guard no longer reads that 0 as "no opinion". The empty-store
   half has refused since #1557 and still does, and a measured floor of 0 still applies
   labelled `unmeasured` — a recorded zero is a statement, an absent one is a missing
   comparison, and the two are separate classes in `guard_vacuity.py` so a defaulted
   `measured` argument cannot quietly re-widen the hole. **The floor is frozen against the
   run it guards** (#5344, which supersedes #3221's ratchet rule): `update_baseline`
   bootstraps an absent file and NEVER revises a positive one, so an apply that got past
   this decision leaves the floor byte-for-byte as found however its own count compares,
   and the only route that moves an existing floor is `--record-damage-floor`, which
   requires a named restore event and its ISO date and stores both beside the count. A
   dry-run bootstraps a floor it could not read — the fresh-install route — and never
   raises one it read, because a read-only run must not move the reference the apply is
   then measured against; `scripts/maintenance/corpus_shape.py` names that self-reference
   as #543's failure in its own module docstring, "a baseline the run it judges rewrites".
   Either way a night that refuses leaves the floor as it found it
   instead of recording the damaged count as the new normal. Why the ratchet's location
   is stated as a rule: #2968 moved the bootstrap past the decision inside
   `if not baseline_measured:`, which quietly took the ratchet out of every run that
   *read* a floor — every nightly #48 apply — and the file froze at its first bootstrap
   (50,152, stamped 2026-10-17) while six applies grew the store to 52,878, each one
   reporting `baseline_active_edges: 50152`. A reference that stops being rewritten is a
   trip point drifting below the graph it guards, one edge per edge added — and #5344
   accepted that drift anyway, on the measurement that the ratchet was not buying
   sensitivity: with it in force `active_edges` sat at or above its floor on every one of
   the 85 nightly readings from 2026-09-23 to 2026-12-20 (it FELL on none), so the
   fraction below had no fall to catch, while the floor it rewrote each night was the
   same run's own answer. What still does not refuse, named so nobody rediscovers it:
   (a) `--allow-degraded` on one of those runs both applies and seeds the floor from the
   run's own count, re-arming the guard from a possibly-damaged store — deliberate, since
   a permanently absent file strands every following night (#1395), and narrower than it
   was: since #5344 it can only ever SEED an absent file, because the bootstrap it reaches
   refuses to revise a floor already there; (b) the freeze is symmetric, so no ordinary
   run moves the reference in either direction, which is the price of it — a slow leak
   never trips it, and steady growth quietly turns the same absolute floor into a smaller
   and smaller fraction of the store, 7,260 against 32,808 in 2026-09-23 becoming 7,260
   against 76,039 by 2026-12-20. That drift is why the sensitive rung cannot be a
   percentage of a frozen count at all and has to be a band on the nightly CHANGE, with
   its limit quoted as ±k sigma of the measured change and its ARL measured on the window
   rather than assumed (a centred ±3σ band fires 3 times on these 85 changes: observed
   ARL ≈ 28 nights, not the textbook 371). The band is owed on #5344 and is **not
   implemented**. Its frozen Phase-I window must live outside the retention sweep. The
   sweep and health report now emit `PHASE_I_WINDOW_ABSENT` when that window is missing or
   invalid and suppress any in-control claim; the implemented **coarse 50% backup
   backstop** (`THRESHOLD=$(( BASE / 2 ))`) remains unchanged. What self-heals a refused
   backup within one nightly sweep is emphatically
   not max-only: a backup refuses on an *absent* reference, which only a bootstrap can
   answer, and the bootstrap that answers it is the **#48 dry-run's** — the job's skill
   runs the dry-run half before the apply every night, so the absent file is re-seeded
   by a run that cannot be refused; an unattended `--apply` alone would meet #1395's
   permanent refusal, because #2968 made an absent floor a refusal and a refusal writes
   nothing. (c) the floor's *seed* is still
   written by a job in the family that
   reads it — the dry-run bootstrap above — which is what Deliverable 3's
   independent-reference ask was answering; #5344 narrowed that to the seed alone, since a
   revision is now a named restore event recorded by a person, and independence belongs to
   the verification event rather than to a second nightly number. A backup
   taken after a wipe is worse than no backup: it rotates the last good
   snapshot out of the window.
4. **Expire, never delete.** The pre-merge graph must stay readable, and a
   revert needs the id trail.
5. **Every destructive tool stamps `_invocation.invocation_ledger()`.** On
   2026-09-03 nothing recorded what invoked the sweep — not the run records,
   not any session, not shell history.
6. **The corpus is an allow-list.** A deny-list means every new directory is
   ingested by default, which is how half the fact tree became re-extracted
   pipeline exhaust.
7. **A gate with no input fails loudly.** `IdentitySchemaUnavailable` is raised
   when the declared-identity schema is missing or unparseable, rather than
   read as "nothing is declared" — a gate whose input is absent reports success
   on every name that passes through it, which is rule 1 one level up. Its own
   docstring names the three times this repo has been bitten by that shape:
   `graph-baseline.json` rewriting itself, `_is_dependency_met` returning True
   for an unfindable upstream, and dream-consolidation gated on a lock file
   that never existed.

---

## The rebuild

One defect cannot be repaired in place, only re-extracted:

- **0.37% provenance coverage.** Facts written before 2026-09-04 have no
  `created_at` and no `source_doc`, so they cannot be dated, attributed or
  selectively reverted. Repairing this in place means inventing provenance for
  facts whose source is unknown, which is worse than not having it.
  Re-extraction is honest: every fact in the new tree came from a named
  document at a known time.

**Duplicate fact IDs were the second one, and they were repaired in place on
2026-09-08.** The claim that they could not be is what kept them: an ID is a
handle, so `assign_ids` refuses to renumber one that exists, and that reads
like "unrepairable" until you notice it only has to renumber the *later*
holder of a collision. The first holder keeps the ID — it is what outside
records name, and what a reader scanning the file already lands on, so
resolving the ambiguity that way agrees with every reference already made.

`scripts/memory/repair_fact_ids.py` did 130,614 IDs across 15,841 of 62,410
files, taking the live tree from 29,315 colliding `(file, fact_id)` pairs to
zero with no fact text changed. It re-reads each file inside `locked_file`
before writing, so it runs against a live system; extraction added 3,560 facts
while it worked. `vLLM/vLLM-state.md` alone held 4,098 collisions in 4,447
facts.

The extractor's restarting numbering was only the original source, fixed
2026-09-03 by `app.fact_ids`. The **merge** path kept minting new ones for
another five days: `_merge_fact_file_into` and both of `revert-suffix-merges.py`'s
merge branches concatenate two independently-numbered `facts:` lists, and the
dedup beside them is by fact *text* and cannot see an ID. They call
`dedupe_ids` now. Without that this repair would have been undone by the next
entity merge — which is exactly what happened to the rebuild tree on 2026-09-08
when a punct sweep put 356 collisions into a tree that had none.

`scripts/memory/kg_rebuild.py` builds a second tree beside the live one and
swaps it in only if a gate passes. The extraction writes to `facts-rebuild/`
and `kg-rebuild.sqlite` through `LLOYD_FACTS_ROOT` / `LLOYD_KG_DB`, so the live
system keeps serving throughout. Every step appends to `rebuild-state.json`;
`status` prints where a run got to.

| Step | What it does |
|---|---|
| `freeze` | Pauses #24, #48 and #74, sets `knowledge_graph.write_enabled: false`, backs up the store with `Connection.backup()`, runs the eval and records the baseline the gate is measured against. `--keep-writes` leaves fact writes on |
| `export` | Collects what re-extraction cannot reproduce: STATED/INFERRED/AMBIGUOUS facts and anything sourced from a session, semantic/suffix/manual aliases, `facts/Experiments/**` verbatim, judge verdicts and merge history, and stated edges |
| `extract` | Runs `nightly_extraction --full` against the rebuild tree with a content-hash index of its own, or it would skip every file the live tree already extracted |
| `import` | Replays the carry-over into the new tree through `fact_add`, so it gets the new ID scheme. Skips a fact already present, so the re-run its own failure message tells you to do adds nothing twice |
| `gate` | Every check, as JSON. Exit 0 only if all pass. `--skip-eval` runs the structural half and deliberately does **not** record a verdict `swap` will accept |
| `swap` | Two renames and a reindex. The old tree becomes `facts-quarantine-<ts>`, the old store `kg-quarantine-<ts>.sqlite`; re-enables writes and un-pauses what `freeze` paused |
| `rollback` | Reverses both renames, and un-pauses what `freeze` paused |
| `unfreeze` | Restores those tasks without swapping or rolling back — the way out of an abandoned rebuild |

**A freeze has to be able to end by itself.** `freeze` records what it paused
and, until 2026-09-08, nothing read that list back: `swap` printed
`Then un-pause #24, #48, #74.` — hardcoded to one run's ids — and `rollback`
said nothing at all. So the only exit ran through a line printed on the one
outcome that does not happen when a rebuild goes wrong. The 2026-09-03
rebuild's gate failed, the swap never ran, and #24 and #74 stayed paused for
four days with no reason recorded in their own task files. Fact extraction is
downstream of #24, so the whole graph stopped growing and the only thing that
said so was a `status:` line in a vault file nobody had cause to read.

`extract` is resumable and multi-pass. A failed document is deliberately never
content-hashed, so a re-run retries exactly the failures; `--passes` (default 3)
repeats until a pass gains nothing. That matters because documents time out
individually under concurrency — 3 of the first 533 at 8 workers, all 120s LLM
timeouts on long documents — and each one is a document the 98% coverage floor
would otherwise block the swap on. Sweeping them up is mechanical, so it is not
manual.

`import` runs as a **subprocess** under the rebuild env rather than reloading
modules in place: `app.paths` reads `LLOYD_FACTS_ROOT` at import time and a
dozen modules capture its constants into their own globals, so an in-process
reload would leave some of them still pointed at the tree about to be
quarantined. A junk entity name is a legitimate refusal; any other failure
writes `dropped-facts.json` and exits 4. These are facts that came from a
conversation — losing one silently to a line in a stats dict is the failure the
step exists to prevent.

### The gate

| Check | Threshold |
|---|---|
| `provenance_pct` | 100 — every fact is attributed: it names a `source_doc` OR carries the writer's `session_id` (`app.kg_store.ATTRIBUTED_SQL`, judged as an integer `attributed == total`, not a rounded share, since #5281) |
| `duplicate_id_files` | 0 |
| `contamination_dirs` | 0 — a directory holding facts about another entity means a merge went wrong |
| `junk_entity_dirs` | 0 |
| `corpus_coverage_pct` | ≥ 98 of the allow-list |
| `node_coverage_pct` | ≥ 30 (the pre-rebuild tree was at 14% when this was set; the 2026-09-23 run measured 77.6% at its own gate) |
| `carryover_facts` | every exported fact present in the new tree, junk-named ones excepted |
| `eval_mrr_doc` / `eval_ndcg10` | at or above the frozen baseline |
| `eval_category_regression` | no category down more than 0.05 MRR |

`corpus_coverage_pct` is the only check that measures the new tree against
something outside itself. Every other structural check is a *ratio*, and a
rebuild that stopped at 60% of the vault looks exactly as clean as one that
finished. Its denominator is read from the extractor's own `_eligible_files()`,
not a second copy of the allow-list, so the two cannot drift; its numerator is
the rebuild's hash index, which counts successes only.

`carryover_facts` is belt-and-braces: `import` already fails loudly on a dropped
fact, but a carry-over that was never run at all would otherwise sail through
every other check.

`swap` refuses a second way. The system stays usable while the rebuild runs, so
a fact stated in a chat turn tonight lands in the tree `swap` is about to
quarantine. `_facts_written_since_export` queries the live index for hand-stated
facts newer than the export timestamp, `_edges_written_since_export` (#1664)
does the same for carryable edges — the facts-only guard once let a swap
destroy an edge stated after the export while every check reported clean —
and `swap` refuses if either finds any: re-run `export` and `import`, then
swap. `--force` exists and is documented as
something you should not use.

### The 2026-09-03 run: attempted, abandoned 2026-09-08

Kept here because the machinery still works and someone will be tempted again.

It froze at 04:46Z against a baseline of MRR 0.496 / NDCG@10 0.579, extracted
the full 2,837-document corpus, and produced a tree that was cleaner than live
on every structural axis: 100% provenance against 7.9%, zero junk-named entity
directories against 977, and 20,314 active edges against 14,049. Every one of
the seven structural gate checks passed.

It never swapped, because it lost on the only measure that decides what Lloyd
finds: MRR 0.482 against the 0.496 baseline, and a fuzzy category down 0.250.
NDCG@10 was actually better (0.584 vs 0.579), and it won on multi-hop (+0.074)
and technical (+0.114). It lost on `single` and `fuzzy`.

Read that fuzzy number carefully before repeating the exercise. The category
holds **two** queries. One was unchanged; `autonomy-pipeline` went from rank 1
to rank 2 on one document. That single rank slip is the entire -0.250, and a
per-category threshold of -0.05 cannot distinguish it from a systemic
regression at n=2. The gate is right to refuse on a signal it cannot read, but
the signal is not what the number looks like.

**What actually killed it was the reasoning underneath, not the score.** Three
things justified rebuilding rather than repairing, and by 2026-09-08 two were
gone:

- *Duplicate fact IDs* were repaired in place, 130,614 of them (above).
- *Self-ingestion* — roughly half of live's facts came from the pipeline
  re-reading its own output — was fixed by the allow-list corpus in
  `pipeline_config.yaml`, which protects the live tree just as well.
- *Provenance* is the one that remains, and only a rebuild can fix it
  retroactively.

Meanwhile the live tree tripled its edges in the single day #24 spent unpaused,
and the rebuild aged: frozen at a 09-04 snapshot, its corpus coverage drifted
98.88% → 98.78% against a 98% floor purely because the vault kept growing. A
parked rebuild is a wasting asset, and it needs a fresh `export`/`import` for
every fact stated since its freeze.

So the trade was 222,532 facts of which 92% can never be dated, against 75,560
that all can — and worse retrieval today. Abandoned. The tree, its store, its
content hashes and its state file are deleted; `freeze.json`, `gate.json` and
the eval runs were kept under `_pipeline/backups/rebuild-20260903T214511Z/`
alongside `kg-before.sqlite`, a 2026-09-03 snapshot of the live store — that
directory has itself since been swept, and what stands under
`_pipeline/backups/` now are the two `rebuild-20260922T*` run dirs below.

If provenance ever becomes the binding constraint, the tool is `kg_rebuild.py`
and this section is the record of what it costs. Do not restart one without
first deciding what a two-query category is allowed to veto.

### The 2026-09-22 run: completed, swapped 2026-09-23 on a forced gate

The exercise was repeated twelve days later, and the veto question got its
answer. The live store was wiped on 2026-09-22 — what remained measured 30
entities and no edges (`a18dd985`, #1395) — and run `rebuild-20260922T212318Z`
re-extracted the whole allow-list (3,106 documents, 100% coverage): 98,174
facts, 11,561 entities, 32,808 active edges, `provenance_pct` 100, zero junk
dirs, zero contamination. Its frozen eval baseline scored the *empty* graph —
0.363 MRR / 0.421 NDCG@10, deliberate per `a18dd985`: after a wipe the rebuild
must at least beat having no graph — so this run's retrieval half is a
comparison against nothing, not against the 0.496 the 09-03 run was held to.
The gate passed nine checks and failed one: `eval_category_regression`, hard
−0.051 against the −0.05 limit — the same check class that abandoned 09-03.
`swap` ran with `--force`, after an ABBA re-measure under the regression lock
(run spread 0.013, every category delta inside it) and a rule stated *before*
the result, on Alan's call — recorded in `FORCE-SWAP-REASON.md` beside that
run's `gate.json`. `rebuild-state.json` kept only `gate: false` beside
`swapped_at` — the override left no trace in the state every later reader
reads (**#2967**) — until `92bd3797` (2026-10-18) made a forced `swap` record
`forced`, `force_reason` and `force_overrode` into that state; this swap itself
predates the record that would have held it. The live store today is that
rebuild tree — see the 2026-10-18 re-measure in *Scale*.

And the 977 junk-named entity directories went out with the wiped tree rather
than through review: the rebuild's own gate counted 0 junk dirs before
swapping, the extractor rejects those names before registration, and
`_pipeline/memory-graph/junk-entities-review.json` no longer exists. The stock
was disposed of, not dispositioned.

---

## Tools

`fact_get`, `fact_add`, `fact_resolve`, `fact_resolve_apply`,
`fact_invalidate`, `fact_relate`, `fact_relationships` (`agent_mcp/facts.py`),
and `vault_recall` (`agent_mcp/vault.py`).

#376's four verbs (`remember`, `recall`, `forget`, `improve`) sat over these
from 2026-09-09 and were retired on 2026-09-23, with `fact_check` (a second
name for `fact_resolve`) and `fact_profile` (whose cap and `query` ranking
`fact_get` took). `fact_path` and `fact_neighbors` were then deleted on
2026-09-24 (#1077): no session stored on this box has ever called either, while
the writer `fact_add` has hundreds, so the server was advertising an
N-hop expansion no caller used — and its description told callers to work
around a truncation only that dead walk could reach. `fact_relationships`, the
edge reader that does carry traffic, took the confidence floor the walk used
to hold (`min_confidence`, default 0.0 = keep every edge).
`architecture/memory.md` has why, and the `improve` loop (#84, nightly, plan
mode), which runs from its script.

Three of those address a fact by `<file, id>` -- `fact_resolve_apply`,
`fact_invalidate` and every revert report -- so the ID has to name exactly one
fact. `scripts/memory/repair_fact_ids.py` is the repair when it does not; see
**The rebuild** for what it fixed and why the merge path kept re-creating the
problem.

`fact_resolve` reports, and marks nothing. It used to default to
`auto_resolve=True`, so a call that reads like a query silently marked facts;
#1326 removed the parameter — a call that still passes it gets the report and
a pointer to the verb that acts, and the old id-keyed marking, which aimed at
an id that is a per-file counter and invalidated 25 facts from 2 planned
actions on live `Assistant`, was replaced by `(file, id)` marks that refuse a
mark whose file is unknown. Its contradiction detector fires on token overlap
above 0.6, which is two facts phrased similarly, not two facts that disagree.

`fact_resolve` and `fact_resolve_apply` share that detector, and it is pairwise —
O(n²) in the entity's fact count. It is refused above `FACT_GODNODE_THRESHOLD`
inside `_detect_contradictions_sync`, so both tools inherit the refusal; the
guard used to sit on `auto_resolve` alone, which left the reporting path
running the scan. Against `Lloyd` that was 15 million comparisons: 113 seconds
through MCP, returning 32,857 "contradictions" that were almost entirely the
overlap heuristic firing on two facts phrased alike. Both tools now take
`category` to scan a slice — 113s → 4ms.

## Review log

- **2026-12-17 — stale.** The machinery re-verified whole and holds: the store API
  and its guards (`_require_database`, the `create=True` branch, the #3734
  cwd-relative refusal, `BEGIN IMMEDIATE`, the `PRAGMA data_version` invalidation),
  `ORIGINS`/`EDGE_TYPES`/the 13 `CATEGORY_VOCAB` categories, the gate order and
  `gate_entity_name`'s loud `IdentitySchemaUnavailable`, every tool registration,
  `fact_resolve` and `fact_resolve_apply` among them, the retrieval defaults (rerank off, the
  god-node threshold at 50, the `fact_get` cap at 10, `min_confidence` 0.0), the
  write-gate constants and `same_claim` at `agent_mcp/fact_write_gate.py:324`, the
  #1148 one-writer invariant on `_pipeline/relations-index.json`, and the cadences
  (#24 6x-daily, #48/#51/#74 daily and #67 weekly, all `up_next` on the scheduler).
  Two statements had gone false. Rule 2 called the human SUFFIX queue un-owned
  *and* un-aged: `kg_hygiene.merge_queue_report` (#3407) and the dated review packet
  (#4228 with its applied-population arms) have since given it a count and an age,
  with still no alarm on the row. And §Scale attributed the standing NULL-provenance
  residue to #4227's `/tmp` scratch, which is gone — 0 indexed rows name a `/tmp`
  path on 2026-12-17 — while the 4 that remain come from `fact_add` accepting a
  STATED fact with no `source_doc` under a `provenance_pct` gate that wants 100,
  filed **#5281**. Two gaps in the page rather than the code, recorded not corrected
  for want of room here: §The gate's table lists nine checks while
  `kg_rebuild.py` has also run `carryover_edges` since `1cf87dfb5` (2026-09-27), the
  #1664 half that makes an interrupted edge replay fail the swap instead of
  promoting a tree with no graph in it. Re-measured Scale
  and the origin table 2026-12-17 (read-only): 57,578 fact files · 247,316 indexed
  rows · 126,638 edges with 74,988 active · 357 aliases.
- **2026-11-17 — stale.** The machinery re-verified whole against the tree —
  store API, `ORIGINS`/`EDGE_TYPES`/`CATEGORY_VOCAB`, gate order, gate
  thresholds (100/0/0/0/98/30/0.05), the write-gate constants (NOOP 0.8, UPDATE
  0.3), tool registrations, cadences (#24 6x-daily, #48/#51/#74 daily, all on
  the scheduler), and rule 3's floor is moving again (`graph-baseline.json` at
  62,126, stamped 2026-11-16T16:01Z). But five statements had gone false, three
  of them behind fixes this document itself filed: the two `kg reindex` comments
  in `agent_mcp/facts.py` are gone (`15bc6fc5`, 2026-11-10); `fact_resolve` was
  still listed among the writers reindexing through `_reindex_files()` after
  #1326 made it report-only (the writer is `fact_resolve_apply` — an internal
  disagreement with §Tools, which says it marks nothing); and the forced-swap
  "leaves no trace" sentence (**#2967**) was overtaken by `92bd3797`. Two
  mechanisms the doc predated are now recorded: `KGStore` refuses a
  cwd-relative path on every route (#3734) and a bare `--apply` refuses without
  `--tiers` (#4197), which turns rule 2's human gate into code; and
  `supersede_on_reextract` (dry_run since 2026-11-10) is a third, unarmed
  expiry route. Re-measured Scale and the origin table 2026-11-17 (49,472 files
  / 204,814 rows / 62,514 active edges / 292 aliases; among the 987
  conversation edges, 0 are the unclassified fallback type, confirming #420).
  Filed **#4227** (6 `facts_idx` rows
  index a `/tmp` bench-scratch corpus with no provenance at all) and **#4228**
  (the human-only SUFFIX_SAFE queue has no owner: 25 clusters, oldest waiting
  53 days).
- **2026-10-26 — #3354 fixed: the #51 writer bullet still typed its own edges.**
  §The write chain said co-access pairs from session trajectories landed as plain
  co-access edges, which stopped being true on 2026-09-12 (#420, `e4f6370f`):
  `land_approved_edges()` has written the type the Stage-2 classifier returned and
  kept `co_accessed` only as the fallback for a pair nothing classified. Measured
  2026-10-26 through `app.kg_store`: **0** edges of that fallback type among the
  562 `conversation`-origin edges, and none anywhere in the store, while the job
  is live (newest such edge `created_at` 2026-10-25T06:08:03Z). The same sentence
  stood in `architecture/autonomy.md`'s Knowledge-Graph Chain table and in the
  vault's `architecture/knowledge-graph.md`; all three now read classifier-typed
  with the fallback, and the vault note's write-path diagram lost its dry-run label
  and its human-runs-`--apply` arrow too — the same pair corrected below on
  2026-10-13 — with rule 2 of its own incidents list narrowed to match, so the note
  no longer says a person must run `--apply` two lines under a diagram that says the
  nightly run does it unattended. Pinned by
  `tests/test_kg_doc_claims.py::test_the_51_writer_bullet_says_the_edge_is_classifier_typed`,
  `::test_the_kg_chain_table_row_says_the_edge_is_classifier_typed`,
  `::test_no_architecture_doc_says_pairs_simply_become_co_accessed_edges`,
  `::test_the_51_claims_reject_the_pre_420_wording_when_restored`,
  `::test_the_vault_note_says_the_edge_is_classifier_typed`, and
  `::test_the_vault_note_diagram_shows_48_applying_the_mechanical_tiers`, with
  `::test_the_quoted_fallback_chain_is_the_chain_the_code_runs` parsing
  `land_approved_edges()` so the sentence is checked against the writer and not only
  against itself.
- **2026-12-21 — #5344 superseded #3221's measured ratchet: the floor is frozen against
  the run it guards.** An ordinary measured `--apply` no longer moves an existing positive
  damage floor even when its store holds more than it — `update_baseline` bootstraps an
  absent file and writes nothing else, so the reference is byte-for-byte unchanged across
  an apply in either direction. The ratchet test it replaces is named here rather than
  left to vanish: `test_a_measured_apply_above_its_floor_ratchets_the_floor_to_its_pre_apply_count`
  is now `test_a_measured_apply_above_its_floor_leaves_the_floor_byte_identical`, and its
  sibling `test_update_baseline_keeps_the_max` is now
  `test_update_baseline_bootstraps_an_absent_floor_and_never_revises_one`. The exception is
  the named action: `--record-damage-floor` records a count through `record_damage_floor`
  with a required `--floor-event` and a required ISO `--floor-event-date`, both stored
  beside `active_edges`, and it is the only route that revises a positive floor — so the
  absence of an `event` key still means "seeded by a bootstrap, no restore recorded",
  which is the distinction owed after landing (no restore event has ever been recorded
  here; the standing 76,100 is a seed). Why the ratchet went rather than being re-tuned:
  with it in force the guarded ratio could only sit at or above 1.0, and `active_edges`
  fell on 0 of the 85 nightly readings from 2026-09-23 to 2026-12-20, so the coarse
  fraction below it had no fall to catch — and that fraction still passes the only partial
  loss on record (2026-08-22: 3,789 active edges rebuilt against the 7,260 floor, 0.5219;
  the 4,029 reading, 0.5550), which `test_degraded_reason` now pins as a blind spot rather
  than as a calibrated limit. What remains pinned unchanged: the severe-loss refusal, the
  empty-store refusal (the only branch proven to bite), and `backup-graph.sh`'s
  `active_edges` contract at `_pipeline/memory-graph/graph-baseline.json`. Pinned by
  `tests/test_entity_sweep.py::test_a_measured_apply_above_its_floor_leaves_the_floor_byte_identical`,
  `::test_update_baseline_bootstraps_an_absent_floor_and_never_revises_one`,
  `::test_damage_floor_writer_requires_restore_event_and_date`,
  `::test_recording_a_floor_from_the_cli_writes_the_file_the_guard_reads` (the process
  boundary: the action writes `<out-dir>/graph-baseline.json`, the same path `--apply`
  reads, not the module's default constant),
  `::test_severe_loss_below_half_frozen_floor_refuses_apply`,
  `::test_empty_store_refuses_with_floor_present_or_absent`, and
  `tests/test_backup_graph.py::test_positive_active_edges_with_floor_provenance_still_permits_backup`.
  Not built here, and owed on the item: the control band itself. Its statistic is the
  nightly CHANGE of the count, its limit must be quoted as ±k sigma of the measured change
  with the ARL measured on the same window — a centred ±3σ band fires 3 times on these 85
  changes, an observed ARL ≈ 28 nights against the textbook 371 — its frozen Phase-I window
  must live where the retention sweep cannot reach it. The band remains **not implemented**;
  the sweep and health report emit `PHASE_I_WINDOW_ABSENT` for a missing or invalid window,
  while the backup guard keeps its separate coarse 50% backstop.

- **2026-10-24 — #3221 fixed: rule 3's floor had stopped moving.** (Historical entry;
  #5344 superseded its "apply path now ratchets" sentence on 2026-12-21.) The rule said a
  floor is "bootstrapped only by a run that went on to apply", and after #2968 that
  was true in a way nobody intended: the move put `update_baseline` below the guard
  decision inside `if not baseline_measured:`, so a run that *read* a floor never wrote
  one and the max-ratchet was unreachable on every nightly #48 apply. Measured on disk:
  `graph-baseline.json` frozen at 50,152 (`recorded_at` 2026-10-17T15:19:37Z) across six
  applies whose own `safety.active_edges` climbed to 52,878, each reporting
  `baseline_active_edges: 50152`. Three consumers read that one number — the sweep's
  guard, `backup-graph.sh`'s `THRESHOLD=$((BASE / 2))` and
  `knowledge-health-report.py`'s `baseline * 0.5` — so a 27,802-edge loss (53% of the
  store) passed all three. The apply path *then* ratcheted the floor after the decision,
  on the count it read before applying, max-only as ever; the dry-run stayed
  bootstrap-only. Both of those sentences are past tense on purpose: #5344 removed the
  ratchet on 2026-12-21, and an entry that kept writing it in the present would leave a
  false rule standing in the paragraph that explains why the rule changed.
  Rule 3's (b) also credited `update_baseline` being max-only with self-healing a
  refused backup within one nightly sweep — true, but by the #48 dry-run's bootstrap of
  an absent floor, not by max-only, and the sentence says which is which. Pinned by
  `tests/test_entity_sweep.py::test_a_measured_apply_below_its_floor_never_lowers_the_floor`
  (the half of #3221 that survives the freeze: a leak still cannot lower the reference),
  `::test_a_refused_apply_leaves_the_floor_it_compared_byte_identical`,
  `::test_a_dry_run_bootstraps_an_absent_floor_and_never_ratchets_one_it_read`, and
  `tests/test_kg_doc_claims.py::test_rule_3_names_which_run_may_move_the_floor_and_what_re_heals_a_refused_backup`.
  Its upward half is no longer pinned because it no longer exists:
  `test_a_measured_apply_above_its_floor_ratchets_the_floor_to_its_pre_apply_count` was
  replaced in the #5344 diff, and its successor is cited in the 2026-12-21 entry above.
- **2026-10-18 — stale.** All the machinery is live and re-verified against the
  tree (store API, gate order, write chain, tools, the doc-claim tests), but the
  document's *measured state* was three weeks behind an event it never
  mentioned: the live store was wiped on 2026-09-22 and a completed rebuild
  swapped in on 2026-09-23 with `--force` after `eval_category_regression`
  failed by 0.001 against a baseline scored on the empty graph. Added *The
  2026-09-22 run*; re-measured Scale on the current tree (15,164 dirs / 41,557
  files / 161,168 rows / 50,558 active edges / 239 aliases / 0 NULL
  `created_at`/`source_doc` — the provenance gap called "still outstanding"
  closed with the swap, and the 977 junk dirs and 4,028 mechanical aliases went
  out with the old tree, which also carries `conversation`-origin edges, 0 in
  the new store until #51 re-grew them); corrected the paraphrase gate from
  *ships off* to its live `noop` mode; narrowed the sweep's `--apply` fail-open
  claim to what #1557 left open; replaced `fact_resolve --auto_resolve`, a verb
  #1326 removed, with `fact_resolve_apply`; re-dated the candidate sidecar
  (432 names); dropped three drifted `file:line` citations; recorded that the
  09-03 run's kept artifacts dir is itself gone. Filed **#2967** (a forced
  `kg_rebuild swap` leaves no trace in `rebuild-state.json`) and **#2968** (a
  degraded-but-nonempty store with a missing baseline still applies unrefused).
- **2026-10-13 — #2641 fixed: the apply rule now shows its narrowing.** Two sites
  in this file still said #48 only ever proposes and that a person is the one who
  applies: rule 2 in §Rules that came out of the incidents, and the write-path
  diagram, which labelled the daily run dry-run-only and ended with a human
  reading the plan and applying it. Neither has been true since Alan's ruling on
  #990 (2026-09-16) — step 3 of the job's own skill prompt ends every scheduled run
  with `--apply --tiers CASE,PUNCT`, the apply reports land daily, and the run
  records leave the gate-approved SUFFIX clusters for a person to apply — so a
  reader who obeyed this doc was stopping the nightly write the job is authorised
  to make. Rule 2 and the diagram now name the two mechanical tiers as unattended
  and keep every apply beyond them, a SUFFIX merge, a human act; the narrowing, not
  a repeal. `architecture/autonomy.md` already said this in its job roster and the
  paragraph under it — this file was simply never brought along. Pinned by
  `tests/test_kg_doc_claims.py::test_rule_2_says_48_applies_the_mechanical_tiers_unattended`,
  `::test_the_write_path_diagram_shows_48_applying_the_mechanical_tiers`,
  `::test_the_rule_names_the_narrowing_not_a_repeal` and
  `::test_review_log_names_2641_and_both_corrected_sites`.
- **2026-09-18 — #1236 fixed: an absent store now refuses instead of answering
  0.** The module-level reader `store()` calls `_require_database()`
  (`app/kg_store.py`) before it opens anything, so a path with no database
  raises `StoreUnavailable` naming the resolved path and leaves no file behind —
  where it previously mkdir'd, `sqlite3.connect`'d into existence and answered
  `facts_idx.count() == 0`, which is what a job booting from a self-mod worktree
  hit, because `_pipeline/` is gitignored. `KGStore(path)` and `configure(path)`
  still provision, so the rebuild and every test fixture keep creating; the
  rebuild's `extract` phase now creates `kg-rebuild.sqlite` by name, because the
  extractor only warns on `StoreUnavailable` and would have extracted a corpus
  with no edges. Pinned by
  `tests/test_kg_store.py::test_default_store_refuses_an_absent_database_and_creates_no_file`,
  `::test_default_store_refuses_without_making_the_missing_directory`,
  `::test_a_reader_process_refuses_an_absent_store_and_leaves_no_file` and
  `::test_the_provisioning_routes_still_create_an_absent_database`. Counts still
  have to name the path they read: the live tree holds ~314k indexed rows and a
  worktree has no store at all, so the same query is now either a real number or
  a refusal, never a zero.
- **2026-10-29 — a guessed path can no longer lay a store in the data root.**
  #1236 closed the reader route; the provisioning route stayed open to a probe
  that typed the wrong path. On 2026-10-26 a worker's Bash heredoc ran
  `KGStore('<data root>/kg.sqlite')`, which laid an 81,920-byte schema-only
  copy at the top of `~/lloyd-data` that answered every count with 0 beside the
  populated `_pipeline/vault-derived/kg.sqlite`; it sat three days until the
  guardian's row-measured shadow check (#3481) alerted on it hourly (#3551,
  #3558, #3559, #3566). `KGStore(path)` now refuses an ABSENT path inside the
  data root unless it is `VAULT_KG_DB` or sits in that store's directory (where
  `kg-rebuild.sqlite` is built), naming the live store and `store()`;
  `KGStore(path, create=True)` is the deliberate override and `configure()`
  passes it, so tests and rebuilds are unchanged. An existing file and any path
  outside the root are untouched. Pinned by `tests/test_kg_store.py::
  test_a_new_store_at_the_data_root_top_is_refused_and_nothing_is_created` and
  its two siblings. The stray itself was moved to
  `quarantine/tree-strays/2026-10-29-kg-sqlite/`, which the shadow walk now
  skips (`datawatch.data_root_shadows`).
- **2026-09-18 — stale.** The mechanisms all still exist and the nine rules are
  all still enforced in code, but the document had stopped describing the live
  store: re-measured the Scale section (26,110 dirs / 71,868 files / 314,613
  indexed rows / 53,002 active edges / 54% node coverage), corrected the
  provenance claim (the gate's `provenance_pct` now reads ~100% while
  `created_at`/`source_doc` are NULL on 65% of rows — the metric moved, the
  coverage did not), corrected the `conversation` edge count from 2 to 143 and
  the origin table, dropped two numbers no query supports (the 11 junk dirs and
  the 30-snapshot daily-retention claim; junk is 977 dirs under the gate's own
  predicate, and `_pipeline/vault-derived/store-backups/` is a different,
  unrotated series written by apply scripts). Three architecture findings filed
  against the tree, not the prose: **#1234** (a withdrawn schema declaration is
  never retracted — `Task` still routes to `Entity Resolution Sweep`), **#917**
  (both degraded-graph refusals fail open on a missing `graph-baseline.json`),
  **#1236** (an absent store is auto-created empty, so `count()` answers 0 rather
  than raising — the rule-7 invariant held only for a file that exists and will
  not open; closed by the entry above, same day); the duplicate-fact-stock
  finding merged into the open **#1144**.

- **2026-12-03 — #4814 fixed: §Retrieval's `graph_rerank` row stopped asserting a
  default it does not have.** The row's last sentence was present perfect about a period
  that had ended, one line under a Default column reading **False** and a constant bound
  to False (`RECALL_GRAPH_RERANK`), so a reader skimming the table took the rerank to be
  served on — the misreading #1001 was filed for. This is the third copy of that
  sentence: #1001 corrected the code comment (`166067e5d`, 2026-09-24) and
  `architecture/memory.md`, was triaged into recording no clause for this row, and closed
  with it standing. The row is dated history now — default-on 2026-05-12 → 2026-09-03,
  flipped off by `59cd7bf` — and that was one event, not two: the commit introduced the
  constant already False, deleted the read site that passed a literal True, and carried
  the measurement labelled 2026-09-04 in its own message. The vault's
  `architecture/knowledge-graph.md` carried the row byte-identically and is live-served
  to recall (`vault_search.architecture: both`, and `RECALL_DJEV_FLOOR` gives the
  `architecture` collection two guaranteed floor slots), so the copy went in the same
  pass instead of being left as the surviving instance — #3354's failure mode again. The
  2026-09-04 numbers, the +6-13% they overturned and the reason (never re-measured after
  the graph was rebuilt) are unchanged. Pinned by `tests/test_kg_doc_claims.py`, four
  nodes:
  `::test_the_graph_rerank_row_dates_its_default_on_period`,
  `::test_the_graph_rerank_row_agrees_with_the_constant_it_reports` — the Default column
  against `RECALL_GRAPH_RERANK` parsed out of `agent_mcp/vault.py`, so a flip in the code
  reddens the row instead of ageing it quietly —
  `::test_the_vault_note_dates_the_graph_rerank_default_period`, and
  `::test_the_graph_rerank_row_rejects_the_undated_wording_when_restored`, which splices
  this row's old wording back and requires the predicates to refuse it.
