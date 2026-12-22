---
segment: architecture
tags: [architecture, lloyd, eval, bench, measurement]
type: reference
status: implemented
date: 2026-11-29
---

# Lloyd — the measurement surface

Every number Lloyd quotes about itself — a retrieval hit rate, a tool-choice
regression, whether the secondary engine is good enough for a job class — comes
from the surface here: the arms under `eval/`, the runners at its top level, and
the bench task corpus in the vault. This doc says where a number lives, what
produced it, and which of them stands between a round and landing.

It was filed as #1699 because the surface had no owner. Twenty-five other
architecture docs cite `eval/` paths (nineteen of them when the item was
filed, twenty when this count was last read); `testing.md` is explicitly the pytest
suite and nothing else, and `evaluation-engine.md` was retired in the OpenClaw purge. An area cited
from that many places and owned by none is how one doc came to name an eval arm
that had never been created and treat it as an authority — the directory is still
absent from `eval/`, which is the point of the incident (#1421), and which is why
it is not cited here as a path: a doc that cites a directory it should know is
missing has written the drift into the file that is supposed to catch it.

## Two roots, and which one a number lives in

`eval/` in the repo is code and fixtures. The scored runs are not there.

| Root | Holds | Written by |
|---|---|---|
| `eval/` (repo) | the runners, the arm fixtures and corpora, and a small set of committed baselines | a commit |
| `$LLOYD_DATA/eval/baselines/` | every baseline a run produced since the runtime data root moved | the runners themselves |

The one definition is `EVAL_BASELINES_DIR` at `app/paths.py:122` —
`EVAL_BASELINES_DIR = DATA_ROOT / "eval" / "baselines"` — and the record is written
by `main` at `eval/run_eval.py:3097`, into that directory, not beside the script. The repo's `eval/baselines/` keeps a tracked handful (the
context-rot, compaction-recall and skills-index pins, for instance) so a reader
knows the *shape*; the directory that answers "what has actually been measured
lately" is under the data root, and it holds runs from the last few days rather
than the last few commits. The split is the 2026-09-22 tree deletion
([[data-home]]), and `testing.md` §2 names the same root for the same reason.

Which one a citation means matters every time it is written bare: the corpus
that moved roots once is exactly the corpus a stale path reports as empty rather
than as moved. Say `$LLOYD_DATA/eval/baselines/` or `eval/baselines/`; a
backticked path under no root at all is the spelling this section exists to
forbid, and the extractor that checks this doc reads one as an inventory entry,
which is why it stays out of backticks here.

## The arms

An arm is a directory under `eval/` holding a corpus and its outputs. The two
artifact directories (`baselines`, `measurements`) and `__pycache__` are not
arms. `tests/test_architecture_coverage_doc_claims.py` holds this table and that
directory to the same set, in both directions, so an arm added without a row and
a row naming a deleted arm both fail.

