# Observation compression: the budget frontier — 2026-12-02

Published from `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-frontier-48-k0-2026-11-26.jsonl`: 432 scored records over 48 pinned row(s), 3 compressor(s) x 3 budget(s), at a stipulated agreement floor of 0.9. Every figure below is `aggregate()`'s reading of those records — the same call `score` prints from — so re-running `report` on the same JSONL reproduces this file byte for byte.

- Corpus: `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` — 11,646,966 bytes
- Engine route(s): `completions:prompt_logprobs:enable_thinking=false`
- Readout shape: prompt_logprobs: 0, top_k=0, kl_first_position null
- no per-request numeric logprob is stable on this route: `prompt_logprobs: 0` returns the served token's own entry, whose `rank` is the candidate's, so `kl_first_position` is null on every row and only the ΔCE averages and the action agreement rates are published as figures
- Agreement floor provenance: **STIPULATED, not measured.** The agreement floor was not measured: this record holds no repeat of any arm, and the full-arm self-consistency spread item 4507 measured off it is in nats, a different quantity from a rate, so no spread of agreement exists to derive a floor from. 0.9 is adopted here as the bar meaning nine of ten scored rows must keep the recorded next action
  The evidence for that is this artifact's own shape: 432 record(s) over 432 distinct `(row_id, compressor, budget)` cell(s), max multiplicity 1, so it holds no repeat of any arm that a spread of agreement could be taken from.

## Pinned rows (48)

Each id the run scored, against the corpus file it was cut from and that file's
byte size. An id with no file named beside it is not re-checkable, and both
numbers together are what disambiguate the corpora that share a directory.

| row id | corpus | corpus bytes |
| --- | --- | --- |
| `20260924_163447_iv8a90#chatcmpl-tool-b367cdaf21280426` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260925_071328_iva886#chatcmpl-tool-a3148085b8d8170c` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260925_142833_iv8a52#chatcmpl-tool-8b66ee09b85a549f` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260925_175628_ivaf2d#chatcmpl-tool-aa00ae3ba28949bf` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260926_092023_iv7136#chatcmpl-tool-901123f3521a3c4b` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260926_092023_iv7136#chatcmpl-tool-ad11ebc057183e07` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260926_094011_ivb917#chatcmpl-tool-bf17169b82a0a371` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260926_154014_ivc092#chatcmpl-tool-a8531fc2466dddb5` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260926_154014_ivc092#chatcmpl-tool-adaa5457d22c4850` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260927_091533_iv85b6#chatcmpl-tool-bcfb5b1ecd076b32` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260927_144519_iv13dc#chatcmpl-tool-9a1961d794223f86` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260927_194128_iv341a#chatcmpl-tool-88864f80b5076b8e` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260927_194128_iv341a#chatcmpl-tool-99f5c82db684b29c` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260927_194128_iv341a#chatcmpl-tool-b3cc87d57d015590` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260927_210557_iv29a1#chatcmpl-tool-8f3cd31d4a284a98` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260928_075436_iv94a3#chatcmpl-tool-99165952d3a1f1fa` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260928_095303_iv6351#chatcmpl-tool-bb43c04aa6754ecf` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260928_171625_ivb293#chatcmpl-tool-aa1265d1dc25a607` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260928_195400_ivcfc5#chatcmpl-tool-83941eaced461b9c` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260928_195400_ivcfc5#chatcmpl-tool-a863f95a917f8f8e` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260929_220719_iv93c2#chatcmpl-tool-af61380fa74f9952` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260930_084720_iv4a58#chatcmpl-tool-871ffefeb8fea31f` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260930_190551_iv3164#chatcmpl-tool-a0578cf41a527a1c` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260930_190551_iv3164#chatcmpl-tool-acafe4aee2059fd6` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20260930_190551_iv3164#chatcmpl-tool-b83a05775eab327d` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261001_083229_ivaf6c#chatcmpl-tool-8a3dfe8b98049d61` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261001_083229_ivaf6c#chatcmpl-tool-8e0d02e56ab88ab4` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261001_083229_ivaf6c#chatcmpl-tool-8e0eac2dda3fbb11` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261001_100449_iv10cd#chatcmpl-tool-817d90de82abe628` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261001_214646_iv87df#chatcmpl-tool-b5b1436f71f7b24f` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261006_115914_iv81d7#chatcmpl-tool-85243a151e2434cf` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261006_120047_ivc344#chatcmpl-tool-9c62e2eaf77b0e1a` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261006_160510_ivfa22#chatcmpl-tool-804270880641e4ba` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261006_160510_ivfa22#chatcmpl-tool-96850f7a68b73b8f` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261006_160510_ivfa22#chatcmpl-tool-b401c97bc1ce3ba5` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261008_193500_iva1eb#chatcmpl-tool-bc1997d189885970` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261009_015419_ivd9d0#chatcmpl-tool-a0b6f5e8c7c28e54` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261009_015419_ivd9d0#chatcmpl-tool-a749daa52ed81ea0` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261009_015419_ivd9d0#chatcmpl-tool-aade1fd8bf5dfe28` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261009_015419_ivd9d0#chatcmpl-tool-afe4f823fe59e6a2` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261009_094132_iv4891#chatcmpl-tool-a20528a8b4ba7d9f` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261009_094822_ivf60e#chatcmpl-tool-8bf27fd427afe346` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261009_094822_ivf60e#chatcmpl-tool-b50625bae5f99ead` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261009_094822_ivf60e#chatcmpl-tool-bcd0438ef1319831` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261010_073702_iv1cf3#chatcmpl-tool-971dfae5e633c504` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261010_181520_ivcc30#chatcmpl-tool-b28284395696aab2` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261011_190509_iv4bbe#chatcmpl-tool-9ab885a3cc286412` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |
| `20261012_083357_iv7742#chatcmpl-tool-983c9008127b1228` | `/home/alansrobotlab/lloyd-data/eval-out/obs-comp-corpus-200rows.yaml` | 11,646,966 |

