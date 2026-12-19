---
segment: architecture
relations:
  related-to:
  - architecture/autonomy-jobs.md
  - architecture/subliminal.md
  - architecture/tools.md
  - architecture/automod.md
tags: [architecture]
summary: 'Skill system: SKILL.md procedures in ~/obsidian/skills/, the four surfaces
  that read them (prompt index, turn-start injector, dispatch-time deliverer, vault-round
  loader), and the phantom-tool gate.'
type: reference
date: '2026-12-19'
status: implemented

---

# Skill System

Skills are on-demand procedures Lloyd reads before executing. They are plain
markdown files, not code packages — a directory with a `SKILL.md` in it, and
optionally supporting files (`autolink/autolink.py`, `arxiv/scripts/`,
`github-pr-workflow/references/` + `templates/`).

**Until 2026-07 this document described a different system.** It was written
against OpenClaw, and named a marketplace (ClawhHub), an install tool
(`skills_install`), a security-validation pipeline, a built-in skill directory
under `~/.npm-global/lib/node_modules/openclaw/skills/`, an installed-skill
directory at `~/.openclaw/skills/`, and a claim that skills are *not* loaded
into the system prompt (`maxSkillsInPrompt=0`). None of that is true of Lloyd.
Neither path exists on this box, no marketplace or installer code exists in the
tree, and the skills index **is** in the system prompt on every turn. The doc
also named `skills_get` and `file_read` as the way to read a skill; both are on
the phantom-tool ban list (`scripts/skill_lint.py:372`,
`tests/test_skill_tool_names.py::PHANTOM_TOOLS`) — this file was itself an instance of the
defect described under "Phantom tool names" below. Its skill inventory listed
34 skills, of which 8 have since been archived and 3 no longer exist at all.
The history is kept here rather than deleted because the OpenClaw vocabulary
still turns up in the vault, in old skills and in `nightly-skills-management`.

## Where skills live

| Location | What it is |
|----------|------------|
| `~/obsidian/skills/` | the library — advertised count = live dirs minus the `status:` quarantine, re-derived per build; `GET /api/skills` answers it at any moment and no count of it is transcribed on this page (the ruling below, 2026-10-07) |
| `~/obsidian/skills/.archived/` | retired skills, kept on disk and in git |
| `~/lloyd/skills/` | historical second root — never existed; dropped from code and `config.yaml` 2026-11-09 |

**One definition of where skills live, since #1294.** `agent_mcp.skills.SKILLS_DIRS`
is what the code ships (`_BUILTIN_SKILL_DIRS`, `agent_mcp/skills.py:36` — **one**
root since 2026-11-09, the vault) unioned with `config.yaml skills.directories` —
built-in roots first, so a config entry never silently outranks them — de-duplicated
and `~`-expanded at import. One walker, `agent_mcp.skills.iter_active_skills`, reads
that list, and the prompt index, `GET /api/skills`, the Mission Control tab count,
`scripts/skill_lint.py`, `prefetch`'s skill cache and the MCP tools all consume it.
Before this, five code paths and one test helper each did their own `iterdir()` over
the same directories and only two of them applied the quarantine rule, so the
surfaces disagreed about *what a live skill is* — 189 advertised, 187 listed, 194
counted, about one vault. `prompt_builder._CANON_SKILLS_DIRS` survives as a
test-facing patch point whose `None` means "whatever `SKILLS_DIRS` is at call time",
read per build rather than copied at import; it used to be a second hardcoded pair
anchored to the *repo* location, which inside an automod worktree resolved to
`<worktree>/home/obsidian/skills` — a directory that has never existed, so a prompt
built in a round advertised **no skills at all** while the Skills page listed the
live vault.

`~/lloyd/skills/` never existed on this box, so it was never a tested path against
the live config; the 2026-11-09 review dropped it from `_BUILTIN_SKILL_DIRS` and
`skills.directories`. A tracked root is one `skills.directories` line away, and
the multi-root rules are still tested against a temp tree
(`tests/test_skills_single_walk.py`).

**Every by-name read goes through `find_active_skill`** (2026-11-09). `skills_read`,
`GET /api/skill-content` and the autonomy loader each used to join the caller's
string onto a root unchecked, so `../.archived/<x>` served a retired skill and a
deeper `../` any `SKILL.md` on the box. `valid_skill_name` refuses a `/`, a leading
dot or a `..`; the lookup then applies the walker's own rules — dot-dirs skipped,
quarantine honoured, first root wins. Front matter is parsed once per file version
(`_frontmatter_of`, keyed on mtime and size), so the per-build walk no longer
re-parses ~200 YAML blocks.