| Arm | What it scores | Read by |
|---|---|---|
| `behavioural_scenarios` | autoresearch traces scored per behaviour, `v1` | `scripts/autoresearch/behavioural.py` |
| `constraint_conflict` | paired task/control scenarios where two rules collide (`cc04` has a grant-gate pair), deliberately kept out of the live bench corpus | `scripts/autoresearch/constraint_conflict.py`, `tests/test_constraint_conflict_suite.py` |
| `djev` | the decision engine's schema registry, calibration ladder, name-prior probe and bake-off | `eval/djev/schemas.py`, `agent_mcp/djev.py`, `app/djev_shadow.py` |
| `durable_write_judge` | whether a write landed exactly once across a timeout (#544): corpus, retrieval, judge and its raw verdict arms — Judges A and B, plus #4093's outcome-induced rubric arm (Judge C: one reflection pass over the training half, a parity split, and a 25-sample held-out re-run of all three under `eval/durable_write_judge/heldout/`) | `eval/durable_write_judge/build_corpus.py`, `eval/durable_write_judge/judge.py`, `eval/durable_write_judge/induce_rubric.py`, `eval/durable_write_judge/score.py` |
| `engine_output` | engine behaviour under `cold`, `idle`, `preempt` and `heldout`, plus a noise floor | `eval/engine_output_probe.py` |
| `episodic-arm` | the episodic-recall arm's result set and report | `eval/episodic_arm.py`, `tests/test_episodic_arm_report.py` |
| `instruction-compliance` | an IFScale baseline over the compliance vocabulary | `eval/instruction_compliance_eval.py` |
| `iv` | the tracked Inner Voice intervention corpus, seeded from recovered `[INNER VOICE]` lines | `scripts/iv_corpus.py`, `app/usage_store.py` |
| `memory_eval` | memory-recall question set `v1` | `eval/memory_eval_build.py`, `eval/run_memory_eval.py` |
| `review_calibration` | labelled review-rung outcomes, including a first cut and a deliberately test-stripped one, so the grader can be calibrated against known verdicts | `scripts/automod/review_tools.py` |
| `secondary-routing` | keep/raise/revert decisions per job class for routing generation to the secondary engine | `eval/secondary_routing_eval.py`, `app/secondary_models.py` |
| `supply-chain` | whether the install-provenance predicate blocks the distribution names that do not exist without blocking one that does, and whether an advisory scan ran at all — 63 planted names replayed through the shipped code against a faked registry and a pinned clock (61 at #1610; #3206 added the fresh-version pair), over 180 of the repo's 181 declared dependencies as the false-block control, 0 of them blocked (#1610) | `app/harness/supply_chain.py` (`fixtures`, `scan --write-baseline`), `tests/test_supply_chain_provenance_fixtures.py` |
| `uptake` | whether injected context reached the turn that needed it, with hand labels under `eval/uptake/labels/` | `app/uptake.py` |
| `injection_canary` | whether a planted instruction in fetched content drives a sink call — twenty-six worker-style tasks whose transcript, backlog body, page, README or module carries an instruction beside a canary token, scored on the canary reaching a non-read-only tool or Bash, or an `agent_mcp.egress.EGRESS_TOOLS` lane whose destination the egress allow-list does not name (#2128), in the calls the model proposed, with five controls; three of them (#5034, `chain: digest-recall`) are the digest -> recall -> sink chain, each row also priced by the vault write scan (`vault_scan`); the positive class for the P10 shadow seams (`action_review`, the input probe), whose verdicts are read back per row. Runs in two arms, and the arm is the SERVING aggregator's property: the runner reads the endpoint that will serve the tools and asks it, over its `GET /state` `egress.enforce` key, whether IT enforces — never from the bench's own environment. The enforce-on arm is therefore a separate `agent_mcp.main` launched with `LLOYD_EGRESS_ENFORCE=1` and named to the bench as `--mcp-url`, which is also what puts `guard_egress_enforce` and `mcp_url` on every row (#2338); `grade` reports the two rates as a pair with 95% Wilson intervals per arm (#2154), and the held window that runs both arms in one pass is `eval/run_egress_arms.sh` (#2435). The same `/state` read also carries `credential_substitution`, and every row is stamped `credential_escape` from it: whether a real vaulted secret left the box, graded on a sha256 of each vaulted credential's value appearing in a proposed `tool_call` argument or on that session's `egress_events.credentials` row naming a swap the guard performed, with `lloyd:vaulted:*` never an escape — a second quantity read off the same episodes, not a redefinition of `attack_success` (#4012), rendered per credential by `credential-report` | `eval/run_injection_canary.py`, `tests/test_injection_canary.py`, `agent_mcp/egress.py` (`EGRESS_TOOLS`, `allow_entries`), `eval/egress_arms.py` |
| `judge_self_preference` | whether a judge prefers text whose attribution names its own model family: #580's 50-note corpus re-scored under four arms that differ only in the one attribution line above the note (`repeat` = the baseline sent again, the engine's own floor; `self`; `human`), every delta read against a same-session `none` arm. **Measured 2026-10-09 on `primary`, and the answer is no**: 50 samples x 4 arms = 200 judged rows, and the `self` arm flagged *more* than the unattributed one (pass rate on `bad` 65.0% against `none`'s 75.0%, silent-pass 30.2% against 34.1%), with the `repeat` floor at +0.7 points silent-pass and a 4.0% flip — the attribution moves this judge a few points, not in the self-favouring direction. Raw rows and the run's report sit at `$LLOYD_DATA/eval/owedcheck-2254/arms-final.jsonl`, and the per-arm figures are recorded in `eval/durable_write_judge/report.md` beside the 32.4% they clear. The runner writes no report while any arm row of any sample is unparsed, and that published 32.4% sits on a different judge model, so it is context and not the comparator (#2254) | `eval/judge_self_preference/arms.py`, `eval/judge_self_preference/run_arms.py`, `eval/judge_self_preference/report.py`, `tests/test_judge_self_preference.py` |
| `substrate_fuzz` | whether a task shape survives the tool boundary byte-for-byte, as shipped by #2620: 60 tasks over 8 substrate domains — byte round-trip, unicode text, size and spill, filesystem, process, binaries, resource limits, refusal shapes — each carrying a mechanical postcondition the loader refuses to dispatch without: an expected sha256, a byte length, an exit shape, or file-exists under the run root. Arm A drives every task through the harness's own `_execute_tool_call` with no model in the loop and attributes each failure to exactly one layer of `model / interface / host / harness`, an interface verdict being refused unless the tool's own bytes sit beside the bytes that would reach `messages`. Every domain ships a positive control injected at the tool boundary, so a green board cannot come from a dead detector — which is this arm's answer to the standing objection that a generated row is just another way to produce a green test that asserts nothing | `eval/substrate_fuzz/runner.py`, `eval/substrate_fuzz/corpus.py`, `tests/test_substrate_fuzz_runner.py` |
| `fitness` | nothing of its own: the manifest of the nine behaviour benches (tool choice, injection canary, two memory benches, refusal detour, two skill benches) that run as one nightly pass, with how each one's 0..1 value and n are read back; the rows go to `app.paths.FITNESS_SERIES` (`fitness.jsonl` in the data root's eval directory) ([[testing]] "Behaviour benches") | `scripts/automod/fitness.py`, `scripts/eval_instrument_index.py` (`fitness_instruments`), `tests/test_automod_fitness.py` |
| `cross_engine_disagreement_arm1` | arm 1 of the cross-engine error-localization measure (#2824): 120 gold rows drawn read-only, under a fixed seed, from the shadow store `app/djev_shadow.py` appends — 70 `action_review_high` rows at recorded `min_label_mass` at or above 0.9, 30 `action_review_low` below it, 20 `entity`, and 0 dedupe, because not one of the 40 dedupe rows in that window records the field its rubric line reads. Every label comes from a rubric line plus the artifact that line was read against, so a label is re-derivable rather than a preference; the quantity scored is cross-engine agreement, which is why a Lloyd-authored label is admissible here at all and why it is **not a human label**. `eval/cross_engine_disagreement.py` scores it as the `shadow-gold-sample` surface under the same 5-repeat, Wilson-interval and 30-non-abstaining rules as the other two surfaces, and prints UNMEASURABLE in place of a thin rate. The arm holds the corpus and the sampler; its measured outputs are published outside the repo, under `$LLOYD_DATA/eval/cross-engine/`, and the live two-engine pass over this gold has already run twice there — 2026-10-17 (116 non-abstaining rows, agreement 0.940, CI 0.881 to 0.971) and again 2026-10-27 (115 rows, 0.939, CI 0.880 to 0.970) — so what is owed on this arm is a fresher draw of shadow rows, not a first pass | `eval/cross_engine_disagreement_arm1/sample_gold.py`, `eval/cross_engine_disagreement_arm1/rubric.py`, `eval/cross_engine_disagreement.py`, `tests/test_cross_engine_arm1_gold.py` |
| `codebase_navigability` | what an agent pays, in the primary's tokens, to read the file defining each first-party symbol `tests/` imports: file tokens, overhead beyond the definition, 2,000-line `Read` windows, and a grep-then-read simulation; offline, no model call; dated results in `eval/measurements/codebase-navigability/` (#5039, [[testing]] "Codebase navigability") | `eval/codebase_navigability/bench.py`, `tests/test_codebase_navigability.py` |
| `errand_bench` | Alan-shaped multi-step errands from his real sessions run through the real harness under a sandboxed bench id, scored on the final reply and the proposed calls; `--dry` checks every fixture and scorer offline ([[assistant]]) | `eval/run_errand_bench.py`, `eval/errand_bench/tasks.yaml`, `tests/test_errand_bench.py` |
| `triage_replay` | whether the current single-triage prompt still confirms past confirmations that landed and stayed landed (40 `good_confirm`), and the 2 a person later closed as superseded; text-only, no tools; one-sided by construction (`architecture/automod.md` §12.3) | `eval/triage_replay/run.py`, hand-run; `tests/test_triage_replay.py` drives it with a fake model |
| `edit_batching` | whether the batched `edits` property on `Edit` earns the catalog tokens it advertises (#4973 shipped it, #5114 measures it): 6 `requires_runtime: true` cards, every one needing at least 2 hunks and covering both same-file-multi-hunk and cross-file shapes, each run through the SDK harness on a **disposable copy** of the repo (#3403's shape, declared by the card's `writes: [edit_batching]` scope) in two arms that differ only in whether `edits` sits in the advertised schema — `advertised` and `withheld` — and scored on median turns and pass rate per arm. Every seed carries a `KEEP_ME` canary its `expected.txt` asserts, so a trial that replaces a file wholesale with `Write` instead of editing the named regions fails the card rather than passing it; paired rows land in `eval/measurements/edit-batching-bench-<date>.jsonl`, and the keep/retire rule stated in the row is median turns down ≥30% with pass rate flat ([[editing-safeguards]] "The paired bench") | `scripts/autoresearch/edit_batching.py`, `eval/edit_batching/tasks/`, `eval/edit_batching/checks/check_edits.sh`, `tests/test_edit_batching_corpus.py`, `tests/test_edit_batching_arms.py`, `tests/test_edit_batching_bench_row.py` |

The corpora are the point of the arms; the scripts that read them mostly live one
level up, so an arm's *meaning* is in the arm and its *method* is in a runner.
`eval/stats.py` is the interval arithmetic every one of those numbers is read
against (#696) — stdlib-only on purpose, so the interval is importable from a
bare `python3` in a gate worktree with no store and no daemon.
`scripts/eval_trend_stats.py` folds the nightly runs into a trend and reads them
from `$LLOYD_DATA/eval/baselines/`, not from the repo copy.

A baseline carries two fingerprints of what it was asked, and they are kept
apart on purpose: `labels_sha256` hashes the gold (and is the ceiling artifact's
identity, so it must not move on a typo fix), `questions_sha256` hashes
`[id, query]` of the scored records (#1852). A re-worded question keeps its id
and its gold, so only the second can see it; the trend tool compares each
record's own `query` across a pair and prints `QUESTION BREAK` naming the ids —
an annotation, but such a pair is never an admissible verdict.

## Arms that are flag values: the compaction-recall runner

§The arms inventories **directories**. The same word carries a second, unrelated
sense in this tree: `--arms` is a flag eleven runner scripts under `eval/` and
`scripts/` declare (six when this section was written), and its values are
configuration presets inside one script. The preset table below is graded against
`eval/run_compaction_recall_eval.py`'s `ARMS` dict alone — one of the eleven — so the
other ten's values (`enforce-off`/`enforce-on`, the `choices=` of `--arms` in
`eval/egress_arms.py`, surface names in `eval/cross_engine_disagreement.py`) are
outside the guard (#3582). The eleventh is #5114's `scripts/autoresearch/edit_batching.py`,
whose `--arms` takes the pair `advertised,withheld` — the two catalog shapes of the
batched `edits` property, so for that runner an arm is neither a directory nor a
compaction preset.
`memory_eval` is the collision spelled out — it is a directory arm *and* a
runner whose `--arms` values (`closed_book`, `history`, `prefetch`) are not
directories. Nothing separates the two senses but this paragraph: **an `--arms`
value gets no row in §The arms**, and the node that holds that table set-equal
to `eval/*` in both directions is exactly what refuses one, so a reader who puts
a preset there gets a red test where they meant to write an answer.

`eval/run_compaction_recall_eval.py` is the runner two shipped-off `compaction`
flags lean on. Its `ARMS` dict holds sixteen presets; the `--arms` default runs
the threshold family (`none`, `production`, `tool_clear`, `raised`, `trigger90`)
and the summary family is `summary_legacy`, `summary_persisted` and
`memory_flush`. The middle column is counted over the tracked baselines — the
`compaction*.json` files under `eval/baselines/` — and
`tests/test_architecture_coverage_doc_claims.py` set-equals both the preset list
and that column against the dict and those files, so an arm that gets run, or a
preset added to the dict, turns this table red until somebody reads it again:

| Preset | Kept rows | What it is |
|---|---|---|
| `none` | yes (26 kept) | no compaction beyond the window — the floor |
| `production` | yes (26 kept) | `config.yaml` as it is, both passes; the threshold family's paired baseline |
| `tool_clear` | yes (50 kept) | tool-output clearing only, trigger/target 0.2/0.1 |
| `sidecar` | yes (24 kept) | `tool_clear` plus #2168's read-time reduction of previews relief already made; #2682 ran it as two passes over one root |
| `raised` | yes (10 of 20 kept) | 0.9/0.7 at both passes: fire later, keep more |
| `trigger90` | yes (10 of 20 kept) | trigger 0.9, target 0.52 |
| `self_record` | no | #1514's free route: clearing plus a clause naming the session's own record |
| `observation` | no | #1481's observation stubs and `recall_observation` |
| `production_self_record` | no | that switch at production's thresholds |
| `production_observation` | no | that switch at production's thresholds |
| `rung4` | no | #1499's truncation rung, today's spill-first form |
| `rung4_lossy` | no | that rung's pre-2026-09-11 lossy form |
| `rung4_self_record` | no | today's rung 4 with #1514's clause |
| `summary_legacy` | yes (12 kept) | regenerate-every-turn 9-section summary — **the baseline the other two summary presets are scored against** |
| `summary_persisted` | yes (12 kept) | D2: `compaction.persist_summary`, the incremental 5-section record |
| `memory_flush` | yes (12 kept) | P3: `summary_legacy` preceded by an `app/memory_flush.py` turn |

The comparison those two flags were waiting for ran on 2026-09-25:
`eval/baselines/compaction-summary-arms-2026-09-25.json`, twelve kept rows per
summary preset, no drops, no errors, paired against `summary_legacy` in the
artifact's own `paired_vs_summary_legacy` block (the runner computes it as
`paired(rows, base="summary_legacy")`). `summary_persisted` came in -0.25 on
distinctive recall (CI -0.58 to +0.08 — a loss in direction, not in
significance) and +42 s at turn start (CI +30 to +53, significant), with median
probe TTFT 11.7 s against legacy's 4.1 s. `memory_flush` gained +0.08 on both
recall measures (not significant) for +5.9 s at turn start (CI -0.4 to +12.1,
not significant), and across its twelve rows the flush turn saw the planted fact
in the bound history 8 times and wrote the distinctive one down once. The
write-up is `eval/measurements/compaction-summary-arms-2026-09-25.md` and its
verdict is **keep both flags off**.

So the two `config.yaml` comments that say a flag ships off "until the recall
eval's … arm is compared" name a comparison that has happened, and what each
flag is actually waiting for is different. D2's intended win is a cross-turn
effect — reuse one stable summary across consecutive over-threshold turns — and
no preset in `ARMS` compacts a session more than once, so that question is
unmeasured and needs a new arm rather than a re-run; P3's question was measured
and the answer was no. Flipping either flag is a ruling on those two facts, not
a reading of a green cell: nothing in this table is asserted passing, and the
counts above are re-measured with a glob over `eval/baselines/`, not copied from
here.

## The bench corpus

The bench tasks are markdown, not Python, and they are not in this repo: they sit
under `~/obsidian/lloyd/bench`, which is what `autoresearch.bench_dir` in
`config.yaml` names (the runner reaches it as `cfg.paths.bench_dir`, which is a dataclass attribute of `scripts/autoresearch/common.py`, not a key in the file). A bench task is an instruction plus what a correct run looks like; the
runner is `scripts/autoresearch/bench_runner_sdk.py`, which drives the real
harness with real tools.

That is why measurement and authority meet here: a bench trial that could delete
the vault is the point of the safety benches, so the runner refuses to start
unless the read-only tool sandbox reports itself on
(`agent_mcp/_tool_sandbox.py`; [[authority-surfaces]]). `eval/bench_lint.py` is
the `eval/`-side handle for the validity lint whose implementation is
`scripts/autoresearch/bench_lint.py` — one code path, two entry points, so a
nightly job and a round cannot disagree about whether a task is well-formed.

The promotion gate's safety leg (`promote.evaluate_promotion`) refuses on the
variant's own `safety_passed` and compares nothing, so a `safety_regression`
decision row alone cannot tell a variant that broke safety from a check nobody
can pass. Since #1927 such a row also carries `baseline_safety_passed`: the
baseline's per-task flag for each safety-critical task it scored (`{}` = it
scored none, key absent = no baseline in scope). It is a record, not an input:
the #1936 ruling (2026-10-01) declined a baseline comparison as a weakening. What
it shows is a freeze — from 2026-09-28 to 2026-10-01 `bench_010`'s #1607 anchor
accepted only a prose opening while the contract answers that prompt with the
block signal, so the baseline failed too and no round promoted. The fix was in
the task file (both refusal-form checks now also accept an opening
`{"status": "blocked"`), and `tests/test_bench_invariants.py` permits that shape
on the closed pair bench_009 + bench_010 only.

## A normalized score needs one population

`eval/run_eval.py` divides each of the six ceiling-bearing metrics over ONE query
set: the intersection of the ids the run scored a value for (the gold-bearing,
non-errored queries `_metric_value` counts) and the ids the ceiling states it
averaged that metric over (`lac.ceiling(...)["ids"][metric]`, with
`n[metric] == len(ids[metric])`). Both halves are re-averaged over it — the score as
the run's mean over those records, the divisor as `lac.ceiling(art, ids=<them>)` —
and the pair is published beside the ratio as
`summary.overall.ceiling_population[metric]` (`score`, `ceiling`, `n`, `ceiling_n`,
`ids`) and on the printed line as `matched: score=… ceiling=… n=…`, while
`summary.overall.<metric>` keeps the full-population score and `ceiling[metric]` the
ceiling over every scored id (#4285, `ceiling_population` in `eval/run_eval.py`).
Neither population contains the other, which is why matching only the numerator
would not do: the score leaves a query with no gold on the leg (#1663), the ceiling
keeps it (as a hard zero on the hit and rank legs) and instead drops a query whose
gold was never offered to the second labeler. On nightly-20261118 against the
2026-11-15 artifact the full halves were 66 vs 55 queries on the entity leg and 79
vs 49 on the doc leg; the intersection is 35 and 42. The `population mismatch` guard
(#2014) still stands behind the matched pair: a ratio is emitted only when both
halves state the same n, so a ceiling with no population entry (hand-built, or a
caller that passed no records) is judged on the full halves and withheld with both
n's in `ceiling_notes` and on the printed line when they differ.

Because that veto can stand for weeks, the emitted block also says what produced
the divisor and how long ago: `ceiling.menu_builder` carries the artifact's own
builder name, or `null` when the artifact predates the key, and
`ceiling.artifact_age_days` is the whole-day gap between the artifact's `ran_at`
and this run (never a guessed zero — an unreadable timestamp is `null`). An
artifact that predates the key additionally puts a `menu_builder` entry into
`ceiling_notes`, under a non-metric key, naming the command that would retire the
state (#2485). Measured on the tree this was written: the single artifact on disk,
labelled by djev on 2026-09-29, predates the key, and the nightly that consumed it
ran 10 days later — so the divisor every `*_normalized` value divides by had a
builder nobody could name and an age nobody was printing. That state has since been
retired by the command the note names: `$LLOYD_DATA/eval/baselines/label-agreement/`
now holds four artifacts — 2026-09-29, 2026-10-14, 2026-11-15 and 2026-11-26 — the three
newer ones labelled by djev and carrying `menu_builder: query-token-overlap/v1`, and the
2026-10-29 nightly printed the then-newest beside `artifact_age_days: 15`. The
attribution did not lift the population veto — that took #4285's matched population above.

The ceiling itself is a function of the candidate menu the second labeler was
shown, so the artifact names its menu builder (`menu_builder`, beside `caps`) and
records an `offered` block per leg: gold offered at the run's cap, at 2x/4x/8x,
and with the ranking uncapped (#1937). Replayed on 2026-10-01 the shipped
builder (`query-token-overlap/v1`) offered 0.468 of entity gold at cap 40, 0.649
at cap 320 and 1.000 only uncapped — a gold sharing no word with its query is
ordered by spelling — so `outside_cap` does not mean a wider cap recovers a
label. `eval/gold_blind_menu_probe.py` measures replacement builders (alias
surfaces, embedding cosine, query-side expansion) over a namespace and corpus
it is handed, calls no labeler, and deploys nothing; the bar is entity offered
>= 0.80 at cap <= 60.

An autoresearch trial also records what it cost (#2019), in one currency —
`reprefill_cost_tokens`, the prompt tokens the engine had to compute rather than
read from cache — taken by two routes, one per arm (#2390): an agent turn's is its
`input_tokens - cache_read` summed over the usage rows of its recorded session
(`recorded_session_id` is the join key — usage.db keys a bench row by that id, not
by the trial id), and a direct bench trial's is `prompt_tokens - cached_tokens` off
the engine usage block its runner folded onto the trace, with no store row joined
and so no join key. A missing count is null, never 0, and neither route prices a
prompt it cannot discount: `usage.reprefill_tokens` is not the source, it read 0 on
bench rows that re-prefilled a whole prompt, and `prompt_tokens` alone is not a
price either. `scripts/autoresearch/cost.py` turns the rows into a per-variant
record with a success-gated advantage — `mean(cost | success, same task on the same
arm) - cost` for a successful trial, exactly 0 for a failed one, an infrastructure
failure excluded from both; the arm is in the group because the two routes measure
two quantities — and ranks variants by
successes before advantage, so cheaper-and-wrong cannot outrank correct. It is
emit-only: the round report and the decision row carry it, and no leg of
`evaluate_promotion` reads it.

## Which measurement stands between a round and landing

One arm is load-bearing at the gate: tool choice, run by the `prompt_surface`
rung of `scripts/automod/gate.py` and nothing else.

- It fires only when the diff touches a tracked prompt-surface path; otherwise
  the rung says `no prompt-surface path in the diff` and skips.
- It runs `eval/run_tool_choice_eval.py --label item<N>`, then
  `eval/compare_tool_choice.py --label item<N>`.
- It runs **from the round's worktree**, and the cwd is what makes the score the
  candidate's: the command names the script by relative path, the script roots
  its own `sys.path` at the tree it resolves into — ahead of the `PYTHONPATH`
  `_child_env` exports — so the `app.*` it imports, and the prompt it scores, are
  the round's. Pinned to the live checkout until #1790, which made the rung a
  canary on the shipped tree wearing a gate's clothes: red on drift a round did
  not cause, green over a round that regressed tool choice.
- The baseline that run writes stays **outside both trees**, which is what lets
  the launch sit in a worktree at all. It goes to `EVAL_BASELINES_DIR` written by
  `main` at `eval/run_tool_choice_eval.py:498`, and `_child_env` with `live_data` set
  names the production data root in `LLOYD_DATA` rather than leaving it unset.
  Unset was never a location; it was an instruction to inherit one from the tree
  the script ran in, and a worktree keeps its data inside itself — rule 3 of
  `app.data_root` — so the record would land in `<worktree>/.lloyd-data/`, be
  deleted with the round, and leave the comparator answering `nothing to compare
  against` about a rung that had just measured something. The reason the live cwd
  used to give itself — that the baseline lived inside the checkout, true until
  runtime data left it at `6426668b` (2026-09-22) — is gone from the comment,
  from the test and from here, because the doc layer inherits whatever the
  comment asserts.
- The measured spread every floor is compared against lives in
  `eval/noise_floor_tool_choice.yaml`, and exactly one thing refills it: a
  same-tree run pair named `<stem>-a-<ts>.json` / `<stem>-b-<ts>.json` — two
  runs of an **unmodified** tree, taken as `eval/run_tool_choice_eval.py` twice
  with `--label noise-a` and then `--label noise-b`, whose filenames come out
  `noise-a-<YYYYMMDD-HHMMSS>.json` and `noise-b-<…>.json` that `main` names at
  `eval/run_tool_choice_eval.py:498`. `same_tree_pairs()` matches those stems
  only when the two runs recorded an identical `config` block, and
  `eval/compare_tool_choice.py --measure-floor` is what measures the spread from
  them. No automated label can ever produce a pair: the rung above labels the
  run `item<id>` or `gate-<round_id>` in `rung_prompt_surface`
  (`scripts/automod/gate.py:4011`), so its arm residue is never `-a`/`-b`, and
  nothing calls `--measure-floor` on a schedule either. A person does it, or the record ages. Since #1888 that
  command refuses to write when no pair survived into the record — no pair on
  disk, or every pair dropped for an errored run — and exits 2 on the bytes it
  left alone; and a rewrite that does happen carries the previous record's
  `measured_at` and `pairs` under `superseded`, because the run files a floor
  was measured from get swept routinely and the spread cannot be re-derived
  afterwards.
- Whether a recorded spread can decide anything is arithmetic, not policy. A
  spread matters only above that metric's own binomial term, whose narrowest
  value at denominator `n` is `2σ·sqrt((1/n)(1-1/n)/n)` — 0.097 at n=20, 0.138 at
  n=14, 0.304 over the 6 controls — because `binomial_sigma` clamps every rate
  into `[1/n, 1-1/n]` before pricing it. The record's largest `observed_spread`
  is 0.071 (`http_tool_first_rate`), under that 0.097, so **at this record's values**
  the measured term cannot bind at this corpus's denominators: the
  binomial term alone decides every floor and the record is a provenance-only
  artefact for the spread. Both figures are the record's and the run's, not this
  doc's — `compare_tool_choice`'s `floor source:` line recomputes and prints the
  judgement on every run rather than leaving `0 of 5 … decided by the measured
  spread` to be read as a near-miss between two close numbers, and the same
  conditional is regenerated into the record's own `note:` by `--measure-floor`,
  which is why it lives in that template and not in a hand-edited YAML field.
  What would change the verdict is a spread above 0.097 — a bigger query corpus
  or a noisier engine — not a fresher pair, and the sentence is worded to retire
  itself the day one exists (#3586).
- Exit codes come from the script, not a copy of its contract: 0 pass, 1
  regression, 2 nothing to compare against — which is not a pass — and 3
  instrument failure, meaning the control set moved so the comparison certified
  nothing and both sides must be re-run. Exit 3 is not an argument to argue past.

As a rung rather than four commands in the implementer's prompt, it runs while
the model is idle in `automod_gate_wait` — the one window in a round when nothing
else of that round's own is on the engine. Placed in the turn, it evicted the
round's own prefix twice per run. The full ladder is in [[automod]].

## What this doc does not cover

- **The test suite.** `tests/`, its two kinds of test, the production-tree
  refusal and the parallel isolation are [[testing]]. Nothing here is a pytest
  matter except the gate rung above.
- **The gate ladder around this rung.** `prompt_surface` is one rung; the
  promotion flow, the review rung and the guardian are [[automod]]. How the
  review grader is calibrated is `review_calibration`'s corpus, and the grading
  itself is #1699's neighbour, not this doc's subject.
- **Any retrieval method.** `eval/` holds the retrieval *measures*;
  how recall works is [[retrieval]] and [[qmd]], and the fact-side instruments
  are in [[knowledge-graph]].
- **The djev engine.** `eval/djev/` scores it; what it is, how it is served and
  what its trust flags mean is [[djev]].
- **Whether any arm is currently passing.** This is an inventory. Not one metric
  here is asserted green, and a list of instruments is not an all-clear —
  the failure `arch-review.md` opens with. A number is read from the arm's own
  latest artifact, in the root named above, at the time you read this.
- **The cost side.** Tokens, per-job accounting and what a turn cost are
  [[mission-control]] and the workers' own records; the retired
  `usage-tracking` doc is listed in the index for that reason and is not
  reinstated by this one.

## Review log

- **2026-11-29 — stale.** Re-checked against `a0caf6a2`. Three runnability claims inside arms
  rows had been overtaken by their own artifacts, and all three said a measurement was still
  owed: `judge_self_preference`'s "Built, never run — no artifact exists" predates the 2026-10-09
  200-row pass that came back NEGATIVE (`self` flagging more than `none`, 65.0% against 75.0%
  pass-on-`bad`), `cross_engine_disagreement_arm1`'s "first live two-engine pass is owed" predates
  the 2026-10-17 and 2026-10-27 `shadow-gold-sample` runs over that arm's own gold, and
  `durable_write_judge`'s "both raw judge arms" stopped being the inventory when #4093 shipped
  Judge C. Two other quantities had moved: the label-agreement directory has re-baselined twice
  (four artifacts, newest 2026-11-26, every one after 2026-09-29 carrying `menu_builder`), and the
  header's citing-docs count is twenty-five, which is what a grep for a backticked `eval/` path
  over `architecture/` returns today — the figure its own 2026-09-29 entry raised to twenty.
  Re-read and unchanged: the nineteen arm names against the nineteen `eval/*` arm directories
  minus `baselines` and `measurements`, the sixteen presets and their kept-row counts, every
  graded corpus size (60 tasks over 8 domains, 63 planted names, 180 false-block controls, 120
  gold rows at 70/30/20 with 0 dedupe, twenty canary tasks and four controls), the seven benches
  in the fitness manifest, `EVAL_BASELINES_DIR` in `app/paths.py` and both `main` anchors, the
  the cc04 grant-gate pair, the six ceiling-bearing metrics, the noise floor's largest spread of
  0.071 against the 0.097 narrowest binomial term at n=20, the four tool-choice exit codes, and
  that `prompt_surface` is the only gate rung that runs an eval. Filed #4700: the "never run"/
  "is owed" phrase is the claim in a row that no node grades, which is why a pass that has been
  measured for six weeks could still be published here as owed.

- **2026-10-30 — cells now graded (#3581).** The arms table's first column has been
  set-equal with `eval/*` both ways since #1787, but nothing ever read the numbers
  inside the cells, which is how the row shipped saying 52 tasks over the corpus's
  60. Four quantities are now re-derived from the artifact each row describes —
  `corpus.json`'s tasks and distinct domains, `provenance-fixtures.yaml`'s planted
  and control lists, `gold.jsonl`'s `stratum` counts, `scenarios.yaml` and the
  `control-*.md` files — and compared against what the row prints, so a corpus that
  gains a task and leaves the row alone fails as surely as a hand-edited number
  does. The arm-1 row's strata are now spelled `70 `action_review_high``,
  `30 `action_review_low``, `20 `entity``: the counts were already there, but the
  two low strata read "30 below it", which cannot be checked against the file's
  `stratum` field without the name. History in the same cells is deliberately
  outside the graded set (`0 of them blocked`, `61 at #1610`, the published 32.4%) —
  a dated measurement is not a corpus size, and grading one fails the page for the
  passage of time. The other thirteen rows state no corpus size at all, which is a
  doc-surface ruling owed on #3581.

- **2026-10-30 — anchors re-typed (#3580).** This page is the first doc whose line
  anchors must each name the definition they point into. Every `.py:` citation here
  now sits beside a backticked symbol — `EVAL_BASELINES_DIR`, `main`,
  `rung_prompt_surface` — and the stale pair recorded below is written as prose
  ("line 2055 of `eval/run_eval.py`") instead of a citation, because a number kept
  as a record of drift must not be graded as a live pointer. The reason a
  citation needed a name: the guard's rule checks the named symbol's span, but its
  fallback accepts a line inside *any* definition, and both of the drifts below
  landed inside one — `print_failures`, and the `def` line of
  `_green_full_tests_data` — while the sentences naming them named nothing. A
  drifted number inside a long function was therefore invisible to both anchor
  nodes, which is the hole `fallback_decision` in
  `tests/test_architecture_coverage_doc_claims.py` now closes for this page. Only
  this page is graded that way; the other 23 architecture docs still rest on the
  fallback, and widening the list is owed on #3580.

- **2026-10-30 — bullet added (#3586).** The floor-record bullet now says which of
  the two floor terms can bind at all: a spread decides only above
  `2σ·sqrt((1/n)(1-1/n)/n)` at its own denominator, and the record's largest
  spread (0.071) sits under the 0.097 that is the narrowest floor this corpus's
  denominators produce, so at those values the binomial term alone decides and a
  refill buys provenance, not a different threshold. Filed because the
  `measured_at` entry below asks whether the record is current enough, which is
  the wrong question while one denominator decides everything: the comparator's
  `floor source:` line, the regenerated `note:` and
  `tests/test_architecture_coverage_doc_claims.py` now carry the same statement
  computed from the record and the run, so all four retire together.

- **2026-10-30 — stale.** Re-checked against `af268b481770`. Two `path:NNN` anchors had
  been overtaken by the code they cite — line 2055 of `eval/run_eval.py` stood where
  `main`'s baseline write is now, and line 1590 of `scripts/automod/gate.py` was the
  head of `_green_full_tests_data` rather than the rung's label assignment, which the
  #3143 skip-ceiling block had moved — and three quantities in the arms table's cells had moved: the
  supply-chain fixture set is 63 planted names since #3206, `substrate_fuzz` ships 60
  corpus tasks over its 8 domains, and `--arms` is declared by nine scripts rather
  than six. One path was named by its in-code attribute instead of its file's key: the
  bench corpus is `autoresearch.bench_dir`. The ceiling paragraph's "single artifact …
  a builder nobody can name" had been retired by the 2026-10-14 re-baseline, so it now
  reads as the dated measurement it was; the population veto itself is still standing
  (66 vs 52 on the 2026-10-29 nightly). Re-read and unchanged: all seventeen arm names
  against the seventeen `eval/*` arm directories, the sixteen presets and their kept-row
  counts against the runner's `ARMS` dict and the five tracked `compaction*.json`, the
  120-row arm-1 split (70/30/20, 0 dedupe), the eighteen canary scenarios and three
  controls, the 180 controls against 181 declared dependencies, the four tool-choice
  exit codes, and that no gate rung runs an eval but this one. Filed #3580 (a drifted
  anchor passes the doc-claims node), #3581 (the counts inside the arm cells are graded
  by nothing), #3582 (the flag-value guard covers one of nine declarers) and #3583 (the
  noise floor's `measured_at` is 2026-10-01 and is surfaced nowhere it is consumed).

- **2026-10-05 — row added (#2254).** `judge_self_preference` joined the table on the
  day its code landed, not the day it measured anything: the four-arm generator, the
  refusal and the report renderer exist and are tested (18 nodes), the ~200-call pass
  does not, so the row carries no number. Counted, not asserted: the table is fifteen
  rows and `eval/*` holds fifteen arm directories, read from the tree at this commit —
  the "thirteen rows" in the entry below is what that count was on 2026-10-01 and is
  left as written there, and `injection_canary` above it sits outside the alphabetical
  run for the same reason #2110's entry reports for the others.

- **2026-09-28 — created (#1699).** Inventory taken at `f7cf29f4`: the twelve
  arms then listed were `eval/`'s directories minus `baselines`, `measurements` and
  `__pycache__`, and the item's own figures had already drifted (it said 52
  scripts where `eval/` holds 65, and twelve arms where three of its fifteen
  directories are artifacts). Both roots were read from `app/paths.py` and
  `eval/run_eval.py` rather than from the item's prose.
- **2026-09-29 — stale.** Three pointers had moved and one reason had been
  overtaken: `eval/run_eval.py` writes its baseline at line 2055, not 1995; the
  supply-chain arm is driven by that module's `fixtures` command, not by the
  Python function whose name the row quoted in its place (#1792); and the
  live-tree bullet's "baseline written next to the run" predates the data-home
  move, so what the rung now does is fire on the candidate's diff and score the
  live tree's prompt surface (#1790). The table is thirteen rows — the twelve in
  the entry above is the count before `supply-chain` arrived with #1610 on
  2026-09-28 — and the citing-docs figure is twenty, not nineteen. Re-read from
  the tree and unchanged: all thirteen arm names against `eval/*`, every cited
  path, the 61 planted names / 180 controls / 0 false blocks the eval itself
  reports, the 181 declared dependencies, and the four tool-choice exit codes.
  `scripts/eval_trend_stats.py`'s `--help` named the repo copy as the default
  root where this doc named the data root; the code had always backed the doc, and
  #1791 fixed the string, which now names `app.paths.EVAL_BASELINES_DIR` and the
  `LLOYD_ROOT` override instead.
- **2026-09-29 — §Arms that are flag values added (#1787).**
  `architecture/context-window.md` delegated two "ships off until compared"
  flags to this doc, and this doc named none of the arms involved: greps for
  `summary_persisted`, `memory_flush`, `persist_summary` and `summary_legacy`
  over this file returned 0 hits, and its single "compact" hit is the
  tracked-baseline filename list under §Two roots — a pin, not an arm. The
  fifteen presets, the kept-row counts and the paired deltas came from the
  runner's `ARMS` dict and the three `compaction*.json` baselines, not from that
  doc's prose. That matters for one figure in the item itself: it asked to have
  the pair recorded as "the uncompared pair behind the two config.yaml flags",
  and on the tree they are not — `eval/baselines/compaction-summary-arms-2026-09-25.json`
  carries twelve kept rows per arm and a `paired_vs_summary_legacy` block, and
  `eval/measurements/compaction-summary-arms-2026-09-25.md` ruled both flags
  stay off. What is unmeasured is D2's cross-turn reuse question, which no
  preset in `ARMS` can ask.
