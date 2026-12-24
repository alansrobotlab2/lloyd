---
segment: architecture
tags: [architecture, lloyd, index]
type: reference
status: implemented
date: 2026-12-15
---

# Lloyd — architecture index

Lloyd is a fully local AI agent: an in-process agent loop ([[harness]])
against a local vLLM engine ([[vllm]]), every tool behind one MCP
aggregator ([[tools]]), a FastAPI + SSE backend with a React front end
([[mission-control]]), an Obsidian vault for memory and skills, and a worker
pool that does everything unasked ([[workers]]) — including rewriting its own
code behind a gate and a rollback watchdog ([[automod]]).

One doc per area. `status: implemented` docs describe what runs; a doc that
turns out to describe something gone or never built is deleted from the tree
rather than left to mislead — no `architecture/.archive/` directory is present in
this checkout (the name survives only as a `.gitignore` pattern, and every copy
ever tracked there has been deleted), so a retired doc is recoverable from git
history alone, the way the Retired section below and [[arch-review]] both do it.
Every
tracked doc here carries `status: implemented` — the only accepted value — and
at least one date key, `date`, `updated` or `timestamp` (whichever the doc
already uses; arch-review refreshes that one).
`tests/test_architecture_doc_frontmatter.py` walks the tracked docs for both.

## Runtime

| Doc | Covers |
|---|---|
| [[infrastructure]] | host, GPUs, supervisord programs, systemd units, ports, remote access |
| [[vllm]] | the primary engine end to end: the served config, the GPU and its power clamp, FP8 KV, YaRN (built, off), the tuning knobs, the benchmarks |
| [[djev]] | GPU 2's structured-decision engine: serving, the wire protocol, the client and its trust flags and tools, the schema registry, the shadow seams, the eval arm, the calibration that says rank with it and do not gate on it |

## The agent

| Doc | Covers |
|---|---|
| [[harness]] | `run_query`: events, the position-0 rule, preserved thinking, tool pool, summaries, thinking trace, finalizer, subagents |
| [[context-window]] | the layers that fit a session to the model's window: microcompaction, the persisted summary, LLM summarisation, truncate — one token meter and the code that reads it, the manual `/compact`, and the prefix-cache misses each fold costs |
| [[authority-surfaces]] | every guard in a single list, in the order an action meets it: the Bash denies, protected trees and the write deny-set, the tool sandbox, unattended tool bans, grants, egress, the browser guard, RPC policy, the desktop lease, and where one rule is spelled twice |
| [[guard-coverage]] | the union of what no guard on this box sees, each with the mechanism and the command that proves it: interactive turns, the tool-result and model/provider channels, the injection probe's own limits, hook-only labels, nested RPC, and the mode typo that let a silently-off guard read as a clean window |
| [[threat-model]] | the seams an instruction that did not come from Alan crosses, each stated as a capability and mapped to the module that decides it, with the threats nothing controls published as an open set — and a retrospective scoring the model against this box's own written-up incidents, whose raw coverage is reported beside the number that survives the predate test |
| [[tools]] | the lloyd-mcp aggregator: routes and credential, the dispatch path in order, tool properties and what each decides, every tool with its properties |
| [[desktop]] | desktop computer use: `desktop_capture`/`desktop_act` over Alan's real Hyprland desktop, the lease only a human grants from the Desktop tab, chat sessions only, screenshots as refs never base64 |
| [[assistant]] | what Lloyd does for Alan: `app.delivery` (desk/phone/note by presence), reminders and event triggers, errands that park on a human blocker and resume, the commitments/people store, recurring topic watches with an expiry, and the errand bench and reply feedback that measure it |
| [[editing-safeguards]] | read-before-edit gates, edit diagnostics and blast radius, the change and effect ledgers, the code graph |
| [[data-home]] | runtime data outside the code tree since the 09-22 deletion: `~/lloyd-data`, the `DATA_ROOT` resolver and who gets which root, the delete guard, hourly read-only snapshots, the data tripwire, restore |
| [[vault-protection]] | the 09-10/09-12 vault wipes and the layers after them: the bench/eval tool sandbox, trial recording, the wholesale-delete check, the guardian's vault tripwire and sync gate, 15-minute snapshots |
| [[inner-voice]] | deterministic turn guards on every turn, plus an opt-in terminal review and the loop that measures it |
| [[subliminal]] | pre-call context retrieval: skills, facts, vault docs, sessions, backlog |
| [[qmd]] | the vault search engine: Lloyd's fork, the daemon, index, config and models, its REST API, maintenance, eval pins |
| [[retrieval]] | vault recall's document leg: qmd fusion (OR keyword leg, Qwen3 vectors), djev ranking, the gold set, every measured change |
| [[ambient-context-injection]] | how background producers surface context into the active chat |
| [[skills]] | on-demand SKILL.md procedures from the vault |
| [[voice]] | the whole voice-to-voice round trip: LiveKit transport, wake word, ASR, speaker id, the cloned TTS voice and its client-side shaping |

