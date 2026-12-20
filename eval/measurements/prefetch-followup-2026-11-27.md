# prefetch follow-up focus arm: the 2026-11-27 A/B, published from #4296's ledger row

**Decision status: `prefetch.followup.focus_legs` still ships `false`, and the
adopt-or-reject ruling on these numbers is OWED to #4296's owed-check.** This file
publishes the numbers the arm was parked for. It does not make the ruling — #5325
wrote it for that reason, and no round was allowed to guess at the flip.

## What was measured

`prefetch.followup.focus_legs` (#4032) hands the facts and skills legs a
focus-enriched query on a SHORT follow-up instead of the raw message. The A/B scores
both arms of `eval/run_prefetch_followup_eval.py` over
`eval/prefetch_followup_queries.yaml` — 12 multi-turn cases, each a prefix plus a
short follow-up, scored against the live fact store and the live skill inventory:

    .venvs/lloyd/bin/python eval/run_prefetch_followup_eval.py --arm raw,focus

The runner's flag is the singular `--arm` with `dest="arms"` (#4394); the plural
spelling both prose cites carried until then exits 2 and buys no numbers.

| measure | `raw` arm | `focus` arm |
|---|---|---|
| facts target rate | 0/3=0.00 | 2/3=0.67 |
| skills target rate | 8/9=0.89 | 9/9=1.00 |
| facts must-be-empty (case outcomes) | 0/2 | 0/2 |
| skills must-be-empty (case outcome) | 0/1 | 0/1 |

**The two must-be-empty lines are case outcomes, not rates.** The denominator is the
whole corpus slice, so `0/2` means neither arm made either case correct, not "40%
confidence". Reading them off the corpus (`eval/prefetch_followup_queries.yaml`): 3
cases carry `expect_entities`, 9 carry `expect_skills`, `leave-it-empty` flags both
must-be-empty legs and `nascent-you-know-empty` flags the facts leg only — which is
where the 3, 9, 2 and 1 come from. The recorded outcome, in the runner's own words,
was that must-be-empty behaviour was **identical across the arms**: `leave-it-empty`
missed on the facts leg and on the skills leg in both arms, `nascent-you-know-empty`
missed on the facts leg in both arms. Identical here means no case got worse and no
case got better: on a follow-up the facts leg comes back WRONG rather than empty
(`_extract_entities_from_query` fuzzy-matches `one` onto Checkmate-in-One / Capital
One with no score floor before the block renders), so neither arm was able to return
the correct nothing. The skills must-be-empty measure is n=1 — one case outcome, and
#4296's own owed entry says to record it that way rather than as a rate.

## Provenance, and what this file is not

- **Run:** #4296's owed-check job, on the live tree at HEAD `c1c64834`, twice on
  2026-11-27 (19:07 and 19:12 PST), byte-identical. The scorer fix that made the
  skills arm scoreable is `7089e156` (round SM_20261122_152339, settled
  2026-11-22T15:47:05Z).
- **Transcription, not a re-run:** the runner prints its table and opens no file
  handle, so the run wrote nothing at the time. The four figures above are
  transcribed from the `owed_settled` evidence on
  `~/obsidian/backlog/4296-adopt-or-reject-prefetch-followup-focus-legs-on-th.md`
  (entry timestamped 2026-11-28T03:11:40.362130). Nothing here was re-measured for
  #5325: `tests/conftest.py` refuses the suite against `~/lloyd`, and the A/B needs
  the live stores, so only the owed-check job can produce a fresh run.
- **Per-case rows were never recorded**, only these aggregates. A later reader
  cannot re-derive a single case's hit from this file, and must not cite it as
  though a case-level trace exists.
- **n is small on purpose and on a budget:** 3 facts targets and 1 skills
  must-be-empty case. That bounds what the table can settle, which is the ruling's
  problem, not this file's.

## The rule these numbers are judged against

Recorded on #4296 as the owed entry of 2026-11-26T23:37:14:

> The adoption ruling on those numbers: set `prefetch.followup.focus_legs: true` ...
> in its own commit iff focus > raw on the facts target rate AND on the now-scoreable
> skills target rate AND no must-be-empty case got worse; otherwise leave it false and
> close THIS item `rejected` citing that file.

Judged on the recorded figures, all three clauses hold: facts 0.67 > 0.00, skills
1.00 > 0.89, and no must-be-empty case got worse. Neither branch of that rule ever
fired. #4296 is `status: done`, not `rejected`, and no commit set the key; both
`owed_settled` entries on it carry `outcome: ruling` while neither one rules. So
between 2026-11-28 and this file the deciding numbers existed only as a ledger row on
a closed item — invisible to `config.yaml`, to `tests/test_prefetch.py`, and to
`architecture/subliminal.md`, all three of which carry the shipped `false`.

## Still owed

1. **The ruling.** Re-run `eval/run_prefetch_followup_eval.py --arm raw,focus`
   against the live stores and apply the rule above in its own commit: flip the key to
   `true` only if the fresh numbers still satisfy every clause, otherwise record the
   rejection reason here. If it flips, `tests/test_prefetch.py` (`shipped ... is
   False` and the two `followup_focus_legs_enabled() is False` assertions), the
   `architecture/subliminal.md` anchor block and
   `tests/test_architecture_coverage_doc_claims.py`'s `_FOCUS_LEGS_ANCHOR =
   "followup.focus_legs: false"` all move in that same commit — not in a round that
   only wants the numbers published.
2. **Whether this n is enough.** Three facts targets and a single skills
   must-be-empty case deciding a shipped retrieval default is a judgement, not a
   check, and the owed-check job makes it. A rejection recorded here is a good
   outcome; an unexplained `false` is the state this file exists to end.

Written by #5325 on round SM_20261220_042207 (base `df15ea313`). The config comment
over `prefetch.followup.focus_legs` points here, and
`tests/test_config_measurement_paths_exist.py` pins that this file carries the four
figures above.
