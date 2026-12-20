# prefetch follow-up focus arm: the 2026-11-27 A/B, published from #4296's ledger row

**Decision status: ADOPTED — `prefetch.followup.focus_legs` ships `true`.**
The ruling was made on 2026-12-20 by the run recorded under
"The re-run that adopted it" below: the rule #4296 carries was satisfied on both target
rates, and the adoption's provenance is that 2026-12-20T07:15Z run, not `a729e8dfe` — the
commit that published these figures while recording the same ruling as OWED. Its own sha
cannot appear inside the commit that carries it, so this file names the handle instead:
round `SM_20261220_070138`, whose commit carries `#5326`, which
`git log --format=%h -1 --grep '#5326'` resolves to the landing commit. The bound is recorded with the ruling, not after it: the rule's third
clause passed vacuously at this n, so the adoption rests on the two target rates alone.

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

## The rule these numbers are judged against

Recorded on #4296 as the owed entry of 2026-11-26T23:37:14:

> The adoption ruling on those numbers: set `prefetch.followup.focus_legs: true` ...
> in its own commit iff focus > raw on the facts target rate AND on the now-scoreable
> skills target rate AND no must-be-empty case got worse; otherwise leave it false and
> close THIS item `rejected` citing that file.

## The re-run that adopted it

- **Run:** 2026-12-20T07:15:27Z (2026-12-19 23:15 PST), by round `SM_20261220_070138`,
  executed in the live checkout at that round's base `a729e8dfe` (the tree whose
  `skills/` and data home the runner is meant to read), over the live fact store and the
  live skill inventory: `eval/run_prefetch_followup_eval.py --arm raw,focus`, exit 0.
  Reproduced in the same tree thirteen minutes earlier, at 07:04Z, with the same table.
  `a729e8dfe` is where the run executed, not what adopted anything: that commit's own
  status line — the one this section replaces — recorded this ruling as OWED.
- **Outcome:** the table above reproduced exactly — facts target 0/3=0.00 (`raw`) vs
  2/3=0.67 (`focus`), skills target 8/9=0.89 vs 9/9=1.00, and the must-be-empty
  outcomes unchanged across the arms at 0/2 facts and 0/1 skills. All three clauses of
  the rule therefore hold on a fresh run, and the key flipped to `true`.
- **Where a re-runner will be fooled:** run this from the live checkout, not from an
  automod worktree. `app.paths` anchors to the tree it is started in, so in a worktree
  `SESSIONS_DIR` and `VAULT_DERIVED_ROOT` land in that worktree's own `.lloyd-data`,
  which does not exist yet — measured in `SM_20261220_070138`'s own worktree on
  2026-12-20: the same command exited 0 with a well-formed table in which the facts leg
  returned NOTHING for all five facts cases, so both arms scored 0/3 targets and both
  must-be-empty cases scored 2/2 correct. That is a clean-looking, fully wrong A/B: the
  skills half of it is still real (the inventory is read from the checked-out `skills/`,
  and it came back 8/9 vs 9/9 exactly as here), and only the facts half is empty, so the
  row that disagrees with this file is the one to distrust. The round that adopted this
  ran it in both trees for exactly that reason and ruled on the live-checkout run.
- **What this run does NOT settle: the third clause is vacuous at this n.** Both arms
  earned 0/2 facts and 0/1 skills on the must-be-empty cases, so "no must-be-empty case
  got worse" cannot be falsified by this corpus — no arm can make those cases worse or
  better, because none of them can get them right. The adoption consequently rests on
  the two target rates alone, on 3 facts targets and 9 skills targets. That is the
  bound on this decision, and a later reader who thinks 12 cases is too few to ship a
  retrieval default should say so against this line, not against the table.
- **What the run also cannot show:** per-case rows. The runner prints its table and,
  until #5326, `--json` crashed before printing rows at all (`json.dumps` over a row's
  raw skills return, which carries a `PosixPath`), so the deciding evidence for a
  single case is still not on disk. Measured in that same tree at 2026-12-20T07:02Z:
  `--arm raw,focus --json` exited 1 with 0 bytes on stdout and
  `TypeError: Object of type PosixPath is not JSON serializable` on stderr, while the
  identical command without `--json` completed. #5326 fixed the `--json` path in the same
  commit as the flip; a re-run from here can record rows.

## Provenance, and what this file is not

- **Transcription, not a re-run (the 2026-11-27 figures).** That run: #4296's owed-check job, on
  the live tree at HEAD `c1c64834`, twice on 2026-11-27 (19:07 and 19:12 PST),
  byte-identical. The scorer fix that made the skills arm scoreable is `7089e156`
  (round SM_20261122_152339, settled 2026-11-22T15:47:05Z). The runner printed its
  table and opened no file handle, so the run wrote nothing at the time, and the four
  figures above were transcribed from the `owed_settled` evidence on
  `~/obsidian/backlog/4296-adopt-or-reject-prefetch-followup-focus-legs-on-th.md`
  (entry timestamped 2026-11-28T03:11:40.362130). For #5325 that was the only option:
  it was a doc-only round with no tree to run in.
- **The 2026-12-20 figures above are a fresh run**, not a transcription, and they are
  what the adoption is ruled on. The claim that only an owed-check job can produce one
  was false as applied to a code round: `tests/conftest.py` refuses the *pytest suite*
  against `~/lloyd`, and this is not the suite — it is the runner. What IS true is the
  narrower thing that claim was fumbling at: the runner has to run in the live checkout,
  because the data home it reads is the one anchored to its own tree. See
  "Where a re-runner will be fooled" above.
- **Per-case rows were never recorded**, only these aggregates. A later reader
  cannot re-derive a single case's hit from this file, and must not cite it as
  though a case-level trace exists.
- **n is small on purpose and on a budget:** 3 facts targets and 1 skills
  must-be-empty case. That bounds what the table can settle, and the bound is now
  stated beside the decision it bounds.

## What this ruling left open

Between 2026-11-28 and #5325 the deciding numbers existed only as a ledger row on a
closed item — invisible to `config.yaml`, to `tests/test_prefetch.py`, and to
`architecture/subliminal.md`, all three of which carried the shipped `false`. That gap
is closed: the config comment, the architecture page and the four pinning test files
moved in the same commit as the key.

What is still owed, and this file does not decide it:

1. **Whether this n is enough.** Three facts targets and a single skills
   must-be-empty case deciding a shipped retrieval default is a judgement, not a
   check, and the owed-check job makes it — recorded there, on the basis stated above
   (the two target rates, with the third clause vacuous).
2. **Post-landing confirmation on live turns** that a short follow-up actually
   retrieves the expected fact and skill now that the arm is on. No pre-landing
   mechanism can show that.
3. A ledger note on #4296 (`status: done`) citing this round's landing commit, so the
   item whose rule was applied carries the record that it was. A round cannot write that
   row.

Written by #5325 on round SM_20261220_042207 (base `df15ea313`); the 2026-12-20
adoption above was written by #5326 on round SM_20261220_070138 (base `a729e8dfe`). The
config comment
over `prefetch.followup.focus_legs` points here, and
`tests/test_config_measurement_paths_exist.py` pins that this file carries the four
figures above and that its decision status says adopted.