## Memory and knowledge

| Doc | Covers |
|---|---|
| [[memory]] | the memory verbs and the fact-improvement loop |
| [[knowledge-graph]] | markdown facts plus the one SQLite edge/alias/entity store behind `app.kg_store` |
| [[research-pipeline]] | the topic registry (`research.db`): its states, its producers, and why retries live there rather than in the work queue |

## Unattended work

| Doc | Covers |
|---|---|
| [[workers]] | one SQLite queue, N asyncio workers in the backend, every source |
| [[workers-jobs]] | one entry per worker source: what wakes it, what it writes, and what it is actually doing |
| [[background-runs]] | every background run is recorded; Inner Voice observation is opt-in; the Background tab |
| [[autonomy]] | the scheduled-task mechanism: its due-gates, failure backoff, the deadline anchor, run records, fleet health |
| [[autonomy-jobs]] | what each scheduled job is *for* — the reflection chain, trace2skill, the graph chain, vault hygiene, inbound signal |
| [[automod]] | self-modification: worktree, the gate ladder, review rung, promoter, guardian rollback, triage/implement, clustering, group triage |
| [[testing]] | the test suite: synthetic vs live-data tests and the rule for the second, when a live check is retired rather than skipped, the gate's floors and why the skip cap is not the thing to raise, marks the gate deselects, parallel isolation |
| [[measurement]] | the eval and bench surface: each arm and what it scores, the repo root versus `$LLOYD_DATA/eval/baselines/`, the bench task corpus, and the one arm that stands between a round and landing |
| [[backlog]] | the markdown kanban at `~/obsidian/backlog/` and its tools |
| [[arch-review]] | the pass that keeps these docs honest: a picklist of docs and functional groups, one session each, the doc edits itself |

## Front end

| Doc | Covers |
|---|---|
| [[mission-control]] | the tabs and the lists that must agree on them, the dashboard endpoint, sessions and titles, the agent's view of the UI, the browser SSRF guard |
| [[browser-side-panel]] | the Chrome side panel: one Lloyd session per tab and page, created only by "Check it out, Lloyd", the URL rule behind "same page", the loopback call that needs no client cert, and why the built output in git will not load on its own |

## GPU allocation

Five cards, not three, since 2026-10-07. The owner of the card-by-card map —
every program on each card, its VRAM, and the `CUDA_DEVICE_ORDER` trap — is
[[infrastructure]] § GPUs, and the per-card power clamp with the PCI bus id
each index is lives in [[vllm]] §2. This table is the glance map.

| GPU | Hardware | Serves |
|---|---|---|
| 0 | RTX 3090 24 GB | desktop compositor, the LiveKit voice worker, qmd: the daemon (`agent-qmd-daemon`, :8181) and the watcher's embeds, since 2026-12-08 |
| 1 | RTX PRO 6000 96 GB | primary LLM (vLLM) |
| 2 | RTX 3090 24 GB | `agent-djev` (DiffusionGemma on vLLM) |
| 3 | RTX 3090 24 GB | the TTS the voice path actually uses (`agent-tts-omni`, :8093) since 2026-10-09 |
| 4 | RTX 3090 24 GB | the secondary LLM, Muse Glimmer 1.5 30B on vLLM since 2026-12-20 (Qwen4-35B-A3B from 12-08) (`agent-llm-secondary`, :8091), on standby |

## Retired (in git history alone)

