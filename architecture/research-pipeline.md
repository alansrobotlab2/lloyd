---
segment: architecture
tags: [architecture, lloyd, research]
type: reference
status: implemented
date: 2026-12-19
---

# The research registry

How a question Lloyd cannot answer becomes a note in the vault. The registry in
the middle is what this document is about — the store, its seven states, and the
two producers that fill it. The consumer at the bottom is a worker job and its
entry is in [[workers-jobs]]. Despite the shared name, the `autoresearch` source
is not part of this loop: it runs prompt-variant rounds and never opens this
registry — `workers/sources/deep_research.py` is the only job that claims a
topic.

```
  nightly task #65            a chat turn
  research-queue-generator      (human)
        │                          │
        └──── research_propose ────┘
                     │
                     ▼
        research.db — app/research_store.py
        queued → researching → written
                   │        └→ nothing_found | duplicate
                   │           archived (the legacy import)  rejected
   enqueue_if_due  │  next()
                   ▼
        workers.db ── deep-research source ── one session turn
                   │      KV-gated; deep-dive-research skill, deny list,
                   │      IV off, disk decides `written`  → [[workers-jobs]]
                   ▼
   knowledge/research/YYYY-MM-DD-slug.md  +  fact_add
                   │
                   └── finish() ──► research_list(since_days) feeds #65 tomorrow
```

---

## 1. What this replaced, and why the size was not the problem

The two halves used to be joined by a markdown checklist, retired on 2026-09-04
and archived in the vault by `d488e0a8`. By the time it was retired it held
**2,839 checked items of which 314 were unique**: a producer that no longer
exists had written the same 82 topics up to 390 times each, under fabricated
2024 and 2025 dates. The generator's skill said to read it *in full* every
night, which cost 1.02 million tokens a run and timed the task out until it
disabled itself on 2026-09-04. It is archived rather than deleted — it sits at
`~/obsidian/lloyd/research-queue-archive.md` behind an `Archived` header — and
`tests/test_research_doc_claims.py` pins both halves of staying retired:
neither skill still reads it, and no module under `workers/` holds the old path
as a live string. Several docstrings still recount what reading it cost, which
is why that check walks the AST and exempts them.

Bounding the file would have fixed that and left the real problems:

- **A checkbox cannot hold an outcome.** Researching, written, nothing found,
  duplicate, gave-up-after-two-tries — all of it had to be inferred from a
  tick that only ever meant "a turn ran".
- **There was no feedback edge.** The skill's instruction for a dead end was
  "log it", to a place that did not exist. So the same dead ends came back
  night after night.