## Harvest skips

The four buckets `HarvestSkips.as_dict()` prints. A bucket with no tally
prints as a named gap and never as 0, because 0 is the claim that the harvest
skipped nothing.

- Tally source: none. `report` was given no harvest tally, so this section publishes no count for any bucket and claims no harvest ran.
- no_sidecar GAP (no count reported by the harvest run)
- below_min_bytes GAP (no count reported by the harvest run)
- no_tool_name GAP (no count reported by the harvest run)
- no_next_action GAP (no count reported by the harvest run)

## Span alignment routes

span routes over valid rows: token_text=432

The route decided which window was scored; a cell scored by the estimated
route is the weaker measurement, which is why the tally is published above
the verdicts and not in a footnote.

## Frontier

`preserves the action` means that cell's next-action agreement against the
full arm reached a STIPULATED floor of 0.9 — a bar this publication adopted, not a spread it measured, so clearing it is a comparison against an unmeasured threshold (see the provenance line above). Budgets are matched per arm by chars, so
`beats rung4_truncate` is the matched-budget question: no worse agreement at every
shared budget, and on a tie a better ΔCE and no more of the observation kept.

- rung4_truncate: no budget reached the stipulated floor 0.9
- extractive: no budget reached the stipulated floor 0.9
- summary: no budget reached the stipulated floor 0.9
- extractive: beats rung4_truncate at matched budget: True
- summary: beats rung4_truncate at matched budget: True
- no cell in this run reached the agreement floor, so every `beats rung4_truncate` verdict above is ΔCE at an agreement tie and none of them says a compression preserved the recorded action

## Per-budget cells