`agents`, `background-monitoring`, `evaluation-engine`, `exploration-engine`,
`harness-comparison`, `improvement-planner`, `intelligence-pipeline`,
`nightly-vault-maintenance`, `staged-pipeline`, `usage-tracking`,
`verification-system` — the OpenClaw-era agent roster and gateway, a daemon
that no longer exists, and five 2026-03 plans (#177–#183) whose ideas landed
later as [[automod]], [[workers]] and the research pipeline.

None of those eleven is readable in this checkout: `b94be171` deleted the files
from this directory and left no tracked copy behind anywhere, so what survives of
each is that commit's parent —
`git show b94be171^:architecture/<slug>.md`.

Six docs retired on 2026-09-11 were folds rather than obsolescence, described
below by the destination they were folded into, and the distinction is worth
keeping: nothing in any of them was wrong, it was in the wrong place.
The command above recovers five of those six, but not `engines` — `b94be171`
*created* that doc, so its text sits one step further along, at a commit
[[arch-review]] names and this page's rule about where retired copies live forbids
it from naming. For the four folded docs below — `groundskeeper`,
`morning-briefing`, `nightly-reflection` and `nightly-skills-management` — the
printed `git show b94be171^:architecture/<slug>.md` command returns the
pre-consolidation draft, not the final consolidated text. The measured draft/final
line counts are `groundskeeper`
130/337, `morning-briefing` 98/288, `nightly-reflection` 92/248 and
`nightly-skills-management` 115/348; [[arch-review]] names the other recovery
command for the final copies.

`gpu-power-limit-persist` went into [[vllm]] §2 — the power clamp only ever
mattered because of what runs on that card, and keeping the two apart meant
reading both to understand either.

`engines` went into [[infrastructure]] § Model slots and [[harness]] § Which
engine a turn reaches. It had become mostly a summary of its neighbours: the
GPU and program tables were already in [[infrastructure]], every "what keeps
the primary fast" bullet was already in [[vllm]], and `startsecs=900` was in
all three. What was genuinely its own — the slot-is-an-endpoint distinction
and the identity checks — belongs beside the programs, and the
model-resolution rules belong beside the loop that resolves them.

`groundskeeper`, `morning-briefing`, `nightly-reflection` and
`nightly-skills-management` went into [[autonomy-jobs]]. They were four docs
about a handful of the fleet's scheduled jobs, which left most of it with no
description anywhere — over-documenting a quarter of the fleet and ignoring the
rest. One doc per *job family* replaces them, and [[autonomy]] keeps the
mechanism.

`recall-research-2026-09-24` was the fourth kind: neither obsolete nor folded
but in the wrong register. The 2026-09-24 recall research pass reviewed the
whole recall stack against the frontier on that day — the map as measured, what
the literature says, the proposals filed from it, what was not proposed and why
— and `4a6cdd54` (2026-09-27) took it out of `architecture/` because a research
pass describes a day's reading, not the running system this directory
documents. Nothing in it was lost by the move: the sixteen proposals are
#1480–#1495 on the board, and the measurements it made are recorded where they
belong, in [[retrieval]] and [[subliminal]]. Like the names above it is gone from
the tree, and its text is recoverable from git history alone, at
`git show 4a6cdd54^:architecture/recall-research-2026-09-24.md`.

## Review log

- **2026-09-14 — `stale`.** The counts had rotted in the three days since the
  curation: the fleet is 33 tasks, not 32, and the gate ladder is ten rungs, not
  nine (`prompt_surface` joined on 2026-09-12). Both numbers now come from their
  owners — the Covers rows say "each scheduled job" and "the gate ladder" and
  name no integer, because a hand-typed count here is a third definition of a
  set `GET /api/autonomy/tasks` and `gate.py`'s ladder list already own. The
  22-document list, the `.archive/` claims (gitignored, untracked, 11 retired +
  6 absorbed) and the GPU allocation table all still check out; the two rosters
  this page advertises are short by one member each — filed as #919 (rung
  ladder, in `automod.md`), #1015 (`board-steward`, in `workers-jobs.md`) and
  #1102 (#86, in `autonomy-jobs.md`). Nothing checks this page's own listing
  against the directory it describes, and six sibling docs carry no `status:`
  the convention recognises — #1103, #1104.
- **2026-10-14 — `stale`.** The GPU allocation table described a different
  machine: three rows when `2e08e6d3` (2026-10-07) took the box to five cards,
  GPU 2 credited to the llama.cpp secondary although `agent-djev.conf` has held
  that card since 2026-09-20 with `agent-llm-secondary.conf` at
  `autostart=false`, and no row at all for the card a spoken reply is
  synthesised on (`agent-tts-omni`, `:8093`, since 2026-10-09). It disagreed
  with this page's own [[djev]] row, which says GPU 2 is djev's. Three counts
  the page had hand-typed went the same way and are now stated by their owners
  with no integer: "three shadow seams" (`SEAMS` in `app/djev_shadow.py` has
  four, and [[djev]] says four), "the five due-gates" (`_is_task_due` walks a
  longer refusal list, and [[autonomy-jobs]] names no count), and
  "~8,700-test suite": the integer this page hand-typed for the suite on 2026-10-14. This
  pass retires it, and no figure of the suite is restated here. The page that measured
  the suite is [[testing]], and the number is its to hold. The agent table also
  carried [[desktop]] in two rows with two different Covers cells; the second
  is gone and its "from the Desktop tab" detail folded into the survivor. The
  36-doc link parity, the eleven retired names, `b94be171` and the `git show`
  recovery command all still check out. Filed #2697 (the five-card inventory
  [[infrastructure]] never learned about), #2698 (four prose copies of the
  tenant map, three of them behind), #2699 (the seam roster has one owner and
  two prose restatements), #2700 (the no-owned-count guard matches digits, so
  "five due-gates" was never visible to it) and #2701 (the parity check is
  set-based and cannot see a doc listed twice).