**Retirement is by directory, or by frontmatter, and the walker enforces both.** It
skips dot-prefixed directories and any skill whose `status:` is in
`_QUARANTINE_STATUSES`, so moving a skill into `.archived/` removes it from every
model-facing surface while keeping it on disk and in git history. The `status:`
quarantine is the other lever, and it is **not** the unused one the 2026-09-04 pass
found: when #1292 was filed, five skills (`groundskeeper-loop`,
`groundskeeper-research`, `nightly-behavior-test`, `nightly-morning-briefing`,
`nightly-prompt-audit`) read `status: archived` while still sitting in the live
directory. The live `status: archived` set changes as the lifecycle retires
skills in place, so it is not transcribed here — one
`grep -l '^status: archived' ~/obsidian/skills/*/SKILL.md` re-derives it. Every
quarantined skill is absent from every model-facing surface; until #1294 those
were absent from the index and the MCP tools but still listed, as
`enabled: True`, by the Skills page (#1292).

## The four surfaces that read a skill

A skill can reach a turn four ways, and they are deliberately different
mechanisms rather than one with options.

### 1. The index, in the system prompt

`prompt_builder._load_skills_index` (`app/prompt_builder.py:1563`) walks an optional
overlay root (`<overlay>/skills`, when `LLOYD_OVERLAY_DIR` is set — the
autoresearch bench runner passes one; what it may put there is bounded by
`_canonical_prompt_paths()` in `scripts/autoresearch/common.py`, today
SOUL.md / MEMORY.md / USER.md, so no variant has ever carried a skill)
plus every root `_skill_walk_roots()` answers
(`app/prompt_builder.py:_skill_walk_roots:258` — the walker's `SKILLS_DIRS`, one
built-in root plus whatever `skills.directories` adds),
dedupes by directory name (first root wins) and emits the advertised list —
with descriptions **on** since 2026-09-25 (`skills.index.descriptions: true`;
the P5 eval reached the right skill as often as the names-only line at the same
judge score, `eval/measurements/skills-index-2026-09-25.md`): a header
`Available skills (name — what it is for):`, then one line per skill
alphabetically, where a `— description` suffix (clipped at
`max_description_chars`, 100) is granted in 30-day-usage rank order while the
whole index fits `budget_chars` (12,000) — a grant that does not fit is skipped
and a later, shorter one may still take its place, and no skill is ever dropped
to make room (`skills.index.advertise_top_n`, unset, is the only knob that would).
`descriptions: false` still renders the old single
`Available skills: name, name, …` line byte for byte. Wrapped by
`build_system_prompt` (`app/prompt_builder.py:479`) as:

```
<available_skills>
Available skills (name — what it is for):
- queue-health-check — Fleet watchdog for the Lloyd autonomy system…
- ralph-loop
…
</available_skills>
Note: relevant skill content is automatically injected into each
user message as <context> when matched.
```

**The rank is chat use, computed off the request path** (2026-11-09).
`_skill_rank_counts` used to scan every event log inline, once per UTC day per
process, inside the synchronous `build_turn_options` an async route calls — 13.2 s
over 22.5k logs when measured, a stall of every request on the first turn after
midnight and after every restart. Now a call never scans: it answers from memory,
else from `SKILLS_INDEX_RANK_PATH` (`_pipeline/skills-index-rank.json`, written by
whichever process refreshed first that day), else starts one background refresh and
answers with the last persisted rank until it lands. The refresh reads chat
sessions only (`include=` on `skill_injection_counts`, which also skips files not
written inside the window and lines naming neither counted event): 97% of offers
were worker traffic, so a whole-store rank spent the description budget on
scheduled-task skills (`retention-sweep`, `queue-health-check`, …) that reach their
task by name.

**`skills.index.chat_scope`** (2026-11-09, `all` by default, which renders the
index exactly as before). `discoverable` leaves out of a *chat* prompt every skill
an autonomy task binds by `skill_name`/`skill_path` (`autonomy_bound_skill_names`,
read off the task front matter) and every skill whose front matter says `surface:`
without `chat`, and ends the list with one line naming the hidden count and
`skills_search`. Worker and autonomy prompts always list every live skill, so the
prewarmed worker head does not change. Nothing becomes unreachable — prefetch still
scores every skill, `skills_read` and `skills_search` still serve them — it is only
unadvertised. The arm that decides it is `scoped` in
`eval/run_prefetch_cost_eval.py`, beside `no_index` (no `<available_skills>` block
at all), both read against `desc_push`. **Measured 2026-11-09, kept at `all`**
(`eval/measurements/skills-index-scope-2026-11-09.md`): `scoped` reached the right
skill exactly as often and saved 96 prefix tokens, because the description budget
re-spends what the hidden names free; `no_index` saved ~2.9k and lost the right skill
on 3 of 51 turns, gaining none.

Its size is measured per build, not quoted here: the skills index is one of the
named components in the `PROMPT_BUDGET` line `log_prompt_size`
(`app/prompt_builder.py:76`) writes once per build, called from
`build_system_prompt` at `app/prompt_builder.py:722`, against an 80,000-char
tripwire (`PROMPT_BUDGET_CHARS`, `app/prompt_builder.py:41`).
Because the library grows nightly and the budget does not, the granted
descriptions are the budget's first casualty — the least-used skills ride
name-only lines. The note at the end exists because the index alone
would read as "call something to load these"; what actually happens is surface
2.

`include_skills_index` defaults to `True` and every production caller takes the
default (`app/routers/turn_options.py::build_turn_options`, the one builder
for chat, ambient, flush and voice turns since P13.4, and `app/autonomy.py:5819`). The `False` branch is for tests
that assert on the rest of the prompt.

**A quarantined skill is excluded from the index, and that is not cosmetic.**
`_is_quarantined_skill` (`app/prompt_builder.py:1161`) is an **alias** of the
walker's `agent_mcp.skills.is_quarantined_skill_file`
(`agent_mcp/skills.py:231`) — the old name survives for its tests, the rule lives
once. It drops anything whose frontmatter
`status:` is in `_QUARANTINE_STATUSES` (`agent_mcp/skills.py:88`) — `inactive`,
`archived`, `disabled`, `retired`, `quarantined`. The vocabulary is **imported
from `agent_mcp.skills`** (`:248` is that module's `skill_roots`; `iter_active_skills` arrives with it at the top of `app/prompt_builder.py`, and the set is never restated here), and the fallback that
used to sit beside the import is **gone**: the `try/except` wrapper and its
hardcoded set were deleted, because a fallback that silently re-derived the
roots and re-spelled the set was a second definition nothing could see taking
over, and `app/prefetch.py` has imported the module unconditionally all along —
the wrapper protected a path that does not exist. `prompt_builder` holding no
second list is now asserted:
`test_quarantine_vocabulary_matches_the_mcp_skills_module` in
`tests/test_prompt_builder_overlay.py` checks
`not hasattr(pb, "_QUARANTINE_STATUSES")` and that the alias *is* the
walker's function. The check therefore pays the walker's real front-matter
read, and since the 2026-11-09 cache that read is the cheap one:
`is_quarantined_skill_file` asks `_frontmatter_of` (`agent_mcp/skills.py:201`),
keyed on `st_mtime_ns` + size, so a skill whose file has not moved costs a `stat`
per build and no YAML parse, and the ~200 blocks are re-parsed only when one
changes. What the alias bought, and it was the point, is correctness: the 2,000-char head read and line scan it replaced called a
nested `metadata: openclaw: status: archived` a retirement and missed a
`status:` below the cut, and one definition outranked the saved microseconds.

### 2. The turn-start injector (prefetch)

`app/prefetch.py` scores the *user's message* against every skill and injects the
winner's body into a `<context>` block ahead of the turn. Thresholds
(`app/prefetch.py:128`):

| | value |
|---|---|
| `SKILL_THRESHOLD_FIRST` | 3.0 — inject full body |
| `SKILL_THRESHOLD_SECOND` | 4.0 — inject second skill as excerpt |
| `SKILL_BODY_MAX` | 6000 chars |
| `SKILL_EXCERPT_MAX` | 500 chars |
| `SKILL_CONSTRAINTS_MAX` / `SKILL_EXCERPT_CONSTRAINTS_MAX` | 1000 / 300 chars — hard-constraint lines carried from past the cut (#657) |

Rendered by `_format_context` at `app/prefetch.py:1511` as
`<skill name="…" score="…">` and, for the runner-up, by `_format_context` at
`app/prefetch.py:1515` as `<skill name="…" score="…" excerpt="true">`. When nothing
matches *and* the message is a genuine new task rather than a continuation, the
`<skill-hint>` leg of `_format_context` (`app/prefetch.py:1585`) nudges toward
`skills_search` — the low-confidence
branch was dropped as pure noise, because the model trusts a low-scoring
auto-pick ~95% of the time regardless.

Scoring lives in `_score_skill` (`agent_mcp/skills.py:683`), the scorer
`agent_mcp/skills` shares with the MCP
tool so the two cannot drift: name hits ×3, description ×2, tags ×1.5, body
×0.3 capped at `_BODY_HITS_CAP` (`agent_mcp/skills.py:525`) = 4; a pseudo-query term
(#1490) rides the same function and is **off** — the generator (`scripts/skill_pseudo_queries.py`),
the cache path (`SKILL_PSEUDO_QUERIES_PATH`) and the eval all exist, but
`skills.pseudo_queries.enabled` is absent from `config.yaml`, and off is
byte-for-byte the old scorer (`eval/measurements/skill-pseudo-queries-2026-09-25.md`).
**A body hit can never qualify a skill on
its own** — `require_metadata_hit=True` scores zero without a name/desc/tag
overlap. That rule is #311: generic English tokens in a query bag-of-words
matched arbitrary 5-15 KB bodies and pulled `powerpoint` onto graph-classifier
work twelve times.

Because the scorer weights the *name* ×3, a name sharing a token with the query
wins regardless of meaning, and two skills were renamed on 2026-09-04 for that
reason alone: `https-migration-gotchas` → `tls-migration-gotchas` (it matched
every prompt containing a URL, on the token "https", and was taking the top
slot on fetch prompts) and `web-lookup` → `web-search-and-fetch` (it carried
neither of its own trigger verbs in its name and lost to `youtube-content`,
7.2 vs 5.6, on "fetch <url> and summarize it"; it now wins at 8.6).

Two performance properties are load-bearing. Token sets are memoized on the
cached skill dict (`_skill_token_sets`, `agent_mcp/skills.py:528`) — re-tokenizing
~1.5 MB of bodies cost ~83 ms of GIL-held CPU on *every* turn and starved the other
prefetch legs; it is ~1 ms now. And the skill list is rebuilt only when a
`SKILL.md` mtime changes, checked at most every 15 s (`agent_mcp.skills.load_skills_cached`,
one cache per process shared by prefetch and `skills_search` since 2026-11-09 — the
aggregator's search used to re-read the whole library per call).

**Chat turns re-order the lexical offers by meaning** (2026-11-09,
`app/skill_embed_rank.py`, `skills.embed_fusion`). The name weight above is why
retrieval came to depend on naming; the fusion leg adds a cosine between the turn and
each skill's `name: description` (Qwen3-Embedding-0.6B on CPU, the `app.qwen3_embed`
forward pass) to the lexical score of the top 16 offers and sorts them by the sum.
It re-orders and never admits: scores stay lexical, so the injection gate, the
rendered `score=` and the telemetry are unchanged, and a skill with no metadata hit
still scores 0. Measured on the gold set at weight 2: hit@1 0.510 → 0.686, recall@5
0.677 → 0.755, expected-empty named 15/24 both, robust to instruction wording and a
split-half check (`eval/measurements/skill-embed-fusion-2026-11-09.md`). The cost is
~150 ms CPU per chat turn under a 200 ms deadline (late = lexical order) and ~2.5 GB
RSS, loaded on the first chat turn; vectors build once in the background and are
cached by text hash (`SKILL_EMBED_CACHE_PATH`). Worker sessions skip it. The same
cosine re-orders the `skills_search` **tool** under its own key,
`skills.search_embed_rerank: true` — on since 2026-11-10, and it loads the
embedder into the aggregator rather than the backend. This is not
the 2026-09-14 "geometric" arm, which replaced the lexical score with similarity and
admitted on a 0.62 floor — the `admit` pool in the eval reproduces why that lost.

`_stem` (`agent_mcp/skills.py:458`) is a single-suffix plural collapse, not a real stemmer, and
exists for one logged failure: "full systems check" picked `claude-sdk-check`
over `system-health-check` because "systems" ≠ "system".

**Plan mode binds its playbook by name.** A plan-mode turn is always handed
`plan-mode-authoring` (`prefetch.PLAN_MODE_SKILL`) in the body slot, pinned by
`_pin_skill` at no less than the top score. Until 2026-11-09 it got there by adding
`plan`/`mode`/`authoring` tokens to the user's query, which also lifted every skill
with those words in its metadata into the excerpt slot; the user's own tokens now
choose everything after slot one.

This surface is **chat-path only**. `app/autonomy.py` builds its own prompt and
never calls prefetch, so a scheduled task gets its skill from surface 4
instead.

### 3. Dispatch-time delivery (#536, default-off)

`app/harness/skill_dispatch.py`. The turn-start injector scores prose; what it
structurally cannot do is key on the tool the agent is about to call. On a
boilerplate worker prompt there is nothing protocol-shaped to match, so the
rule that matters — "never reach for yt-dlp on this box", "restart this unit,
not that one" — is absent at the only moment it is load-bearing.

This is a second injector, not a replacement. It runs **inside** the PreToolUse
walk on a drafted call, keyed on tool name plus argument pattern. The drafted
call is **not executed**: the loop returns a *non-error* synthetic tool result
carrying the matched `SKILL.md`, and the model re-issues the call informed.

**`is_error=False` is the entire point of the second outcome.** The same
intercept expressed as a deny comes back `is_error=True` and is booked into
`tool_errors` (`run_task` at `app/autonomy.py:5631` appends those results, and reports the count at `:6306`) — the very
number this feature exists to improve, so a deny would make the fleet look
sicker exactly where it is being taught something.
`HookRegistry.fire_pre_tool_use` recognises
`skillDeliver` alongside `deny` (`app/harness/hooks.py:269`) and `app/harness/loop.py:3065`
renders it, in the same shape as the synthetic `ToolSearch` result above it.

**A deny beats a deliver regardless of registration order.** The walk holds a
deliver as provisional and keeps going (`app/harness/hooks.py:195`, `:269`), so a catastrophic
`Bash` is blocked rather than answered with a protocol card by a deliverer that
happened to register first. `install_skill_dispatch_hook` is still called after
`install_default_safety_hook` (`app/routers/turn_options.py::arm_skill_dispatch`) — not because
order decides the outcome, but so the walk reads in the order that matters.
The Task subagent path installs it the same way, beside its safety hook in
`agent_mcp/builtin_task.py`, under the same flag and with nothing
`already_injected` because a subagent gets no turn-start skills (#750). The
chat route arms it through `turn_options.arm_skill_dispatch`, which installs
for the `stream` kind only (P13.4); `build_ambient_turn` says why at the site —
a short decide-and-stop turn that would pay the round-trip for nothing. The
sync `post_message`, the other route without it, is deleted (P13.6).
`tests/test_task_subagent_skill_dispatch.py` pins the subagent install and
`tests/unit/test_skill_dispatch.py` the one-install shape of the builder.

Three rules ship (`DISPATCH_RULES`, `app/harness/skill_dispatch.py:116`), ordered so
the specific protocol precedes the general one that also describes it:

| skill | trigger |
|---|---|
| `voice-mode` | an action verb against `agent-tts` / `agent-livekit-server` / `lloyd-voice-mode.service`, in either word order; or launching `voice_mode.py` directly |
| `restart-lloyd` | `supervisorctl … restart\|stop\|start\|signal`, or `systemctl --user restart …lloyd…` |
| `youtube-transcript` | `yt-dlp`, `youtube-transcript-api`, `transcriptExtractor` |

Every trigger costs the model one extra round-trip (~2.7 s TTFT here), so a
false positive is expensive and the patterns name failure modes that were
actually logged, not topics. All three are **action-gated**: `supervisorctl
status agent-tts` is every health check on this box, and delivering a protocol
card on a read is a pure false positive.

`DispatchRule.fields` is a whitelist, not a hint — a rule that names
`("command",)` cannot fire on a `Write` whose `content` happens to mention
`supervisorctl`. A skill already injected this turn by prefetch is not
delivered again (`injected_skill_names` parses the `<skill name="…">` tags
prefetch rendered, rather than reaching into its internals), and a skill is
held at most once per turn — otherwise the re-issued call is held again and the
turn budget burns on one protocol. A rule naming a skill that is not on disk
logs and passes the call through; it never swallows a call with an empty lesson
attached.

**Default-off, and the config key is absent.** `enabled()` reads
`harness.skill_dispatch.enabled`, where an absent key, an unreadable config or
a false flag all mean not installed. There is no `skill_dispatch` block in
`config.yaml` because enablement was **decided against** on 2026-10-03, on the
probe's own numbers (#750's `owed_settled` ruling): `spurious_rate` 0.04% over
9250 replayed dispatches, projected compliance delta **+0**, and the one
protocol whose rule fired was already at 100% — shipping it would have bought
injected characters and nothing else. Quote the rate and you have to quote its
`n`: the corpus is the live session store, so the next run replays a different
count. The bar that would change this is **re-enable** a rule only when
`eval/run_skill_dispatch_probe.py` reports it firing on **non-meta** traffic —
not a round grading or testing the rule table, which is what all four triggering
dispatches were — with measured compliance **below 100%**. `skills: [...]` scopes
a rollout to one rule; the automod preflight denies the runtime config, so
setting either key is outside a round's reach — which is why the bar above, not
an approval queue, is what this section points at.

`eval/run_skill_dispatch_probe.py` is the offline probe: it replays drafted
tool calls harvested from real session transcripts against the rule set with no
model and no tool, reporting `spurious_rate` (the acceptance metric verbatim:
triggering dispatches over total) and a per-protocol compliance rate. The
"after" number is labelled **predicted**, because a rule firing proves the
protocol reached the model, not that the model obeyed.
`tests/unit/test_skill_dispatch.py` pins the rest, including that a deny beats
a deliver in both registration orders.

### 4. Autonomy, by name

A scheduled task binds its skill in frontmatter: `skill_name` (a slug) or
`skill_path`. `autonomy._load_skill_content` (`app/autonomy.py:3783`) resolves a
value containing `/` or ending `.md` as a path, and anything else as
a slug (see below); the body is pasted into the task prompt
under `Follow the skill instructions below` (`app/autonomy.py:3882`).

A task with neither is unrunnable, and says so once per task id rather than
silently dead-lettering: `hold_reason` (`app/autonomy.py:3617`) reports it as
`"no skill"`, and both fields are in `_parse_task_file`'s `fallback_fields` (`:165`), so a
task file that needed the degraded parser does not lose its skill binding.

A slug resolves through `agent_mcp.skills.find_active_skill` over every configured
root (then `<vault>/skills`), so since 2026-11-09 a `status:` quarantine reaches this
surface too: a task bound to a retired skill reports "Skill not found" rather than
running it. All 53 live bindings resolved to active skills when this changed. A
path-valued `skill_path` is still read as given.

## The MCP tools

Two, both read-only (`agent_mcp/annotations.py:57`), both served by the
`skills` module inside the lloyd-mcp aggregator (`agent_mcp/main.py:178`,
where its tools are spliced into `TOOLS`; the module itself is imported at the head of that file):

- **`skills_search(query, max_results=10)`** — ranked by the same `_score_skill`
  prefetch uses, so the rule above binds here too: body prose ranks and excerpts a
  skill that already matched on name, description or tags and can never qualify
  one, which is why a null answer carries `zero_result_reason` saying so rather
  than a bare `total: 0` (#4028).
- **`skills_read(name)`** — the full raw `SKILL.md` for a directory name.

Both are in the ToolSearch baseline (`config.yaml`), so they are
advertised on every request rather than needing discovery.

There is no install tool, no catalog, no remote source, and no `skills_get` or
`skills_list` — those two names are *banned*, see below.

## Frontmatter

`_parse_frontmatter` (`agent_mcp/skills.py:97`) splits on the first `\n---`
after a leading `---` and `yaml.safe_load`s it; a parse failure degrades to an
empty mapping and a body, never an exception. Fields the loaders actually read:

| field | read by | note |
|---|---|---|
| `description` | scorer (×2), `/api/skills` | required by `skill_lint` |
| `tags` | scorer (×1.5) | required by `skill_lint` |
| `category` | `/api/skills`, the `skills_search` payload | **never scored** — `_skill_token_sets` builds name/description/tags/body only; a missing one costs a blank field, never a dropped row |
| `status` | both loaders | quarantine; the live split re-derives by grep, see *Where skills live* |
| `written_by` | `skill_lint` authorship count (#774) | `{job, date}` from a writer skill, or `interactive`; none existed when introduced |

The directory name is the skill's `name` for every purpose that matters — the
scorer's ×3 weight is on the directory name, not the frontmatter `name:` field
— which is why a rename is a real intervention and why the two 2026-09-04
renames above worked.

`scripts/repair_skill_frontmatter.py` exists for the 2026-06 corruption family
that `skill_lint` flagged as DEAD: an indented `status:` after a flow-style
tags list, orphan col-0 list items, duplicate top-level keys, and a *second*
`---` block stacked under the first holding the real name and description. It
re-emits one valid block, verifies with `yaml.safe_load` before writing, and
leaves anything still broken untouched and reported. Dry-run by default;
`--apply` to write.

## Phantom tool names

**A skill naming a tool that does not exist is worse than no skill.** The model
calls it, gets an unknown-tool error, and takes whatever fallback the skill
documents. This is the defect this document itself carried.

The 2026-09-04 tool-choice investigation traced Lloyd's habit of shelling out
to `curl` to a skill literally named `websearch` — the one prefetch injected on
any web-shaped message — which instructed `web_search` and `web_fetch`. Neither
has ever existed in Lloyd; the tools are `http_search` and `http_fetch`. The
call failed, and the same skill named Bash + curl as the recovery path. The
same defect was in SOUL.md and MEMORY.md, which did not merely mention phantom
tools but *mandated* them: the output-shape gate told the model its skill
sequence must run through `skills_get`.

That is a class of defect, not one typo — an auto-generated skill can mint a
plausible tool name at any time, and nothing checked. The sweep found 40 skills
on the first pass and more against the live aggregator; **91 skills were
rewritten** onto the real tool with argument names fixed where they differed,
and three were archived as documenting tools that never existed.

Two gates now, deliberately at different cadences:

- **`tests/test_skill_tool_names.py`** is the hard one. `_active_skill_files`
  (`:231`) mirrors the walk's *rules* — dot-dirs and quarantine included — over the
  walker's **own** roots, read at call time through `_skill_roots()`, so what it
  guards is the live vault, not literally what one turn's index renders. Until #4365
  landed it kept a *second* answer to where skills live, bound at module scope: it
  missed `LLOYD_VAULT_ROOT` and `config.yaml skills.directories`, so a relocated
  vault or a second configured root put a skill into the prompt and outside the
  fence, and its `<repo>/skills` half named the root 2026-11-09 deleted from the code
  and `config.yaml` for never existing. The module fixture also used to
  `pytest.skip` on an empty walk while a round's `tests` rung runs with `HOME`
  pointed at the round home (`_child_env(isolate_home=True)`,
  called at `scripts/automod/gate.py:_run_suite:4295`, and
  `scripts/automod/worktree.py:ensure_round_home:100` keeps the vault out of it), so
  a fence that scanned nothing could still report a pass; an empty walk on the live
  checkout now fails outright (`_checked_skill_files`), skipping only in a worktree —
  the other half of #4362, closed on the same diff.
  Fails on any banned name where it does run. `KNOWN_UNFIXED` is **empty and stays empty**: a new entry means
  a regression, not a grandfathering. A second test guards the guard, asserting
  against live aggregator discovery that nothing in `PHANTOM_TOOLS` has since
  become real. A third asserts `web-search-and-fetch` exists, names all three
  `http_*` tools, and keeps its localhost carve-out — Bash + curl is correct
  there, and the positive half of the fix has to stay.
- **`scripts/skill_lint.py`** carries the same list as a `PHANTOM_TOOL`
  category so drift shows up in the weekly report rather than only when someone
  runs pytest.

The same file carries the path half (#1240): a skill or task naming a checkout
path that is not there fails
`test_no_active_skill_or_task_names_a_path_absent_from_the_checkout`, unmarked,
so it is in every round's `tests` rung and a vault commit can turn `main` red.
That happened three times in three days, each from a different nightly writer
and each time in a sentence that was true ("`~/lloyd/.t` is absent"): a
dead-path check cannot tell a path quoted as gone from a path to use. A rule in
the writing skill would be rewritten by the same jobs, so the writer-side check
is tracked code at the door they commit through (#1969):
`scripts/util/vault-commit.sh` runs `scripts/util/skill_path_findings.py` after
staging, which prints one `skill-path FINDING:` line per dead path the staged
edit **adds** to a `skills/*/SKILL.md` or `autonomy/*.md`, with the reword to
use. It loads `_absent_refs` from the test module rather than restating it, and
owns the bench_016 rule (`bench_dead_refs`) that
`tests/test_bench_audit_tasks.py` calls back. Report-only by design: the
wrapper's no-pathspec mode commits other writers' state, so a refusal would let
one job's sentence block every later job's snapshot. The fix for a finding is
always the prose (name the removed thing without a repo-rooted path), never
`PATH_KNOWN_UNFIXED` or the bench gold set.

Absence alone cannot tell a second pair of things apart either: a path a document
**reads** from a path it **creates**. A job that writes a report has to name the
path before the report exists, so on the night the job is filed its own output is
missing by definition — which is how `referential-integrity-ledger` reddened
three nodes at base over its `--report` file and its `mkdir -p` copy directory
(#2157). `_declared_outputs` answers that as a rule rather than a ledger: a path
the **same document** puts at a write site (`--report`, `--out`, `-o`, `>`, or
`mkdir -p`) is an output, and it is exempt only at that exact path and only when
the write site is checkout- or vault-rooted, so a placeholder, `$HOME/…` or a
parent directory exempts nothing.

`terminal` — the OpenClaw name for Bash, found as a call in 69 places — is
matched only as `` `terminal` `` or `terminal(`, because it is also an ordinary
English word. `read_text`/`write_text` were deliberately **not** rewritten:
those are pathlib, not tools.

Six names are exempt in both gates, because their job is to say these names
are not real: `web-search-and-fetch`, `nightly-skills-management`,
`trajectory-skill-mining`, `nightly-skill-consolidation`,
`autonomy-task-diagnosis`, `pipeline-dispatch`. The two sets stay separate
literals — `PHANTOM_EXEMPT` (`scripts/skill_lint.py:392`) and
`ALLOWED_TO_MENTION` (`tests/test_skill_tool_names.py`) — because two
different checks may each decide to exempt a skill; what #4363 added is that each
one is now bounded by the corpus of the gate that reads it, by
`test_neither_phantom_exemption_set_outlives_the_corpus`, which extends to these
two the same bound `AGENT_MENTION_EXEMPT` has had, one entry per walked skill. That bound is
what removed the seventh name: a plugin-authoring skill retired under
`skills/.archived/`, which both walks skip (`.`-prefixed directories), so its
entry shielded nothing while staying ready to re-grant the exemption to whatever
skill next bore that name, with nobody deciding it again. Being archived is not
being unreachable — one archived name also has a live directory — so the bound
keys on the walk, not on the archive.

## skill_lint

`scripts/skill_lint.py` is an advisory sweep writing
`~/obsidian/autonomy/skill-lint-report.md`. Its subject set is
`agent_mcp.skills.iter_active_skills()` (#1294) — the same live set every other
surface reports — where it used to walk its own hardcoded `~/obsidian/skills` with
no quarantine rule, so its weekly total counted retired skills the model can no
longer reach and never saw a second configured root. Narrowing the set is only
admissible because every finding is computed from the same walked records: a live
skill with a DEAD frontmatter or a PHANTOM_TOOL reference is still reported, and the
report now names the roots it scanned. The table's authority is the `rows` list in
`render_report` (`scripts/skill_lint.py`), which this page enumerates rather than
sizes: it held 15 rows as counted from the script on 2026-12-19, and
`tests/test_skill_lint_report_categories.py` re-reads that list to check both this
figure and the set named here, so a bucket added to `rows` without a sentence on this
page fails a test instead of quietly leaving the page a row short. That is the shape
the SIZE section below takes with `render_size`, with one difference that decides the
form: a SIZE figure measures a library that moves between sweeps, so nothing can hold
it and this page quotes none, while a `rows` count moves only when someone edits the
script — which is exactly the kind of fact a test can pin, and why this one is dated
here rather than dropped.
Over the skill file the rows are DEAD (unparseable
frontmatter, or description *and* tags both empty — the live scorer would
return 0 for any query), MISSING_DESC, DRIFT (description is output-framed
rather than trigger-framed), DUPLICATE (difflib name ratio ≥ 0.85 **and** description ratio ≥ 0.60), STALE (mtime
> 90 days and `status != active`), PHANTOM_TOOL, MISSING_SCRIPT (cites a file that
is not in the tree: a `~/lloyd/…` repo script, **or** — #4367 — an absolute path
under this box's home root that a read command in a shell fence of the skill puts in
command position, reported with its `line_no` and the `command` that authored it and
never excusable through `KNOWN_ABSENT_SCRIPTS`, which is dated debt for the citation
class only), LINE_CITE (#4875/#4718: a source file cited by a line number, a shape
that rots on the next commit — and its ban is **not** this row, it is the vault-land
refusal `skill_line_cite_errors` raises in `scripts/automod/vault_round.py` through the
validated-bucket error chain, so a skill carrying one cannot land at all and a clean
report here is not what enforces it; its 0 is carried — the grandfathered cites are
interpolated from the ban's own table — so it says "no new line-number cite", never
"no line cite remains"), LINE_CITE_STALE (an exemption naming a cite its own file no
longer holds, so the keep became a false claim in the ban's own list),
INJECTION_PATTERN (body instructs acting on
remotely hosted instructions or pipes remote content into a shell, #677),
DEAD_SYSTEMD_UNIT (a `systemctl` command names a unit living in neither the
repo's `agent-services/systemd/` nor the user tree, #1580), BAD_INTERPOLATION (#4419: an
interpolation inside a command context holds a double quote, so the line re-opens a string
within its own span; the read is per command line, which is why a regex capture group with
no balancing paren on that line is not this row) and SCOPED_SKILL (#4965: a migration skill whose declared
`ends_when` predicate still passes, or is malformed — reported beside its own
`scoped_skill_context` denominators). "Advisory"
describes this script, not the class: MISSING_SCRIPT, INJECTION_PATTERN and
DEAD_SYSTEMD_UNIT each also have a hard gate in the suite.

The remaining rows measure the **prompt's skill index** instead of the skill file.
`DESCRIPTION` (P5) counts what the index cannot say: no description, or one longer
than the renderer clips. `BURIED_TRIGGER` (#4374) asks the question the first one
cannot — among the skills the index *does* render with a description, which of
their clipped lines show no `TRIGGER_WORDS` marker at all — over only those skills,
because a description cut to a name-only line was never read and its ordering is not
yet a routing defect. Both read their limits through
`app.prompt_builder._skills_index_settings()`, and the second takes its membership
from `_skills_index_lines()` rather than a length proxy, so the nightly cannot
disagree with the prompt about who is cut the moment `skills.index.budget_chars` or
`max_description_chars` is tuned; a lint with its own copy of either number is the
drift those two functions exist to prevent. Neither row gates the verdict.
`BURIED_TRIGGER` publishes the denominators the count cannot carry in
`buried_trigger_context` (`index_described`, `rendered_clipped`, `clause_free`,
`descriptions_on`) because a bare 0 there is ambiguous in four different ways.

Every count row carries a fourth column, "is this count trustworthy?", from
`CATEGORY_TRUST` in the script (#903), and this is the only paragraph on the page
that reports that column: `tests/test_skill_lint_report_categories.py` reads the table
and requires this sentence to name every category whose cell is not `yes`, and to
qualify none whose cell is. Two are marked `no` — DRIFT passes any ≤10-character
opener untested, STALE returns before its age check for every `status: active` skill —
so an all-zero run renders a qualified verdict naming them, never "✅ Clean". Four
carry `mostly`: DUPLICATE, whose trust cause has been **derived per run** from that
scan's own suppressed pairs since #2451, because the hand-named cause it used to carry
kept printing a pair after both members had left the scanned library; BURIED_TRIGGER,
whose membership and length are measured at the renderer's own clip while its trigger
arm is a word list over prose, never a parse of where the when-to-use clause sits;
LINE_CITE, whose 0 is a carry rather than a clean library, because the grandfathered
cites are interpolated from the ban's own table; and SCOPED_SKILL, whose denominator is
only the skills that declare an `ends_when` and is published per run as
`scoped_skill_context.declared`. The qualification lives in code because the report
is rewritten wholesale and a hand-written column did not survive one run, and
no skill name belongs in the trust table any more, for the same reason.

Beside the table, not in it, the report counts authorship (#774): live skills
whose `written_by.job` names an unattended writer, those marked `interactive`, and
those with no stamp — read off the front matter, so "which skills did a job
write?" no longer needs a walk over vault commit subjects. It is a measurement
rather than a category, so it never moves the verdict; the stamps come from the
writer skills' own write step, and files written before that step carry none.

Beside the table, never a row in it, the report carries a **SIZE** section
(#624): body lines and chars per live skill with front matter excluded, p50/p90/
max, the count over `MAX_BODY_LINES` (100), each skill's chars past the chat
injector's 6000-char cut and its largest `##`/`###` block, and — from the vault's
git history — the before/after embedded size of the five `SPILL_SAMPLE` skills.
Size is a cost only on the uncapped routes: the autonomy task prompt and the
worker prompt splice the whole file in, while the chat injector truncates. Each
route books what it embedded as a `skill.embedded` event on its session's event
log (`app/skill_embed.py`; routes `prefetch`, `prefetch_excerpt`,
`autonomy_task`, `worker_prompt`), so a report can say which route paid for what.
The 100-line cap is enforced on vault landings that touch the five
`SPILL_SAMPLE` skills, ruled on 2026-10-04 (#2158) over the two real over-cap
landings the log-only window #1985 shipped had caught: such a landing is
refused and reverted, and `vault_round.skill_body_findings` puts a `skill_body`
row (skill, measured body lines, the largest block to spill into) on the
`vault_land` ledger row — on the refusal and on the passing landing alike. The
switch is `vault_round.SKILL_BODY_ENFORCE`, on. The scope stops at the sample
because that is the settled ruling, dated 2026-10-08 (#2334), and not an open
question: SIZE stays advisory library-wide, the 100 that
`skill_lint.MAX_BODY_LINES` counts against is the `SPILL_SAMPLE` spill target and
not a ceiling on the library, and library-wide enforcement was ruled NO. Its gain
is unmeasurable on the traffic a library-wide refusal would prevent — the run that
would have had to pay for it measures 0 USD, 93% cache read and no compaction
event (#2272) — and the p90 a library ceiling would have been pinned to moves
faster than a gate can track: 352 body lines on the 2026-10-01 sweep, 330 on the
2026-10-07 re-run of the same corpus, so a ceiling from that number would refuse a
skill for where the pack happened to sit that morning, and `p50_lines` is the same
moving figure one percentile lower. Widening
enforcement past the sampled set is a fresh ruled item's decision, so until one
exists the constant does not move and the scan does not refuse. No count of the
library is transcribed on this page any more, dated or otherwise: the pair that
was here until 2026-10-07 had been measured on 2026-10-01, and a figure copied
like that stops being true the day it is written. What the ruling is made on is printed, not quoted: the `### SIZE` summary
line of `~/obsidian/autonomy/skill-lint-report.md` carries the live over-cap count
and the p50/p90/max body lines of every skill scanned, that line is rendered by
`scripts/skill_lint.py`'s `render_size` — which also prints the cap it counted
against in the same heading — and the report's own title names the instant it was
generated. So the pair is re-derivable by running `scripts/skill_lint.py` (advisory:
it exits 0 whatever it finds), and `tests/test_skill_embed.py` pins that this
paragraph keeps pointing at the sweep rather than at a number parked in prose. What that ceiling does NOT do is bound the two uncapped routes: the 100-line body count does not bound them, and the pair that proves it is measured, not hypothetical: over the `skill.embedded` rows in `~/lloyd-data/event_logs`, `nightly-reflection-knowledge-write` at 88 body lines embedded 25,856 chars into an autonomy task's prompt while `backlog-triage` at 107 body lines embedded 9,977 — 19 MORE lines for roughly a third of the cost, so no line count can order those two by what they cost a prompt, and a skill that passes the 100-line check is still embedded whole. `app/skill_embed.py` therefore carries `UNCAPPED_EMBED_SOFT_LIMIT`, a char count judged against those two routes only and recorded on the row as `over_soft_limit`, enforced nowhere: whether to cap or spill them is a separate ruling to be made on the traffic that key accumulates (#2272).

A spilled skill is a folder: the body keeps the procedure, every upper-case hard
rule and a `## Files in this skill` index whose lines name each sibling `.md` by
absolute path (`Read` and `vault_read` both take it) and say when to read it,
inside the first 6000 chars. The five `SPILL_SAMPLE` skills were spilled on
2026-09-24 (105,167 → 45,505 embedded chars, `eval/measurements/skill-spill-624-2026-09-24.md`;
`tests/test_skill_spill_624.py` pins headings, index lines and guardrails against
the pre-spill vault). The phantom-tool, injection and script-path checks read the
folder (`skill_folder_text`), so text moved into a sibling is still linted; the
vault writer's per-skill validators (`vault_round.reflection_archive_errors`,
`skill_timezone_errors`) and `tests/test_skill_tool_names.py` still read
`SKILL.md` only.

Beside the table, never a row in it, the report also counts **INCIDENT_REF**
(#5036): `#NNN`-shaped issue references and ISO dates in each served `SKILL.md`
body (front matter excluded — its `updated:` stamps are metadata), with library
totals, the ten largest skills and the ten most-referenced. History in a procedure
is prefill the model pays on every load and cannot act on; the writer skills now
carry a shape contract (procedure first, a pitfall as a rule plus one clause of
why, no issue numbers or dates, a wrong sentence fixed in place, depth in
`references/<topic>.md`; adapted from hermes-agent's background-review prompt,
MIT), and this count is how that contract is measured. Baseline on 2026-12-09:
2,048 references (773 issue numbers, 1,275 dates) in 140 of 212 served bodies;
`nightly-skills-management` alone is 106 K chars with 163.

The STALE section also carries **USE_STALE** (#5037), the staleness STALE's mtime
arm cannot measure: a skill with no load and no read in `USE_STALE_DAYS` (30) of
telemetry. A load is a `prefetch.skill_match` row with `landed: true` or a
`skill.embedded` row (every splicing route, autonomy and worker prompts included);
a read is a `skills_read` call; an offer alone is ranking, not use
(`app.skill_telemetry.skill_last_activity`). Two absences of evidence are not
staleness: a skill first committed to its skills repo under `USE_STALE_GRACE_DAYS`
ago (or undated) is in **grace**, and a skill an autonomy task file
(`autonomy/<id>-*.md`) names is **pinned**, because it is used when that task
fires. When the telemetry window reaches back less than the threshold, nothing is
called stale. Shape adapted from hermes-agent's skill curator (MIT); unlike
Hermes's curator it is **report-only** — nothing is archived or moved. First
reading, 2026-12-09: 105 stale, 97 used, 9 pinned, 1 in grace, of 212.

Advisory only — no automatic deletion or rewrites, and it exits 0 always so the
nightly pipeline does not fail on lint findings. Autonomy task #70 runs it
weekly.

## The automod vault route validates the loaders

The vault is a live shared tree with no worktree, and `prompt_builder` reads
SOUL.md and the skills straight from it, so a self-modification round touching
`skills/**` cannot be gated in isolation — an edit is live the moment it is
saved. `scripts/automod/vault_round.py` therefore validates, commits exactly
the named paths, and reverts on failure.

`skills/**` is one of three `VALIDATED_GLOBS` (`scripts/automod/vault_round.py:64`,
with `lloyd/**` and `autonomy/**`) — the paths that feed a prompt or the scheduler, where the
loaders are actually run against the change:

1. Every changed `.md` opening with `---` must parse to a mapping. A skill
   whose front matter broke is a skill nobody can find.
2. The system prompt must still build (`build_system_prompt()` returning ≥ 500
   chars), and **each touched skill must still load** — through
   `agent_mcp.skills.skill_load_defect` (def `agent_mcp/skills.py:330`, called
   at `scripts/automod/vault_round.py:189`), not `_load_skill`.

3. **The authoring contract** (2026-11-09, `skill_contract_findings`,
   `SKILL_CONTRACT_ENFORCE`): a touched skill must keep a description; a new or
   lengthened description must fit the index's clip (`max_description_chars`); and a
   new body, or one the landing grows, may not pass `SKILL_BODY_CHAR_CAP` (12,000
   chars, twice the chat injector's cut) — the refusal names the spill pattern below.
   Both rules judge growth against the vault's `HEAD`, so a fix to an old, long skill
   still lands. This is not #2334's library-wide line ceiling, which stays ruled NO:
   it counts characters, the measure that orders embed cost, and refuses only growth.

4. **Activation: the touched skill, and now its neighbours too.**
   `skill_activation_findings` (`SKILL_ACTIVATION_ENFORCE`, enforcing since #2148)
   scores the labelled cases of each skill the landing touched, candidate text against
   `HEAD` text, and reaches only the eight slugs carrying a `recall_floor` in
   `eval/skill_activation_cases.yaml` — eight of ~212 live skills. That is one skill at
   a time, which is a hole (#5015) because the injector keeps exactly two slots, a full
   body and an excerpt: a landing that **adds** a skill rewrites no covered file, so the
   gate answers "no activation eval for this skill" and cannot refuse, while the new
   competitor can still push a covered skill out of both slots. Since #5015 the same
   landing also produces one `kind: cross_inventory` row: `cross_inventory_findings`
   re-scores every covered slug's cases over the `HEAD` inventory and over the
   post-change one, through one memo keyed on (turn, inventory) so the corpus is swept
   once per side, and the row names the victim skill, the culprit slug, the case ids
   whose labelled positive stopped being injected, and recall before → after.
   `SKILL_ACTIVATION_CROSS_ENFORCE` is `False`, because a vault-round refusal reverts
   the whole batch and this arm has no logged history: it stays logged until its yield
   is measured over a window of real landings **with its denominator** —
   skill-adding/retiring landings, cross rows, would-refusals — where an empty window is
   reported as no verdict rather than as a clean 0%. Both activations answer only for the
   interactive injection leg; a worker job reads its `SKILL.md` by path and never asks
   the matcher, so a clean cross row is no evidence about a worker's prompt.

Scoped to the diff on purpose: a pre-existing broken file elsewhere in the
vault must not block every round — the same delta principle as pyflakes and tsc
in the code gate. A loader failure reverts the round's paths; success commits
exactly those paths on `main` and records a `vault_land` ledger event.

Quarantine used to make this gate refuse both ways the skills lifecycle retires
a skill: the validator asked `_load_skill` whether each touched skill loads,
and `None` is also what a *quarantined* skill returns, so setting
`status: archived`, or renaming a skill into `.archived/`, was reported as
damage and the whole batch reverted. Fixed 2026-09-19 (`d49f6fd`): the mover
into a dot-tree is recognised as a retirement, and the question asked is now
"is this skill damaged", which a quarantine is not (#777).

## The Skills page

`web/src/components/pages/SkillsPage.tsx`, backed by two GET routes in
`app/routers/skills.py`: `/api/skills` (list) and `/api/skill-content?name=`
(raw text).

**The list route is the walker's output, since #1294.** `get_skills` is
`iter_active_skills()` rendered — dot-skip, `_QUARANTINE_STATUSES`, first root
wins — and `/api/skill-content` resolves through the same `skill_roots()`, so the
page cannot offer a skill whose own content endpoint then 404s. It used to be the
odd one out: its own `iterdir()` over `skills.directories`, its own frontmatter
split instead of `agent_mcp.skills._parse_frontmatter`, no quarantine rule, and a
`metadata.hermes` / `metadata.openclaw` fallback for description and category (the
last live remnant of the old vocabulary). That fallback is what made the page *lie
in both directions at once*: a null-valued `metadata.openclaw:` — which is what most
of the migrated skills carry — is `None`, `None.get("category")` raised, and the
route's bare `except Exception: continue` reported the skill as nonexistent. Seven
live skills (`alfie-monitoring`, `backlog-triage`, `email-calendar-monitoring`,
`github-watch`, `python-library-pipeline`, `ralph-loop`, `workspace-audit`) were
invisible on the page while the five `status: archived` ones were listed. The
fallback is gone rather than null-guarded because no live skill's description or
category lives only under those keys — `tests/test_skills_single_walk.py::test_no_live_skill_needs_the_hermes_fallback_the_route_dropped`
re-measures that against the vault, and a missing category is now an empty field
instead of a deleted row.

`enabled: True` remains hardcoded, because it is not state: nothing can turn a skill
off except retiring it, and a retired skill is now absent from the response on every
surface rather than listed and refusing (#1292).

**The page is read-only (#1293).** It used to call three routes that were never
registered — `POST /api/skill-toggle`, `POST /api/skill-content` and
`POST /api/skills/refresh` — and since `fetch` resolves on a 404/405 and none of
those calls checked `ok`, the toggle flipped and stayed flipped and Save closed
the editor as if SKILL.md had been written. The toggle, the editor and the three
client calls are gone; Refresh re-runs the `GET /api/skills` loader; a skill is
edited in the vault. `tests/test_api_contracts.py` now matches every
`${API_BASE}/…` path in `web/src/api.ts` against the app's registered routes, so
a client call to a route that does not exist fails the suite.

`app/routers/mc_ui.py::_summarize_skills` counts the Mission Control tab summary
through `iter_active_skills()` — the tab is a walker consumer too, where it used to run
its own `iterdir()` and count the retired-in-place skills as live (its own
docstring still records that pass: 194 beside the 189 the prompt advertised).
It is still a count only; a walk that fails surfaces as a failure, never as a
zero the dashboard presents as fact.

## What maintains the library

`nightly-skills-management` (autonomy task #83, daily) mines session
transcripts for procedural knowledge and creates or updates skills;
[[autonomy-jobs]] is the long version, under trace2skill. Its authoring rules, added
2026-09-04, are the direct descendants of the phantom-tool sweep: validate
every tool name against the live aggregator, never restate a tool's parameter
contract, and discard pre-2026-09-04 tool-failure candidates from the era when
no tool set `isError`.

## Review log

- 2026-12-19 — **stale.** The mechanisms all still run and the config state is exactly as
  described (`skills.index.descriptions: true`, budget 12,000, clip 100, `chat_scope` absent
  = `all`, `embed_fusion` on at weight 2 / k 16 / 200 ms, `search_embed_rerank: true`,
  `pseudo_queries.enabled` and `harness.skill_dispatch.enabled` both absent, three
  `DISPATCH_RULES`, six `PHANTOM_EXEMPT` names, eight `recall_floor` slugs, tasks #70 weekly
  and #83 daily), so the drift is in the citations and in one count. Ten drifted `file:line`
  refs are re-pointed in place and two bare ones are de-numbered: the `include_skills_index`
  caller (5512 sat on an unrelated comment, and no `include_skills_index` appears in
  `app/autonomy.py` at all),
  `_parse_task_file`'s `fallback_fields`, `run_task`'s definition, the `skillDeliver` renderer
  in `app/harness/loop.py`, `DISPATCH_RULES`, the read-only annotation set, the aggregator's
  `MODULES` splice, `gate.py`'s `_run_suite` isolated-`$HOME` call and `worktree.py`'s
  `ensure_round_home`. The quarantine-vocabulary pointer is re-worded rather than re-numbered:
  the bare span there resolves against `agent_mcp/skills.py`, whose line 248 is `skill_roots`,
  so the sentence now says that plainly and names `app/prompt_builder.py` for the import
  without a number. The `AGENT_MENTION_EXEMPT` bound lost its range for the same reason: the
  span pointed at the sibling-fold machinery, not at the bound, and the bound is already named
  by its test. One caution for the next pass here: the corpus of unnamed anchors that
  `tests/test_architecture_coverage_doc_claims.py` caps sat at exactly its
  `NAMED_SYMBOL_UNNAMED_CEILING` at this head, and that same file pins each doc's
  continuation pair, so a correction that merely ADDS a numbered pointer — or deletes one —
  reddens calls for reasons nothing in the diff explains. A new pointer needs the construct
  named beside it, and a re-point should replace an existing numbered cite in place. The count that went wrong is the lint table's: `render_report`
  now holds fifteen rows, and the four this page omitted (LINE_CITE, LINE_CITE_STALE,
  BAD_INTERPOLATION, SCOPED_SKILL) all arrived inside the last 30 days of `skill_lint` commits
  — the second time that hand-carried number has drifted, which is #5320.

- 2026-12-19 — **#5320: the category table's size stopped being transcribed.** The
  *skill_lint* section opened "Eleven rows: nine over the skill file" and enumerated
  eleven categories by hand, while `render_report`'s `rows` list held 15: LINE_CITE and
  LINE_CITE_STALE (#4875/#4718, `cf06a3163` 2026-11-29), BAD_INTERPOLATION (#4419,
  `11e1d4696` 2026-11-25) and SCOPED_SKILL (#4965, `b7300cb0a` 2026-12-07) had each
  arrived since the 2026-10-20 pass corrected "Nine categories" upward, and this page
  named none of them. A stale enumeration is a wrong answer, not a missing one: someone
  asking "is a line-number cite test-gated?" consults the list, finds no LINE_CITE, and
  concludes yes, when the ban is a vault-land refusal — `skill_line_cite_errors` in
  `scripts/automod/vault_round.py`, wired into the validated-bucket error chain. The
  page already had the mechanism for this: `tests/test_skill_embed.py` pins the SIZE
  paragraph to `render_size`'s output rather than to a figure in prose, which is why no
  library count is quoted here — and that sibling was never written for the category
  list. It is now. `tests/test_skill_lint_report_categories.py` reads the `rows` list out
  of `scripts/skill_lint.py` (AST for the list, module constants for the names it
  borrows), requires the section to name every published category and no other, checks
  that any row figure left on the page equals the live length and that no spelled-out
  count of the table survives, takes the skill-index pair from
  `DESCRIPTION_CATEGORY`/`BURIED_TRIGGER_CATEGORY` so a subset figure cannot contradict
  the total, and grades the trust paragraph against `CATEGORY_TRUST` so it names exactly
  the cells that are not `yes` — DRIFT and STALE at `no`; DUPLICATE, BURIED_TRIGGER,
  LINE_CITE and SCOPED_SKILL at `mostly` — which is also why the trust column is now
  reported in one paragraph instead of two. Measured at this round's base, not
  transcribed from the item.

- 2026-11-20 — **#4374: the sweep gained the one arm that reads inside the clip.** This
  page enumerated nine categories and stopped; `DESCRIPTION` (P5) had been a tenth row
  all along and still only asked *how long* a description is. A description whose
  when-to-use clause sits past the clip therefore had no instrument: `check_description_drift`
  passes any ≤10-character opener, so it flagged 0 of the rendered-clipped set, and moving a
  trigger from character 1780 to character 20 changed no count anywhere. The new
  `BURIED_TRIGGER` row fires on the conjunction of three arms — the renderer granted the
  skill a description line, the folded description exceeds `max_description_chars`, and no
  `TRIGGER_WORDS` word appears inside the first `max_description_chars` characters. Measured
  2026-11-20 from the main checkout: **20 firing of 69 rendered-clipped, and 19 of those 20
  carry no `TRIGGER_WORDS` word anywhere** — exactly one is a pure reorder away and the rest
  need a clause authored, which is #4373's blocked case, so the row is never read as "should be
  0". The denominator is granted by `_skill_rank_counts()`'s daily rank table, so membership
  moves day to day and a round's worktree, which has no rank file of its own, reads a different
  cut (the same code answered 22 of 62 there the same afternoon); the instrument is
  `buried_trigger_context`'s denominators, not any count quoted here. Two properties the row
  depends on are pinned by `tests/test_skill_lint_clip_ordering.py`: membership comes from
  `_skills_index_lines()` and not from a length proxy, because `DESCRIPTION` counted **191**
  clipped rows that day against **69** rendered lines — a length-only arm convicts about three
  times the population the model half-sees, and every extra row is name-only, its text never
  shown; and the cap is never
  re-declared locally, because a second copy of the number is how the nightly and the prompt
  start disagreeing about who is cut. The count publishes its own denominators in
  `buried_trigger_context` — `index_described`, `rendered_clipped`, `clause_free`,
  `descriptions_on` — because a bare 0 here is ambiguous four ways at once, and the same node
  pair proves non-vacuity (the same description, trigger moved from 172 to 0, count 1 then 0).
  Corrected: "Nine categories" → eleven rows, and the two index rows are now described where
  the trust column is, since one of them is `mostly` and the page's trust paragraph had never
  mentioned it.
- 2026-11-19 — **stale.** Four claims the 2026-11-09 work invalidated under its own nose, plus 18 drifted `file:line` refs. *The index's cost:* this page said the quarantine alias "pays the walker's real front-matter parse for every skill on every prompt build" while a line above it said front matter is parsed once per file version — `_frontmatter_of` (`agent_mcp/skills.py:201`, mtime+size) settles it in the cache's favour. *Where skills live:* it still called `SKILLS_DIRS` "the pair the code ships" and the index walk "both canonical roots" two sections after recording that 2026-11-09 deleted the second built-in root; the walker answers **one** root here. *The MCP tool:* `skills_search` was described as "ranked over name, description, tags and body", the exact promise #4028 deleted from the tool description because `require_metadata_hit` makes a body-only match unreachable — and `skills.search_embed_rerank: true` has re-ordered its results by the same cosine since 2026-11-10 (hit@1 0.481 → 0.722, `eval/measurements/skills-search-embed-2026-11-10.md`), which this page did not mention at all. *The front matter table* credited the scorer with reading `category`; `_skill_token_sets` builds four sets and category is not one of them. Pseudo-queries re-worded: the generator, the path and the eval exist and only `skills.pseudo_queries.enabled` is absent. Filed #4362 (the hard phantom-tool gate walks a hardcoded root pair that is empty under a round's isolated `$HOME`, so it `pytest.skip`s instead of checking — the fence the page calls "the hard one" and "in every round's `tests` rung" is vacuous on a gate run), #4363 (the two exemption sets are unreconciled literals, bounded by nothing, one member already archived; prior art #1522 closed on measuring them equal rather than wiring the check), #4364 (`prompt_builder.SKILLS_DIRS` is a dead alias bound to `None`, shadowing the walker's real name).

- 2026-11-09 — **architecture and code review of discovery and retrieval.** Findings and what landed: (1) the index's usage rank scanned every event log inline in the synchronous prompt build — 13.2 s on the event loop once per UTC day per process — now a background refresh with a persisted rank, and the scan skips stale files and unrelated lines (~2 s); (2) the rank counted worker traffic (97% of offers), so descriptions went to task-bound skills — it now counts chat sessions; (3) `skills.index.chat_scope: discoverable` drops the 53 task-bound skills from chat prompts behind one `skills_search` line — measured and kept off (`scoped` changed nothing, `no_index` lost the right skill on 3 of 51 turns; `eval/measurements/skills-index-scope-2026-11-09.md`); (4) chat turns re-order lexical offers by an embedding cosine (hit@1 0.510 → 0.686, `eval/measurements/skill-embed-fusion-2026-11-09.md`); (5) vault landings enforce a growth-only authoring contract (description present and within the index clip, body under 12,000 chars); (6) `find_active_skill` closes a `../` traversal in `skills_read`, `/api/skill-content` and the autonomy loader and brings quarantine to autonomy, one loaded-skill cache serves prefetch and `skills_search`, front matter is parsed once per file version, the never-existing `~/lloyd/skills` root is gone, and plan mode pins its playbook instead of steering the scorer with synthetic tokens.

- 2026-10-20 — **drift pass.** Library counts (194/189/193) and the named five `status: archived` skills are **removed rather than re-transcribed**, per this page's own 2026-10-07 ruling that no library count is quoted here; the archived set and the advertised count are grep/`GET /api/skills` re-derivations and had drifted (measured 2026-10-20: 210 live dirs, 201 advertised, 9 `status: archived`). *The index* was the biggest stale section: `skills.index.descriptions` has been **on** since 2026-09-25 (P5 desc_push eval), so the index renders a header + one line per skill with usage-rank-granted, 12,000-char-budget descriptions inside the `<available_skills>` wrap — no longer the "names only, 189 / 4,028 chars" line. `_is_quarantined_skill` is now an **alias** of the walker's `is_quarantined_skill_file` and the ImportError fallback with its hardcoded quarantine set this doc still described has been **deliberately deleted** (a test now asserts `prompt_builder` holds no second list); the check pays the real front-matter parse per skill per build, killing the "2,000-char head read" sentence. `skill_lint` reports **nine** categories (MISSING_SCRIPT, INJECTION_PATTERN #677, DEAD_SYSTEMD_UNIT #1580 added) and DUPLICATE's trust cell derives per run (#2451). The Mission Control tab counts through the walker, not around it. ~20 drifted `file:line` refs re-pointed (`autonomy.py` grew ~3× since the last pass: e.g. `:1651→:4635`, `:1838→:4937`); the "no skill" resolution, `_load_skill_content:2818`, `_parse_frontmatter:96`, `_load_skills_index:1258`, `log_prompt_size:73`, thresholds/weights, the seven phantom-tool exemptions, the config-key-absent dispatch state and tasks #70/#83's schedules all re-verified true. Filed #3074 (`_load_skill_content`'s comment promises a slug fall-through its `return None` does not take).

- 2026-09-21 — **one walker.** #1294: the five independent `iterdir()`s over the skill directories (prompt index, MCP discovery, `/api/skills`, the Mission Control tab count, `skill_lint`) collapsed onto `agent_mcp.skills.iter_active_skills`, which owns dot-skip + `_QUARANTINE_STATUSES` + first-root-wins, and `SKILLS_DIRS` now absorbs `config.yaml skills.directories` so the config key steers every surface instead of two. Rewrote *Where skills live*, *The Skills page* and *skill_lint* above; the "three separate definitions" paragraph and the route's "reports the on-disk count (194)" claim are gone with the code they described. Measured over the live vault after the change: prompt index, route, tab count and `skill_lint`'s total all 189, 54 rows carrying an empty `category` rather than vanishing. The route's `metadata.hermes`/`metadata.openclaw` fallback was deleted, not null-guarded, and a live-vault test pins why. Counts and line references had drifted wholesale: 194 skills on disk / 189 advertised, not "191 active", and five live-directory skills do carry `status: archived`, so quarantine is not the unused lever this doc claimed. Refreshed ~25 drifted `file:line` refs (`prompt_builder`, `prefetch`, `agent_mcp/skills`, `autonomy`, `vault_round`, `config.yaml`), corrected the DUPLICATE lint threshold to its two-threshold form, and rewrote the vault-route loader clause — `skill_load_defect` replaced the `_load_skill`-is-None check on 2026-09-19, which is what had made retirement unlandable (#777). Filed #1292 (`/api/skills` ignores quarantine and re-parses front matter itself), #1293 (three SkillsPage POSTs hit unregistered routes), #1294 (five independent walks over the skill dirs, only two apply quarantine); appended a re-verification to #750 (deliverer installed on one route only).