- **A tick was not evidence.** The consumer, `domain-research`, ticked the box
  whether or not the turn produced anything. 90 of its 142 notes have the body
  `(no response)`, and every one of those topics was settled before the registry
  was reset (the `archived` paragraph below). The
  source was retired with this change on 2026-09-08 and is gone from both
  `config.yaml` and `SOURCE_REGISTRY`. Its 142 notes sat staged and untriaged
  under `pending-research/domain-research/` (`app/paths.py::
  VAULT_PENDING_RESEARCH_DIR`, under `DATA_ROOT`) for two weeks, and that pile
  was the only reason `app/routers/workers.py::_DEFAULT_DEST` still mapped
  `domain-research` to `knowledge`. The pile did not survive the 2026-09-22
  data wipe — it is in no `~/.lloyd-data-snapshots` either — so the entry and
  its frontend mirror are gone too (#1278); the topics themselves live on as
  rows in `research.db`, which is where their outcome was recorded anyway.
- **Four writers, whole-file read-modify-write, no lock.** The same shape that
  produced the 2026-08-22 knowledge-graph wipe.

The 314 unique topics were imported as `archived` rows. They were the dedup
corpus and nothing else: `archived` never counts toward a daily budget and
never appears in `recent()`. **That corpus is in the registry that runs today,
and `stats()` says so as a number: `archived: 314` (522 rows total, measured
2026-11-19; 474 at the 2026-11-02 re-tense; 606 on 2026-12-19, `archived` unchanged
at 314).** It
reported `archived: 314` on 2026-09-20; the store measured on 2026-10-20 held
117 rows whose ids ran 1..117 — a restarted `AUTOINCREMENT` sequence, so the
file the 2026-09-22 data-home move carried across was replaced by an empty one
within a day (first live proposal 2026-09-23). For the four weeks between those
readings the payload said nothing either way: `by_status` was a bare `GROUP BY`,
so a status with no rows emitted no key at all and an emptied corpus was
indistinguishable from a never-imported one. #3085 ended both halves of that
silence — `stats()` always names the corpus count, zero included
(`DEDUP_CORPUS_STATUS`), and `import_legacy` with `dry_run=True` measures
`existing` against the rows in the store instead of printing its initialiser.
The two zero readings above are now the record of an absence that has been
closed, not a current state: the import ran again against the archive named
above, `import_legacy` is idempotent against it, and the second run measured
every one of the 314 as already `existing`. Nothing deletes `topics` rows. That
import is an operator's act rather than a round's — it writes production
`research.db`, which is outside this repo — and this section names no item as
the one that ran it: the payload halves above shipped, the items behind them are
closed, and a closed item cannot be the owner of an act that already happened,
which is the rot that made this paragraph untrustworthy once. It quotes no date
either, because the date it carried bounded a ruling whose condition the restored
count can never satisfy again. What the restored corpus changes for a reader is
the other half of #3046: `similar()` scores `archived` rows, since its `SELECT`
carries no status filter, so a retired checklist topic has its legacy side to
match against now instead of being proposed and re-researched.

---

## 2. The registry

`app/research_store.py` owns `~/lloyd-data/research.db`. **Nothing else opens it.**

It follows `workers/queue.py` rather than `app/kg_store.py` — a short-lived
connection per call under one lock — because two processes write it: the
backend's worker and the aggregator's MCP tools. That is exactly the situation
`workers.db` already solves, and cross-process safety comes from the SQL, not
from the lock, which only one process holds.

| state | meaning |
|---|---|
| `queued` | proposed, waiting. `not_before` may hold it back after a failure |
| `researching` | a worker has it. `reclaim_stale` returns what a crashed turn left stuck here, swept at twice the source's `max_duration_seconds` |
| `written` | a note exists on disk, verified by `finish` itself: `_require_real_note` refuses any `artifact_path` that is not a file holding at least `MIN_NOTE_BYTES` (400) bytes, raising `ValueError` before the `UPDATE` so the row stays `researching` and `reclaim_stale` can retry it. The worker's `deep_research._note_is_real` applies the same bar and is now belt-and-braces (#1276). The bytes that clear it are copied to the snapshot store in the same moment, so the claim outlives the vault's working tree (#4272, below) |
| `nothing_found` | searched, found nothing — a real answer, and the one that stops it coming back |
| `duplicate` | the vault already covers it; names what does |
| `archived` | imported from the retired checklist; dedup corpus only — the 314 restored rows (§1) |
| `rejected` | should not have been proposed |

Two statements carry the concurrency, and both were written the naive way
first:

- **`propose` is one `INSERT ... ON CONFLICT(key) DO NOTHING RETURNING id`.**
  `WorkQueue.enqueue` still does SELECT-then-INSERT, and across processes both
  sides can see "not there"; the loser takes an `IntegrityError`, which inside
  the nightly generator is a tool error in a task that disables itself after
  three of them.
- **`claim` returns the row from the UPDATE's own `RETURNING`.** Updating and
  then re-reading cannot tell your claim from someone else's — the re-read
  sees `researching` either way. The two-process test caught that handing all
  thirty topics to both workers.

A third rule keeps a chat turn out of the same race. Of the five `research_*`
tools the aggregator advertises — `propose`, `next`, `complete`, `list`,
`stats` — only `research_next` reads the claimable queue, and it is
**peek-only**. Only the worker claims: a claim taken by a chat turn that then
wanders off leaves the topic `researching` until `reclaim_stale` sweeps it, for
no gain, since a human researching something by hand records it afterwards with
`research_complete` either way. `agent_mcp/annotations.py` classifies
`research_next` read-only on exactly that reasoning.

A `written` row is a claim about disk, and until #3190 it was checked exactly
once — `_require_real_note` at `finish`, and nothing looked again. A note deleted
afterwards left the row believed forever, and `stats()` itself served it up as
`last_written`. `ResearchStore.stats()` now re-reads the disk on every read and
reports `missing_artifacts` — the rows whose `artifact_path` names no file, plus
any `written` row that names no path at all, since being `written` is itself the
claim — as a `{count, paths}` mapping that `research_stats` returns verbatim, and
`app/research_store.py::artifact_on_disk` is the one predicate it reads. It is
deliberately the weaker test than `_require_real_note`: it asks only whether the
bytes are there, not whether they still clear `MIN_NOTE_BYTES`, because a trimmed
note is a different finding and reporting it as MISSING sends the reader hunting
for a file that is sitting right there. What decides whether a row is judged is
the path it carries, not the status it holds: every row that names an
`artifact_path` is asked, whatever its status. The legacy corpus is what taught
that distinction, because its two halves pulled in opposite directions — most of
its 314 rows record no note at all (294 of them, measured 2026-11-06), which is
what made skipping the status wholesale look free, while the 20 that DO name a
note were never asked, so a corpus note that went missing stayed unreported.
Judging by path keeps those 294 quiet, because a row that names nothing claims
nothing, and it leaves the key always present, so a clean registry is `count: 0`
and never an absent field, which is #3085's rule applied to a count that could
otherwise disappear. Since #4273 that absence has had a scheduled, model-free reader,
and since #4971 the reader covers both of `stats()`'s absence arms:
`workers/fleet_watchdog.py::_check_research_artifacts`, a step of the fleet-watch
seat (`WorkerPool._watch_fleet`) on a 6 h cadence, reads `missing_artifacts`
(`{count, paths}`, a note gone from the working tree) and `undurable_notes`
(`{count, ids}`, a settle whose snapshot copy refused to land), records BOTH every run
under its own queue watermark, and alerts whenever either arm names a path or a row id
the last record did not. That is ONE rule over the two arms, not a gate per arm, and
the rule is the set and never a count (#4743): once `recover` made a restore routine,
one note put back and another lost inside a single 6 h window held the count exactly
level while a note still went missing, and a count-rise gate prints nothing for the one
window a reader most needs to see. The same holds of an id, so three rows newly
unsnapshotted fire against a missing count that did not move, and a set that only
shrank — notes coming back, copies finally landing — is silent. An arm the previous
record never named is the one exception, and it is #4743's own first-run rule applied
per arm: this run baselines it instead of diffing it against nothing, which is what
stops the first post-widening window reading the record #4743's reader left behind and
declaring every row that was already unsnapshotted to be news. Absent is not the same
as empty. It alarms on a newly-named path rather than on `written`-status paths because
the payload carries no status per path. The two arms are reported apart and answered
apart, because what each
costs is different: a missing note still has the snapshot, so its alarm ends in
`research_store recover` — and since #5197 that ending carries its addressee, because the
sentence is an instruction, and a lane can read an alert too. On 2026-12-13 one did: an
unattended Config Application run, on a day with no human-authored session, restored three
notes and committed them, which is the act #4723 and #4860 reserve to a person. So the CLI
arm of `recover` now asks who is calling — `recover_caller_class`, the same
`LLOYD_SESSION_ID`-through-`classify_session` reading
`scripts/memory/link_stranded_entities.py` ships — and refuses `BACKGROUND` or `UNKNOWN`
with a message naming the reservation by ITEM NUMBER, never a `file:line` into someone's
working tree. A person at a plain terminal gets through precisely because no session id
there means no lane. It is a routing control on the route the alert prints, not a wall:
`recover` the function stays the open seam it was built to be, and arming the
outcome-keyed arm that could be one (#4048) is a person's ruling. An unsnapshotted row has
no second copy at all, so its
alarm names the row id, says the vault note is the only copy, and offers no restore —
the command would be reading a snapshot directory that was never written to.

That seat has run a third arm for the same loss class since #4865, and it is not a
`stats()` reader: `workers/fleet_watchdog.py::_check_research_untracked` samples the
untracked `.md` set under `knowledge/research/` on its own 240 s beat
(`_RESEARCH_UNTRACKED_SAMPLE_SECONDS`) through `app/research_untracked_probe.py`, and
alerts only on a loss whose path never reached a commit — the class the 6 h arm can
name but can never bracket, because a never-committed note's measured exposure runs
from 2 min 50 s to 1 h 34 min. Its loss record carries the bracket, the vault HEAD
sampled at each end and the state of the `agent-obsidian-sync` program, and names no
culprit. Both of those arms used to be able to stop reading and leave no trace of it,
which #5310 closed: each had stamped its cadence watermark *before* it read — the stamp is
the retry throttle, so moving it was never the fix — and swallowed a raised read into a
log line, so a window in which nothing was read advanced `scanned_at` / `sampled_at`
anyway while those two names were read nowhere else in the tree. What each arm leaves now
is a second, non-optimistic pair under its own watermark source, written by
`_research_arm_witness`: `last_read_ok_at` moves only on a read that returned,
`last_read_failed_at` carries the failed instant, and `blind_alerted_at` is the cooldown of
the alarm that fires when the clean stamp has aged past `_RESEARCH_BLIND_FACTOR` (2.0)
times its own cadence — 12 h for the registry arm, 8 min for the probe — while the cadence
stamp has not. That last condition is the reading that separates a fault from a restart: a
seat that was simply down ages both stamps the same distance and the arm says nothing. The
reason it had to be per arm rather than one heartbeat is the payload:
`missing_artifacts: {count: 0}` and
`undurable_notes: {count: 0}` are what `python -m app.research_store stats` printed on
2026-12-19, and an unread store leaves exactly those bytes behind. A watch that has never
completed a read still has no stamp to age and stays silent, and the fleet-watchdog seat
itself (`WorkerPool._watch_fleet`) has no witness of its own; both are recorded on #5310.

The other half of #3190 is on the write side, and it is a rule about *where* a
card may land rather than what is in it. `workers/sources/deep_research.py::note_path_for`
stamps the artifact path at enqueue, so a card that reaches the vault anywhere
else never gets a row, and a rowless card is checked by nobody. One predicate
decides it — `scripts/vault/research_route.py::research_route_refusal`, keyed on a
front-matter `pipeline:` of exactly `research`, because the lost card's
`type: knowledge` is a legal non-research value and a `type`-keyed guard passes
that write — and both write surfaces ask it: `agent_mcp/vault.py` and
`agent_mcp/builtin_fs.py`. It runs before either lane's `mkdir`, so a refused
card leaves no file and no directory, and a note declaring a *job* pipeline
(`pipeline: nightly-reflection`, the shape 67 vault files carried on 2026-10-23 —
the date that count was taken, and the one
`scripts/vault/research_route.py`'s comment still
repeats; a 2026-11-19 `grep` for a line beginning `pipeline:` finds 91 markdown
files, and the same `grep` finds 121 on 2026-12-19 — an upper bound on a population
that has kept growing, so the exemption's reasoning holds while its number is dated)
is untouched.

A `written` settle is durable at the moment it is verified, which is #4272's half
of the same claim. Eleven `written` rows named no file on 2026-11-19 — one of them
the registry's own `last_written`, its note gone inside three minutes of settling —
and every one of them was a note the vault had never committed, so the store's
verification could not notice a deletion that came after it. `finish` therefore
copies the note into the directory named by `NOTE_SNAPSHOT_DIRNAME` —
`research-note-snapshots`, a sibling of `research.db` under `DATA_ROOT`, created
on the first settle rather than carried in the checkout — in the interval between
`_require_real_note` clearing the bytes and the `UPDATE` that settles the row.
`recover_note(artifact_path)` answers from the row's stored path with the
working-tree file already gone, keyed on a digest of the absolute path so two
same-named notes in different directories cannot overwrite each other. The root is
a constructor parameter (`note_store=`, and `configure(..., note_store=)` for the
process default) precisely so a test can settle a `written` row without touching
the live tree. Nothing here runs `git add`: the snapshot store is not the vault and
the nightly commit pass has no reach into it, which is what makes it a second copy
rather than a second name for the first one. A snapshot that cannot be written
never refuses the settle — the row keeps `note_durable: False` in its `extra`, and
`stats()` names it in `undurable_notes` as `{count, ids}`, held apart from
`missing_artifacts` because that one is a finding about the vault's working tree
while this one is a finding about this store.

`propose` also **refuses** rather than queues once `MAX_QUEUED` (40) topics are
waiting, returning the depth and "research them before proposing more" in place
of an id. The generator meets the same wall from the other side — a full queue
from `research_stats` means propose nothing and stop — because a cap is only
useful if the producer reads it as an answer rather than an error to retry
around.

`key` is the topic normalised (NFKC, lowercase, punctuation to space, legacy
suffixes stripped) and **never truncated**. The retired source keyed on a
50-character slug, which collides in the real corpus: "Multi-agent task
decomposition — hierarchical planning for" and the same line ending "for
complex robotic workflows" cut to the same string.

`similar()` is token overlap in Python, not FTS5. A few hundred rows scan in
under a millisecond; an external-content FTS table needs three triggers to
stay in sync, which is a migration story bought before there is a problem. The
signature is what matters — swapping the body later changes no caller.

---

## 3. What the consumer does with a topic

`workers/sources/deep_research.py` claims one topic per tick, runs the vault's
`deep-dive-research` skill against it in a real session, and records the
outcome. That job — the `daily_max` ceiling, the KV gate, why disk rather than
the model decides `written`, the deny list it needs for fetching arbitrary web
pages, and why its retries live **here** rather than in `workers.db` — is
[[workers-jobs]] § `deep-research`.

The one rule worth repeating on this side of the seam, because it is what the
registry exists to carry: when a source *returns* `{"status": "failed"}`,
`workers/pool.py` writes the **run** row with `status="failed"` and then settles
the **queue** row with `mark_completed` — both on the arm that follows
`source.execute`, before the log line that reads `run_status` only to choose
WARNING over INFO. So the run counts as a failure to fleet health and burns no
retry budget; nothing on that arm reaches `mark_failed`. Only a *raised*
exception — the pool's `TimeoutError` arm or a drain — records a failed run
*and* fails the queue row, and `mark_failed` is the only thing that re-queues
an item. So a source that
returns `failed` and expects a queue retry does not get one, and `release()` /
`exhaust()` here are the retry ladder: `max_attempts` from `workers.max_attempts`
(3), backoff of one `interval_seconds` (3600 s), and a
`DrainActive` that releases with no backoff at all. (#3048)

---

## 4. Correlation

A topic row carries `queue_id` (the `workers.db` item that researched it) and
`session_id` (the transcript). `runs.queue_id` is the join back to the run
record, and it is what `autonomy` leans on too: `/api/autonomy/health` reads
`WorkQueue.list_runs_joined` in `workers/queue.py` (a `LEFT JOIN` on
`r.queue_id = q.id`) and `_row_task_id` in `app/autonomy.py` recovers the task
id from the joined queue payload when the run row carries none. The pool never
passes its `run_id` into `execute`, so the queue id is the link.

---

## 5. Known limits

- **`similar()` is lexical.** Two topics that share no vocabulary but ask the
  same question will both be researched. The skill's rule to act on `similar`
  is what closes most of that gap, and it is a prompt, not a guarantee.
- **A `queued` topic is never expired automatically.** `stats()` reports
  `stale_queued` past 60 days (`STALE_QUEUED_DAYS`); retiring one stays a
  human's decision. That threshold is loose enough to hide the ordinary
  state — at 40 queued against a `daily_max` of 3 the queue holds nearly two
  weeks of *work*, but the head can wait far longer than that and still read
  `stale_queued: 0` — so since 2026-09-24 the same payload
  also carries `max_queued`, `queued_fraction`, `at_cap` and `head_age_days`
  (#1277), which is what lets the generator's "at its cap → stop" rule fire
  from `research_stats` instead of from a refusal. The two questions that item
  left open were ruled on 2026-10-03: `MAX_QUEUED` stays a hard 40 rather than
  deriving from `daily_max` — a derived cap moves intake on a `config.yaml` edit
  nobody can read as intent — and a capped night that executed keeps reporting
  `success`. The starved priority cohort that item named went with the registry
  reset above; a 55-weighted one filled in again (23 of 32 queued, measured
  2026-10-20) while `next()` drained the stored `priority ASC` with nothing
  aging it, so whether it was reached depended only on the 50s ahead of it
  clearing — and at 2026-11-19 they were not clearing: the same payload read
  `queued: 36`, `queued_fraction: 0.9`, `done_today: 2` and `head_age_days: 50.0`
  beside `stale_queued: 0`, with the row named by `oldest_queued_at` sitting 8th
  in the order `next()` used, behind seven topics one generator run had proposed
  that same morning. A source with twelve days of drain behind it was not
  reaching a head fifty days old, and the two freshness numbers in one payload
  disagreed about the same queue in the same read.
- **The ordering half of that is shipped; the ruling on the weights is not.**
  `next()` and `stats()` read one ordering now, `_claim_query()`, which ages a
  queued topic: `priority` less `STARVED_PRIORITY_CREDIT` (1000) once the row has
  waited `STARVED_AFTER_DAYS` (14 days), then `proposed_at ASC`, then `id ASC`.
  Fourteen is one full pass over the cap — `MAX_QUEUED` 40 over the source's
  `daily_max` 3 is 13.3 days — so a row still queued past it has waited longer
  than this registry's own worst-case service time, which is the point at which
  "it is next in band order" stops being an explanation. The credit is one
  constant offset, deliberately not `workers/queue.py`'s per-period ramp
  (`AGING_PERIOD_HOURS` 6 with `AGING_POINTS_PER_PERIOD` 15): this registry's
  entire spread is 50 against 55, which that ramp flattens to nothing inside two
  days, whereas an offset lifts the starved cohort ahead of the fresh one and
  leaves every row under the gate in exactly the band order #1277 shipped. Two
  fields carry the drain side the payload never had: `head_claim_position` is the
  oldest queued topic's 1-based depth in that order — 1 means it is what a worker
  is handed next, and it read 8 at filing — and `head_passed_over` counts topics
  that reached a PRODUCTIVE status having been proposed after it, from registry
  rows alone, so "the head has been passed over" is a number rather than an
  inference. `stale_queued` keeps its own 60-day question, "is this topic too old
  to research at all", which stays a human's; the new pair answers "has the
  ordering stopped serving it", which the store can answer from its own rows. Read
  them beside each other with `python -m app.research_store stats`. Measured through
  that route on 2026-12-19 the head was 13.0 days old — under the gate — sitting at
  `head_claim_position: 15` with `head_passed_over: 10`, which is band order doing
  precisely what the credit leaves it doing, and the gate coming due the next day. What is NOT
  settled, and is not a round's call: whether the 55 and 60 weights should exist
  at all now that nothing downstream reads them differently from 50 — collapsing
  `research_propose` to one band changes proposal semantics for every autonomy
  run (owed on #4274).
- **The generator is still an autonomy task**, so it inherits that path's
  timeout semantics rather than the pool's — #65 at `timeout_seconds: 1500`,
  under `scheduled-task`'s 3600 s pool cap so the task's own timer is the one
  that fires. [[autonomy-jobs]] § inbound signal. Its product is whatever the
  cap allows: the 09-19 run took 300 s and reported success after proposing 3
  topics and being refused at the 4th.
- **No UI.** `research_stats` and `research_list` from a chat, or
  `python -m app.research_store stats` for a shell. Not `sqlite3` on
  `research.db`, whatever else section 2 says about who opens that file. The
  Workers page's Recent Runs shows what the source did, because the run
  summary names the topic and its outcome.

## Review log

- **2026-12-19 — `current`.** Every mechanism still runs and every symbol, constant
  and cadence re-verified against `53bf93b5`: the seven `STATUSES`, `MAX_QUEUED` 40 /
  `MIN_NOTE_BYTES` 400 / `STALE_QUEUED_DAYS` 60 / `STARVED_AFTER_DAYS` 14 /
  `STARVED_PRIORITY_CREDIT` 1000 / `DEDUP_CORPUS_STATUS` / `NOTE_SNAPSHOT_DIRNAME`,
  `workers.max_attempts` 3 and the `deep-research` `interval_seconds` 3600,
  `daily_max` 3 and `inner_voice: false`, the `2 * max_duration_seconds` reclaim,
  `_claim_query()`'s `priority - CASE … ASC, proposed_at ASC, id ASC` read by both
  `next()` and `stats()`, §3's returned-versus-raised arm re-read whole (the returned
  arm settles the queue row once, between the run record and the `run_status` log
  line, and the queue's failure call appears on that path only in the unknown-source,
  `TimeoutError` and generic-exception arms), §4's join (the route hands `queue.list_runs_joined` to an
  executor, so a `name(` grep misses it and it is really there), and
  `research_route_refusal` asked by both write lanes. What moved is one missing arm and
  three dated numbers. §2's surveillance story stopped at #4971/#5197; #4865 has since
  added `_check_research_untracked`, a 240 s sibling in the same seat that brackets a
  never-committed note's loss window and alerts only on a path that never reached a
  commit, and §2 now carries it — with #5310 filed beside it, because all three arms
  stamp their cadence before they read and log a raised read, so a watch that stops
  reading prints the same two zeros as the clean registry `stats()` printed here on
  2026-12-19. The refreshed readings: `archived` still 314 over 606 rows (was 522),
  the exempt `pipeline:` population 91 → 121 files, and the starved head at 13.0 days
  sitting `head_claim_position: 15` with `head_passed_over: 10`, the 14-day gate not
  yet due. Both health routes read unclamped at `days=7` — `window_clamped_to_hours`
  and `oldest_input` null on each — and this unit states no fleet figure to carry.
- **2026-11-20 — `current`.** #4274 shipped, so the sentence in the 2026-11-19
  bullet below — that the starved head stood against "`workers/queue.py`'s aging
  rule that `next()` does not have" — is now history, and §5 says what replaced
  it. The claim order ages: `_claim_query()` is the one `ORDER BY` that both
  `next()` and `stats()` read, `priority` less the constant
  `STARVED_PRIORITY_CREDIT` (1000) once a row is `STARVED_AFTER_DAYS` (14) old,
  then `proposed_at`, then `id`. `stats()` gained `head_claim_position` and
  `head_passed_over`; `stale_queued`, `head_age_days`, `queued_fraction` and
  `at_cap` are unchanged, including the test that pins an 11-day head beside
  `stale_queued: 0` as the ordinary saturated state — it now also pins position 1,
  because at 11 days the row is under the new gate and the FIFO answer is correct.
  Verified through the shipped route, `python -m app.research_store stats`, and by
  `tests/test_research_store.py`, which re-derives the 14 from `MAX_QUEUED` over
  the `daily_max` in `config.yaml` rather than trusting it. Unchanged by this and
  still owed: whether the 55 and 60 weights mean anything, which is a ruling about
  what proposers should send, not a store change.
- **2026-11-19 — `current`.** Every mechanism in the unit still runs, and every
  symbol, path, constant and cadence verified against the tree: the seven
  `STATUSES`, `propose`'s `ON CONFLICT(key) DO NOTHING RETURNING id` and `claim`'s
  `UPDATE ... RETURNING`, `MAX_QUEUED` 40 / `MIN_NOTE_BYTES` 400 /
  `STALE_QUEUED_DAYS` 60 / `workers.max_attempts` 3 / `interval_seconds` 3600 /
  `daily_max` 3 / `inner_voice: false`, the `2 * max_duration_seconds` reclaim,
  §3's returned-versus-raised arm re-read whole in `workers/pool.py` (the returned
  arm settles the queue row exactly once, and the queue's failure call appears only
  in the two exception arms), `research_route_refusal` asked by both write lanes
  (`vault_write`, and `Write`/`Edit` in `builtin_fs.py`; the aggregator exposes no
  third vault write surface, so there is nothing unguarded beside these two), and
  `deep_research.execute` as the only `store.claim` caller in `workers/`. What had
  moved is three measured numbers, each corrected to dated record rather than
  deleted: `stats()` now counts 522 rows beside `archived: 314` (§1), the exempt
  `pipeline:` population has grown from the 67 files counted 2026-10-23 to 91 by a
  2026-11-19 grep (§2), and §5's drain estimate is now contradicted by the very
  payload it cites — `head_age_days: 50.0` beside `stale_queued: 0` at 36 queued,
  so the bullet says which of the two numbers is the queue's age and which is its
  backlog. All three read through the shipped route,
  `python -m app.research_store stats`, never `sqlite3`. Filed: #4272 (11
  `written` rows name a note that is gone — none of them in vault git history, and
  the count grew from the 6 measured 2026-11-06, so the loss is live and
  unexplained), #4273 (nothing outside a chat `research_stats` call reads
  `missing_artifacts`, which is how the 11 stayed unseen), #4274 (the starved head,
  against `workers/queue.py`'s aging rule that `next()` does not have). Both health
  routes were read unclamped at `days=7` — `window_clamped_to_hours` and
  `oldest_input` null on each — and this unit states no fleet figure to carry.
- **2026-10-20 — `stale`.** Every mechanism still runs, but three things the body
  asserted as present tense had moved. §3's retry rule was describing the wrong
  record: an in-band `{"status": "failed"}` writes a **failed run** and a
  **completed queue row**, and the raised-exception arms write the same failed
  run — what separates them is `mark_failed`, not the run status — so the
  sentence now says that and drops its `:717` / `:744` / `:773` anchors, which
  were ~1200 lines out after the #2510 cost-outlier trigger moved the pool and
  reordered that arm; §4's `_row_task_id` anchor (`app/autonomy.py:2000`) had
  drifted into `_dependency_refusal` and is now a pointer, the form #2971
  settled on for `workers/queue.py`. §1's `archived` corpus is gone: 314 rows
  measured 2026-09-20, none today, over 117 rows whose ids restart at 1, so the
  registry is a fresh file from 2026-09-23 and the legacy dedup side of
  `similar()` is empty (#3046). §5's "still open rulings" were ruled on
  2026-10-03: hard cap stays 40, a capped night stays `success`. Verified against
  the tree, `config.yaml`, `~/obsidian/autonomy/65-research-queue-generator.md`
  and the store's own
  `stats()`; the health routes were read unclamped (`window_clamped_to_hours`
  null on both at `days=7`), and this unit states no fleet figure to carry.
  Filed: #3046 (empty `archived` corpus, unreported), #3047 (the anchor guard
  passes a citation that drifted to another symbol), #3048 (nothing pins §3's
  inversion), #3049 (the note's date is stamped at enqueue, the prompt asserts
  claim-day).
- **2026-09-20 — `current`.** §2's `written` row moved the verification into the
  store: `ResearchStore.finish` now refuses a `written` whose `artifact_path` is
  not a real file of at least `MIN_NOTE_BYTES` bytes, before it writes, so the
  topic stays `researching` and retryable. That closes #1276 from the other side
  to how it was filed: the worker had always checked disk, and the caller that
  did not was this tool surface — `research_complete` is denied to the research
  turn itself (`deep_research._DENY`), so the only unverified way to settle a
  topic was a chat turn naming a path nothing had opened, which is the
  tick-without-evidence §1 says the registry exists to end. What the refusal
  also protects is `propose`: it keys on the topic line and returns "already
  known as #N (written)" for a settled row, so one phantom note suppressed a
  topic permanently. The two sentences that recorded the old state are corrected
  above and in the 09-19 entry below, which was true when written and is now
  superseded.
- **2026-09-19.** Every mechanism in the unit is live and the
  registry is doing its job (391 topics, 33 `written` since the 09-08 cutover,
  last note 09-19 05:20Z, #65 succeeding nightly). Corrections: the retired
  source's staging root is `~/lloyd-data/_pipeline/...`, not vault-relative; the
  pool's inversion now cites `workers/pool.py:923` / `:966` / `:995` and names
  the retry ladder's real numbers; §4's `compute_health` analogy is stated as
  the joined-row task-id recovery it actually is; the shell read path is
  `python -m app.research_store stats`, not `sqlite3` on a file §2 says nothing
  else opens; and the `written` row said where the disk check lived, the worker
  rather than `finish`, which was true when written and is superseded by the
  09-20 entry above (#1276 closed from the store side). Filed: #1276 (store
  accepts an unverified `written`), #1277 (a queue pinned at `MAX_QUEUED` reads
  healthy), #1278 (142 untriaged leftovers hold a retired source's router entry).