- **2026-11-15 — `stale`.** One number in the page disagreed with the page: the
  Retired section opened "Three retirements on 2026-09-11 were folds" and then
  named six docs — `gpu-power-limit-persist`, `engines`, `groundskeeper`,
  `morning-briefing`, `nightly-reflection`, `nightly-skills-management`, all
  deleted that day across `412a8012` and `f80c9d00` — against this page's own
  2026-09-14 entry, which already calls them "6 absorbed". Six is the true
  count and the sentence now says six; the three paragraphs under it are
  destinations, not retirements, and now say so. Nothing else moved: the 35
  sibling docs each head exactly one table row and no wikilink dangles
  (`test_architecture_doc_frontmatter.py` 10 passed,
  `test_architecture_index_parity.py` 19 passed), the five-card glance table
  still agrees with `agent-services/supervisor/conf.d`, with
  `[[infrastructure]]` §GPUs and with the box
  (`test_infrastructure_gpu_inventory.py` 22 passed — `agent-decider`'s
  2026-11-11 removal and qmd's 2026-11-10 move to GPU 4 were both reflected; qmd went back to GPU 0 on 2026-12-08), the
  conventions hold (`app/harness/loop.py::run_query`, `app/kg_store.py`,
  `research.db`, `GET /api/dashboard`, `/compact`, the desktop tools'
  non-chat refusal in `call_tool` at `agent_mcp/main.py:553`), and
  `b94be171^` and `4a6cdd54^` still answer for the retired names. Filed #4141
  (`config.yaml` records djev as answering "three production seams in shadow"
  while `djev_shadow.SEAMS` holds four, and the same file's `shadow:` block
  sizes itself off those four),
  #4142 (`.gitignore:188-192` still prescribed moving a retired doc into the
  gitignored retired-doc home that had not existed since `f80c9d00` — the one
  retirement route that defeated this page's "recoverable from git history
  alone", ended by commit `d20b6b06`) and #4143 (the parity rail's presence
  check reads whole-file wikilinks, so a doc can lose its row and stay green).
- **2026-12-15 — `current`.** Nothing on the page had rotted. The three rails that
  own its conventions pass together (`test_architecture_doc_frontmatter.py`,
  `test_architecture_index_parity.py`, `test_infrastructure_gpu_inventory.py`: 64
  passed at `f85fec77b13f`), and the set they walk is the one the tables list — 37
  tracked docs, each sibling heading exactly one row, every one carrying
  `status: implemented` and a date key. The glance table still matches the tree and
  the box: `agent-qmd-daemon` on GPU 0 at `:8181` with `agent-qmd-watcher` beside it
  since `51dd381fd` (2026-12-08), `agent-tts-omni` at `:8093` on the card its UUID
  resolves to, `agent-djev` pinned to GPU 2 by `start-djev.sh` alone, and
  `agent-llm-secondary` at `:8091` on GPU 4 under `secondary_standby: true` with
  `secondary_enabled: false`, put there by `423341df2` (2026-12-08) — no
  GPU-relevant commit has landed since. The conventions it advertises are real:
  `run_query` in `app/harness/loop.py`, `/compact` in `app/routers/messages.py`,
  `app/kg_store.py`, `research.db` under `DATA_ROOT`, `GET /api/dashboard`,
  `app/delivery.py`, React under `web/`, SSE on the desktop and browser streams, and
  the file/shell tools served by `agent_mcp`'s own `builtin_*` modules rather than
  around the aggregator. Both snapshot cadences hold at their units
  (`lloyd-vault-backup.timer` at `*:0/15`, `lloyd-data-snapshot.timer` hourly), and
  the retired roster still answers: `b94be171^` for its eleven, `4a6cdd54^` for
  `recall-research-2026-09-24`, and the sixteen proposals landing inside
  #1480–#1495. One gap closed: that command recovers five of the six folded docs but
  not `engines`, which `b94be171` wrote, so the fold paragraph now says so — and the
  route that would settle it properly cannot be printed on this page, filed as
  #5225.