`ΔCE mean` is the candidate arm's action-span cross-entropy minus the full
arm's, nats per span token; positive means the compressed observation made
the recorded action harder. `no-op rows` counts the rows whose compressed
arm kept every byte — there the arm measured the observation it was handed,
not a compression — and `declines` and `undecidable` are the rows with no
comparable decision, which are excluded from the agreement rate.

- rung4_truncate budget 0.10: ΔCE mean +0.1598 nats, agreement 0.000, valid 48/48, invalid 0, declines 41, undecidable 47, no-op rows 0/48, KL@1 n/a, mean retained 276 chars (prompt_logprobs: 0, top_k=0, kl_first_position null)
- rung4_truncate budget 0.25: ΔCE mean +0.1670 nats, agreement 0.000, valid 48/48, invalid 0, declines 41, undecidable 47, no-op rows 0/48, KL@1 n/a, mean retained 276 chars (prompt_logprobs: 0, top_k=0, kl_first_position null)
- rung4_truncate budget 0.50: ΔCE mean +0.1730 nats, agreement 0.000, valid 48/48, invalid 0, declines 41, undecidable 46, no-op rows 0/48, KL@1 n/a, mean retained 276 chars (prompt_logprobs: 0, top_k=0, kl_first_position null)
- extractive budget 0.10: ΔCE mean +0.0670 nats, agreement 0.000, valid 48/48, invalid 0, declines 41, undecidable 46, no-op rows 0/48, KL@1 n/a, mean retained 3186 chars (prompt_logprobs: 0, top_k=0, kl_first_position null)
- extractive budget 0.25: ΔCE mean +0.0842 nats, agreement 0.000, valid 48/48, invalid 0, declines 41, undecidable 46, no-op rows 0/48, KL@1 n/a, mean retained 7964 chars (prompt_logprobs: 0, top_k=0, kl_first_position null)
- extractive budget 0.50: ΔCE mean +0.0755 nats, agreement 0.000, valid 48/48, invalid 0, declines 41, undecidable 47, no-op rows 0/48, KL@1 n/a, mean retained 15928 chars (prompt_logprobs: 0, top_k=0, kl_first_position null)
- summary budget 0.10: ΔCE mean +0.0549 nats, agreement 0.000, valid 48/48, invalid 0, declines 41, undecidable 47, no-op rows 0/48, KL@1 n/a, mean retained 1957 chars (prompt_logprobs: 0, top_k=0, kl_first_position null)
- summary budget 0.25: ΔCE mean +0.0503 nats, agreement 0.000, valid 48/48, invalid 0, declines 41, undecidable 46, no-op rows 0/48, KL@1 n/a, mean retained 3146 chars (prompt_logprobs: 0, top_k=0, kl_first_position null)
- summary budget 0.50: ΔCE mean +0.0387 nats, agreement 0.000, valid 48/48, invalid 0, declines 41, undecidable 44, no-op rows 0/48, KL@1 n/a, mean retained 3977 chars (prompt_logprobs: 0, top_k=0, kl_first_position null)

## Reproduce

```
eval/run_observation_compression_eval.py score --corpus <corpus.yaml> \
    --compressor <name> --budget <frac> --out <run.jsonl>   # once per arm
eval/run_observation_compression_eval.py harvest --out <corpus.yaml> \
    --skips-out <skips.json>   # the JSON tally `report --skips` reads
    # No hand-written tally: the flag writes that file (#4738). A note
    # prints a skip count only beside the harvest run it names as its
    # tally source, and a named gap for every bucket that tally omits.
eval/run_observation_compression_eval.py report --run <run.jsonl> \
    --corpus <corpus.yaml> --floor 0.9 --floor-stipulated 'The agreement floor was not measured: this record holds no repeat of any arm, and the full-arm self-consistency spread item 4507 measured off it is in nats, a different quantity from a rate, so no spread of agreement exists to derive a floor from. 0.9 is adopted here as the bar meaning nine of ten scored rows must keep the recorded next action'
```
