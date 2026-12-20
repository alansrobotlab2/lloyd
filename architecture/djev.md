---
segment: architecture
relations:
  related-to:
  - architecture/tools.md
  - architecture/infrastructure.md
  - architecture/vllm.md
  - architecture/backlog.md
  - architecture/knowledge-graph.md
  - architecture/memory.md
  - architecture/index.md
  - architecture/harness.md
  - architecture/retrieval.md
  - architecture/voice.md
tags: [architecture, lloyd, djev, decisions, calibration]
summary: GPU 2's structured-decision engine — how it is served, its wire
  protocol, the one client, three tools, the recall ranker, the schema
  registry, four shadow seams, the voice addressee gate, and the measurements
  that say rank with it and do not gate on it.
type: reference
status: implemented
date: 2026-12-20
---

# djev — the structured-decision engine on GPU 2

DiffusionGemma 26B-A4B NVFP4 (`github.com/mmastrac/djev-spark`) serves Jev's
`POST :8011/v1/systemone`. That endpoint answers typed questions read off one
diffusion canvas: yes/no (`noul`), one-of-N (`choice`) and an ordered scale
(`score`). It replaced the Qwen3.6 secondary on 2026-09-20 and was wired into
Lloyd the same day.

**GPU 1 runs at 100% utilization. GPU 2 sits at 0%** with 23.7 GiB of weights
loaded. Every decision moved here is pure throughput. One read costs ~40 ms
plus ~0.25 ms per prompt token. A call from this client takes one read or
four, and the first live rows' latency says it is usually four (§3.3).

It is **not a chat slot**. It is absent from `models:` and from
`resolve_model_alias`, the model dropdown has never heard of it, and nothing
routes a turn to it. That stays true.

```
 GPU 2 · RTX 3090 · 24 GiB · SM86        supervisord program agent-djev (autostart=false;
 ┌─────────────────────────────────┐     server.py starts/stops it from djev.enabled)
 │ vLLM + djev overlay      :8010  │ ◀── Mission Control engine card (/metrics)
 │ DiffusionGemma 26B-A4B NVFP4    │
 └────────────────▲────────────────┘
                  │ completions with logprobs
 ┌────────────────┴────────────────┐
 │ structured_server.py     :8011  │  POST /v1/systemone · GET /health
 └────────────────▲────────────────┘
                  │
      app/djev.py — the one client: ask · ask_sync · rank; None on any failure
        ▲                 ▲                      ▲                       ▲
 agent_mcp/djev.py   agent_mcp/vault.py     app/djev_shadow.py      voice/addressee.py
 djev_rank           RECALL_RERANKER="djev" bounded queue → worker  enforce: P(addressed)
 djev_decide         orders every recall    → shadow.jsonl          ≥ 0.7, else drop
 djev_status         (§8.1); cross-encoder     ▲      ▲      ▲      ▲  (§6.5, the one gate)
 (the model's        is the fallback        rerank dedupe entity action_review
  own calls, §9.1)                          (dark  (aggr.) (sweep) (backend,
                                            §6.1)                  worker turns)

 eval/djev/schemas.py   frozen question shapes, floors, thresholds, gate_ready
 eval/djev/replay.py    calibration against recorded corpora, and the eval replay
 eval/djev/calibration_ladder.py   what a yes/no schema must pass before it may gate
```

---

## 1. What it is for, and the line

Measured on 2026-09-20 over 40 labelled pairs, four framings of one question:

| framing | AUC | acc@0.5 | best acc | optimal threshold |
|---|---|---|---|---|
| `choice`, "distinct" listed first | **0.833** | 0.80 | 0.82 | 0.39 |
| `choice`, "related" listed first | 0.795 | 0.50 | 0.75 | **0.03** |
| `choice`, mean of both orders | 0.815 | 0.53 | 0.80 | 0.30 |
| `noul` (no option list at all) | 0.723 | 0.50 | 0.55 | **0.01** |

Order bias |P_A − P_B|: mean **0.324**, max **0.851**. Re-measured on 200 pairs
of `cluster_judgments.jsonl` the same day: mean **0.245**, max **0.947**.

Four rules follow. This tree gets every one of them wrong when it reasons
instead of measuring:

1. **Ranking is trustworthy; the probability attached to it is not.** AUC holds
   across every framing, so the *ordering* is real signal. The number attached
   to it moves by a third from a cosmetic change, and each framing has its own
   optimal cutoff. **A fixed 0.5 threshold is meaningless.** `config.yaml`'s
   `djev:` block said "calibrated probabilities" until this landed. It now says
   "self-consistent scores", because the measurement contradicts the first.
2. **Order-averaging is not the fix.** It lands between the two arms (AUC 0.815)
   and `acc@0.5` stays 0.53. The fix is a threshold measured per schema, with
   the schema frozen once calibrated, **option order included**.
   `eval/djev/schemas.py` holds a hash over the question JSON with key order
   preserved, and `Schema.check()` raises `SchemaDrift` when a rewording
   outlives the number measured under it. That is a test, not a convention
   (`tests/test_djev_schemas.py`).
3. **`noul` is not automatically safer than `choice`.** The yes/no form has no
   option list to order, and it measured *worst*. Pick framings by measurement.
4. **So ranking, ordering and shortlisting are safe today, and a yes/no gate
   ships with a calibrated threshold or not at all.** No registry schema
   gates anything: `Schema.gate_ready` is False on all six, and each carries a
   `gate_blocked_reason`.

**One production path does gate on djev, outside the registry**: the voice
addressee judge (§6.5, 2026-09-24). Past the short follow-up window of a voice
conversation it drops an utterance whose P(addressed) is under a fixed 0.7. It
was measured on 46 labelled cases, not on the ladder §9.4 describes, and its
question lives in its own module rather than in `eval/djev/schemas.py`. What
makes it tolerable is its direction: a `None` or a "no" is a drop, which is
what that zone did before djev existed.

---

## 2. Serving

### 2.1 The engine

| | |
|---|---|
| Model | `nvidia-diffusiongemma-26B-A4B-it-NVFP4`, under `agent-services/llm/models/` |
| Upstream | `agent-services/llm/djev-spark` (github.com/mmastrac/djev-spark): the vLLM overlay and `server/structured_server.py` |
| venv | `.venvs/vllm-djev`: a stock vLLM nightly plus the overlay's nine Python files. Built by `agent-services/setup/setup-djev.sh`, which replaces upstream's Dockerfile and runs its three safety checks |
| Start script | `agent-services/bin/start-djev.sh`: upstream's `entrypoint.sh` adapted from a DGX Spark to a discrete 24 GiB card |
| Program | `agent-djev` in `agent-services/supervisor/conf.d/agent-djev.conf` |
| Ports | `:8010` vLLM (OpenAI API + `/metrics`), `:8011` structured decisions, `5300` vLLM's internal ZMQ port (moved so it cannot collide with the primary's default) |
| Logs | `~/lloyd-data/logs/services/agent-djev.log`, `.err` |

**Why an SM86 card can serve NVFP4 at all.** `hf_quant_config.json` excludes
`lm_head`, `*self_attn*`, `*mlp*` and `*router*`. Only the 128 routed experts
are 4-bit, and everything else stays BF16. vLLM serves that through the NVFP4
**Marlin W4A16** path, which gates at capability 75 and supports exactly this
checkpoint's group size of 16. The Blackwell-only CUTLASS and FlashInfer MoE
backends reject themselves on capability, and selection falls through to
Marlin. It is weight-only: the weights unpack to 16-bit for the GEMM, so it is
slower than native FP4 but numerically the same weights. FlashInfer is
deliberately not installed, because its MoE backends sit ahead of Marlin in the
selection order.

### 2.2 How it runs

`start-djev.sh` runs three things:

1. **vLLM** on `:8010`, with the overlay's `--diffusion-config
   '{"canvas_length": 128}'`. The canvas width bounds the answer template and
   any thought block. `--override-generation-config '{"max_new_tokens": null}'`
   lets the canvas, not a generation cap, bound a read. `--enable-prefix-caching`
   and `--max-logprobs 32` are required by the structured reads.
2. **The structured server** on port `:8011`, in a loop that restarts it whenever it
   exits. Its code can then be reloaded without restarting vLLM, which is the
   expensive half. Only vLLM exiting ends the script.
3. **A detached warm-up read.** It absorbs the ~1 s Triton JIT of two logprob
   kernels that happens on the first structured read after boot and never
   again. The first caller after a restart is usually a shadow row, so without
   it the spike would land in the latency distribution the seams are judged on.

A **VRAM preflight** refuses to start unless the card has room for the weights
(measured from the safetensors on disk), a KV floor, the sampler transient and
overhead. When it refuses, it prints what is on the card. `start-secondary.sh`
carried the reciprocal from #1316, and both read free and total memory from one
helper, `agent-services/bin/gpu-mem.sh`, so the two guards cannot disagree about
one card. What they do on an **unreadable** card differs on purpose: djev refuses,
because an unread card is not evidence of a free one and this is the live ranker;
the secondary warns and boots anyway, because that slot is optional
(`secondary_enabled: false` is the designed state) and a dead driver must not
become an engine outage.

**The tuning knobs live in the program's `environment=`**, not in
config.yaml. A few more (`EXTRA_ARGS` = `--async-scheduling`, `KV_CACHE_GB`,
`MAX_NUM_BATCHED_TOKENS`, `OVERHEAD_MIB`, `MIN_KV_MIB`, `WAIT_SECS`) exist only
as defaults in `start-djev.sh`, and the conf can override any of them. Two files that both claim to set an engine's context is how the
secondary's config and the model it served drifted apart on 2026-09-06.

| Knob | Value | Why not upstream's |
|---|---|---|
| `GPU` | `2` | `CUDA_DEVICE_ORDER=PCI_BUS_ID` is mandatory, or index 2 lands on another card |
| `BATCH_INVARIANT` | `1` | the only measured config whose production-shaped (seeded) reads repeat exactly: 0.0000 nats against up to 2.17 on the Marlin incumbent, at +26 ms recall p50 (547.5 ms, under the 550 ceiling). Shipped 2026-09-24; `eval/djev/kernel_bisect_2026-09-24.md` (#1361) |
| `MAX_MODEL_LEN` | `81920` | the largest context BATCH_INVARIANT=1 boots at (its kernels load 19.02 GiB of weights, leaving ~83.4k tokens of KV; 98304 and 131072 refuse). Production prompts to djev were all under 5,000 tokens when it shipped. Before BATCH_INVARIANT=1 it was 131072; vLLM's own measured ceiling on the incumbent kernels is 154 976. The full 262 144 needs 5.98 GiB of bf16 KV on top of 17.53 GiB of weights, against 23.6 GiB of card |
| `MAX_SEQS` | `1` | profiling materialises ~10 fp32 copies of `[MAX_SEQS × CANVAS, vocab]`, which is 40 GiB at upstream's 32×128 and 1.25 GiB at 1×128 |
| `CANVAS` | `128` | the served canvas width |
| `GPU_UTIL` | `0.97` | upstream's 0.40 is a fraction of a Spark's 121 GiB unified memory. On a 24 GiB card it would not hold the weights |
| `KV_CACHE_DTYPE` | `bfloat16` | the checkpoint asks for FP8 KV, which is SM89+. Ampere has none, and this is what makes the full window impossible |
| `ATTN` | `TRITON_ATTN` | |

**Widening `CANVAS` was measured and rejected (#1345, 2026-09-21).** The
checkpoint's own `config.json` says `canvas_length: 256`; 128 is served to save
the sampler transient.

- **A wider canvas boots only with the KV pool sized by hand.** vLLM's profiling
  under-reserves the transient: at 256 it gave KV 3.81 GiB and then OOMed in
  warm-up on one 256 MiB `[256 × vocab]` buffer.
- **KV also carries ~0.9 GiB of fixed sliding-window overhead.** 1 GiB serves
  ~4.7k tokens and 2 GiB ~53k.
- **What booted:**
  - 256: `KV_CACHE_GB=2` with `MAX_MODEL_LEN=49152` (splits at 65 rank rows);
  - 384: `--kv-cache-memory 1400000000` in `EXTRA_ARGS` with `MAX_MODEL_LEN=12288`
    (splits at 97). `KV_CACHE_GB` takes whole GiB only.
- **Why it was not worth it.** The recall eval over deeper pools found no gain:
  44 rows was +0.011 doc_hit (noise) for +0.22 s, and 92 rows was −0.115. The
  served width also changes djev's answers to an identical request (66/87
  identical between 256 and 384).

### 2.3 Switching it on and off

- **`djev.enabled` in config.yaml is the switch.** `server.py::_sync_llm_slots`
  starts or stops `agent-djev` to match it at backend boot. That is why the
  program is `autostart=false`: with `autostart=true`, supervisord would load
  17.6 GiB onto GPU 2 at every boot and the backend would kill it seconds
  later. Every process reads config.yaml once, at boot. The tools, the recall
  ranker and the `rerank` and `dedupe` seams live in the aggregator; the
  `action_review` seam lives in the backend; the addressee judge lives in
  `lloyd-agent-worker`. So to change it, edit the flag and run `round restart`
  (both legs), and restart `lloyd-agent-worker` for voice. A backend-only
  restart stops the engine while the aggregator keeps calling it and writing
  `djev: null` rows. The entity sweep picks the flag up on its next run.
- **GPU 2 holds djev or the secondary, never both.** `secondary_enabled` and
  `djev.enabled` are an either/or. With both true, `server.py` stops both
  programs and logs an ERROR — but that arbitrates the *config file*, not the
  card, so a start that bypasses the reconcile (a bare `supervisorctl start`, a
  hand-run script, an engine launched while a migration is mid-landing) still has
  to be caught at the card: since #1316 **both** `start-djev.sh` and
  `start-secondary.sh` refuse on their own VRAM check instead of only djev's.
- **`app/llm_slots.py::is_enabled("agent-djev")` is the one reader** for the
  boot reconcile, the client, the shadow recorder, the Services tab and the
  agent's own service view. Six surfaces disagreeing about the secondary is the
  failure that module exists to prevent. The dashboard card
  (`vllm_metrics.configured_engines`) reads the same flag directly. With the
  flag off, and both processes restarted, every client call returns `None`,
  every seam records nothing, and the card disappears.
- **A tuning change** is an edit to `agent-djev.conf`, then `supervisorctl
  reread` and `update`. `update` restarts a changed program itself, so a
  `restart` after it boots the engine a second time. Unlike the primary, djev is not a
  `round restart` leg. What waits on it is the recall (which falls back to the
  cross-encoder, §8.1) and the voice addressee zone (which drops, §6.5), so a
  restart costs speed and conversation reach, not correctness.
- **A worker turn may not restart or hand-boot it.** `start-djev.sh` is one of
  the supervised launchers `app/harness/service_control.py` refuses for
  background sessions (#1363), because hand-booting it with a bespoke
  environment is a production engine restart. A chat session is not refused.
- **An attended trial runs from an uncommitted `agent-djev.conf`.** The #1477
  upstream trial (§7.1) did exactly that and restored the committed conf byte
  for byte. The committed conf is what this section describes; `git status` on
  that file is the check that production is on it.

---

## 3. The wire protocol

### 3.1 The request

```json
{"model": "djev",
 "state": "The nightly backup job failed three times this week with a disk-full error on /mnt/backup.",
 "questions": {
   "urgent":   {"type": "noul",   "instructions": "Does this need attention today?"},
   "area":     {"type": "choice", "instructions": "Which area does this belong to?",
                "criteria": {"storage": "disks, backups, filesystems",
                             "network": "connectivity, DNS, routing",
                             "application": "application code and services"}},
   "severity": {"type": "score",  "instructions": "How severe is this?",
                "criteria": ["cosmetic", "minor", "major", "critical"]}}}
```

The `criteria` shape follows the type:

| Type | `criteria` | Answer `value` in the client |
|---|---|---|
| `noul` | optional `{"true": …, "false": …}` descriptions | P(yes) |
| `choice` | option name → description (or null). **Insertion order is what the model reads** | the chosen option's name |
| `score` | an **ordered** list of levels, worst first | the expected level index (0-based) |

Optional body keys the server accepts: `instructions` (context for every
question), `samples` (`"auto"` by default, or N), `auto_threshold`,
`auto_max`, `seed`, `steps`, `think` (a thought budget in tokens, 0–4096),
`ask`, `chunk_rows`, `chunk_prompt`, `sequential`. Per question: `depends_on`,
`ask_if` (`{id: [answers]}`, asked only when the answer matched; a skipped
answer comes back null) and `alone`. Lloyd uses `instructions`, `samples` and
`seed` and nothing else.

The same port also serves `/v1/chat/completions` (the same decision from an
OpenAI-shaped call) and `/v1/raw/chat/completions` (passed through to vLLM).
Lloyd uses neither.

### 3.2 The response

The server's answers, from that request (live, 2026-09-20):

```json
"answers": {
  "urgent":   {"type": "noul", "noul": 0.9608},
  "area":     {"type": "choice", "choice": "storage", "confidence": 0.9997,
               "probabilities": {"storage": 0.9997, "network": 0.0002, "application": 0.0001}},
  "severity": {"type": "score", "score": 2.046, "confidence": 0.9523,
               "legend": {"0": "cosmetic", "1": "minor", "2": "major", "3": "critical"},
               "probabilities": {"0": 0.0001, "1": 0.0007, "2": 0.9523, "3": 0.0469}}},
"usage": {"input_tokens": 176, "output_tokens": 17},
"diagnostics": {
  "chunks": [["urgent", "area", "severity"]],
  "samples": {"n": 4, "policy": {"mode": "auto", "max": 4, "threshold": 0.1, "extended": true}},
  "timing": {"total_ms": 156.3, "reads": 4},
  "questions": {"urgent":   {"label_mass": 0.801, "argmax_is_label": true},
                "area":     {"label_mass": 0.834, "argmax_is_label": true},
                "severity": {"label_mass": 0.975, "argmax_is_label": true}}}
```

Three things in that shape are traps, and the client exists partly to remove
them (§4):

- **`noul` returns P(yes) and nothing else**: no `confidence`, no
  `probabilities`.
- **`score` returns two different numbers.** `score` is the expected level
  index, and `confidence` is the modal probability. They answer different
  questions ("how severe" against "how sure").
- **The only honest confidence signal is one level down**, in
  `diagnostics.questions.<id>.label_mass`. That is how much of the model's
  probability landed on legal label tokens. The returned `probabilities` are
  renormalized over the label set regardless, so they always sum to 1 and look
  confident, even when 92–98% of the mass sat elsewhere.

### 3.3 Samples, chunks and latency

- **The server's default is `samples: "auto"`, and it is all or nothing.** It
  takes one read. If any question's first-read entropy is above
  `auto_threshold` 0.1, it takes `auto_max − 1` (3) more at once, so a chunk
  costs 1 read or 4. A caller that passes no `samples` gets that default; the
  recall ranker passes `samples=1` (§8.1), `agent_mcp/djev.py`'s `djev_rank`
  pins `samples=1` unconditionally (#3377), and `djev_decide` forwards a count
  only when the caller names one (§8.1).
  The call above took four reads in 156 ms, and the first live shadow rows
  have a median of ~160 ms for 1–3 questions. The ~40 ms figure in §7.1 is
  `samples=1`.
- **A schema whose answer template does not fit the 128-token canvas is split
  into chunks**, and each chunk is a separate shared context
  (`diagnostics.chunks`). **Answers from different chunks are not
  comparable.** The split is by template rows, not by question count, so where
  it falls depends on the ids and types. Measured with rank-shaped questions:
  34 → chunks of 33 and 1, 48 → 33 and 15, 64 → 33, 30 and 1. The client's
  `CANVAS_CHUNK_QUESTIONS` 32 is a conservative bound under that, and it
  refuses to sort a ranking the server split anyway. Since #2112 that refusal is
  `djev.CANVAS_SPLIT` and not `None`, so a caller can tell a split from an engine
  that never answered — until then the two were the same value, and the recall
  booked a split as an outage in its log and its toast. Nor is 32 a hand-written
  number any more: it is `SERVED_CANVAS_ROWS` (128, the conf's `CANVAS=`) over
  `CANVAS_ROWS_PER_RANK_QUESTION` (4), the two measurements above read from one
  place, so the ceiling moves with the declared canvas instead of with someone
  remembering to edit a second file.
- The same question moves with the request shape. `urgent` read `label_mass`
  0.80 beside two other questions, and 0.47 beside one. That is §7.3's rule
  showing up in a single example.

---

## 4. `app/djev.py` — the one client

It is stdlib at its core, on `urllib.request`, because the callers are hot
paths and leaves. The dedupe seam sits on the `backlog_write_task` write path
and the entity sweep runs outside the backend entirely; the rerank seam is on the
recall path but records nothing while djev is the ranker (§6.1).
`app/backlog_status.py` and `app/qmd_health.py` are the precedent.
httpx appears only behind the function-local import in `ask()`.

| Function | Returns |
|---|---|
| `ask_sync(state, questions, *, timeout=15, seam="", floor=None, samples=None, instructions=None, seed=None)` | `Answers` or `None` |
| `ask(...)` | the async twin, for callers already on the event loop. A tool handler calling `ask_sync` on the loop would block it for as long as the engine takes |
| `rank(query, candidates, *, timeout, seam="rank", floor, levels, chars=1200, samples=None, max_n=16)` | `[{index, score, label, confidence, label_mass, argmax_is_label, low_trust}]` best first, `[]` for no candidates, `CANVAS_SPLIT` for an answer the server split across chunks (§3.3), or `None` for no answer at all — the last two are the only two ways to get no ordering, and since #2112 they are different values. **Raises** `ValueError` above `max_n` candidates, and on a `max_n` past `CANVAS_CHUNK_QUESTIONS` (32). The recall ranker is the one caller that raises it to 32 (§8.1) |
| `rank_questions(candidates, levels)`, `rank_state(query, candidates, chars=1200)` | the question map (`c0`…`cN`) and canvas state a ranking sends, shared with the shadow seam |
| `enabled()`, `structured_url()` | the slot switch (through `llm_slots`) and `djev.structured_url` |
| `reachable(timeout=2)` | a live `GET /health`. Never called from `list_tools()` |
| `stats()` | call counts per outcome, and a 64-call latency ring per seam. Offline, and per process: the voice worker's `voice:addressee` ring is not visible from `djev_status` |
| `replay_env(path, arm, anchor)`, `replay_stats(path)` | the eval replay (§8.2): the environment one arm runs under, and what each arm reused, drew fresh or failed |

Constants: `DEFAULT_TIMEOUT_S` 15 (the server's own upstream read is 600 s and
has no 504, so this is the only bound on a wedged engine), `RANK_DEFAULT_N` 12,
`RANK_MAX_N` 16, `CANVAS_CHUNK_QUESTIONS` 32 — derived at import from
`SERVED_CANVAS_ROWS` 128 over `CANVAS_ROWS_PER_RANK_QUESTION` 4, the one place a
served canvas width is written, read by callers through `canvas_rows()` (§3.3) —
and `RANK_LEVELS` (`irrelevant`,
`tangential`, `partly answers it`, `directly answers it`). The levels are
ordered worst to best, because `score` is an expected value over the level
*index*. Reversing the list reverses every ranking silently.

**Three-valued, like `semantic_candidates`.** `ask` and `ask_sync` return
`None` on any failure: unreachable, non-200, malformed, empty, or the slot
switched off. Never `[]`, never an exception. (`rank` adds two cases of its
own: `[]` for no candidates, and `ValueError` above `max_n`.) A caller must be able to tell "djev had no opinion" from
"djev did not answer", because only the first is evidence. Every caller in the
tree treats `None` as "carry on unchanged".

**Every answer is normalized** into one `Answer`, whatever its type:

| Field | Meaning |
|---|---|
| `value` | P(yes) for `noul`, the option name for `choice`, the expected level for `score` |
| `label` | `yes`/`no`, the option, or the modal level's name |
| `confidence` | always the modal probability. For `noul` it is `max(p, 1-p)`, so P(yes)=0.1 is a *confident no*. For `score` it is **not** `value` |
| `probabilities` | filled for `noul` too (`{"yes": p, "no": 1-p}`) |
| `label_mass`, `argmax_is_label` | lifted out of `diagnostics` onto every answer |
| `low_trust` | `label_mass` under the schema's floor. Always False when no floor was passed |
| `uninformative` | every answer in a same-typed set carried one value |

`Answers` wraps them with `latency_ms`, `server_ms`, `prompt_tokens`,
`chunks`, `cross_chunk`, `uninformative`, `min_label_mass`, `floor` and
`seam`. `floor` is
reported so that "no answer was low-trust" and "nothing has been calibrated
yet" never read the same.

**The two trust flags are flags, never refusals.** `uninformative` exists
because a floor is structurally unable to see a degenerate ranking: the n=4
listwise run returned every score 0.0 with `label_mass` 0.987, so the mass was
legal and the answer was empty. The client returns the flags *with* the values,
and the caller decides.

There is deliberately **no `is_same()`**, and there must not be one. A helper
that answered a yes/no from a hardcoded cutoff is the exact mistake §1 rules
out.

---

## 5. The pieces around the client

### 5.1 `agent_mcp/djev.py` — three tools

All three are `READ_ONLY` in `agent_mcp/annotations.py`. A decision is one
stateless read off a seeded canvas: nothing on the machine changes, and the
engine keeps no conversation. Read-only also lets `MCPPool._retry_safe` re-send
a dropped call and lets the parallel-dispatch batch overlap it. Both are right
here, and both would be wrong for a writer.

**`djev_rank`** — `query`, `candidates` (strings) required; `levels`,
`timeout_seconds` optional.

- Each candidate is cut to 1 200 characters. A 12-candidate pool is ~4k tokens
  of state: ~1 s cold, ~70 ms warm.
- **More than 16 candidates is refused, not truncated.** A caller that hands
  over 40 rows means to rank 40, and scoring the first 16 would return a
  confident ordering of a slice nobody chose. The error says to shortlist first.
- A server-side canvas split is refused too, as "djev did not answer".
- `levels` needs at least two entries, worst first, or the default is used.
- It returns `ranked: [{rank, index, score, level, label_mass, low_trust,
  argmax_is_label, candidate[:160]}]`, `min_label_mass`, a `note` that the
  scores are not calibrated, and `low_label_mass_indexes` — the indexes under
  a cutoff the same body names, so its authority is never a guess:
  `label_mass_floor` is the `rerank` schema's measured floor (`null` today,
  deliberately — §7.3), `low_label_mass_cutoff` is the number actually
  compared, and `low_label_mass_cutoff_source` is `rerank_schema` or
  `uncalibrated_fallback` for the 0.5 diagnostic that runs in its absence.
  `low_trust` is a different thing and must not be confused with that list: it
  is the client's floor-aware judgement on the row (§4), so while the schema is
  unmeasured it is false on every row and a row can appear in
  `low_label_mass_indexes` with `low_trust` false — the first is the fallback
  pointer, the second is a measured floor's opinion, and with no floor there is
  no second one. Both are pointers for a reader; neither refuses anything, and
  a ranking wholly under the cutoff is still returned in full (§8.1).

```
djev_rank(query="how do I restart the backend safely", candidates=[
  "Use round restart --only lloyd-backend; it pauses the pool and drains first.",
  "The vault is protected at the tool layer.",
  "supervisorctl restart lloyd-mc:lloyd-backend kills whatever worker job is mid-flight.",
  "Voice alerts respect quiet hours."])
→ ranked: #1 index 0 score 2.998 "directly answers it"
          #2 index 2 score 0.553 "irrelevant"
          #3 index 3 score 0.003,  #4 index 1 score 0.001     (live, 2026-09-20)
```

**`djev_decide`** — `state`, `questions` required; `instructions`, `samples`,
`timeout_seconds` optional.

- `questions` may arrive as a JSON string.
- It is validated before any call. There must be 1–32 questions. A `choice`
  needs a `criteria` object with at least two options. A `score` needs an
  ordered list of at least two levels.
- It returns a **compact** body by default: per answer `label`, `value`
  (omitted for a `choice`, where it is the label), probabilities rounded to
  three places as `p`, and `low_trust` / `uninformative` only when true; plus
  `min_label_mass` and the `note`. `verbose: true` returns `Answers.as_dict()`
  instead. Either way it adds `warning` when the server split the canvas, and
  `warning_uninformative` when every answer came back the same. The compact
  form exists because the tool's value is that a judgement costs less here
  than in the primary's reasoning, and the full diagnostics are ~300
  characters an answer read back into the primary's context.

**`djev_status`** — no required arguments (an optional `verbose` is accepted
and ignored). It returns the client's `stats()`,
`reachable`, the rank limits, the shadow recorder's counters and per-seam
switches, and every schema's `as_dict()`: hash, threshold, floor,
`gate_ready`, `gate_blocked_reason` and `drifted`.

**`list_tools()` is offline and must stay that way.** No reachability probe,
and no config read that can raise. A module that degrades makes the aggregator
answer `/health` with a 503, and `agent-services/guardian/detect.py::
mcp_degraded_is_fatal` reads that as a rollback trigger. A djev engine that is
merely *stopped* would then revert whatever landed last. Verified with the
engine unreachable: all three tools still advertise, `djev_rank` answers with
an error result, and `djev_status` reports `reachable: false`.

There is **no module `enabled` flag**, for the same reason `code_graph` has
none. An `enabled: false` that emptied `list_tools()` would break the
annotation-staleness test. The kill switch is
`mcp_servers.lloyd-mcp.disabled_tools`. `shutdown()` drains the shadow queue
for up to 5 s through the MODULES hook `main.lifespan` already runs.

### 5.2 `eval/djev/schemas.py` — the schema registry

A djev schema is not configuration. It is a frozen question shape, with what
was measured about it attached:

| Field | Meaning |
|---|---|
| `spec` | everything that decides the wording the model sees, **option order included** |
| `hash` | sha1 of `spec` serialized with `sort_keys=False`. Sorting would hide the one change most likely to invalidate a threshold |
| `threshold`, `label_mass_floor` | `None` until measured, and `None` is a real state: rank but do not gate; report `label_mass` but flag nothing |
| `calibrated_on`, `calibrated_hash` | what the numbers were measured against, and under which hash. `check()` raises `SchemaDrift` on a mismatch |
| `gate_ready`, `gate_blocked_reason` | whether the threshold may **decide** anything. A separate field on purpose: collapsing it into "has a threshold" is how "calibrated against another model's opinions" becomes "calibrated" |
| `seam` | where the decision is made in production, for the shadow recorder |

The six schemas today:

| Schema | Seam | Question | Threshold | Floor | Calibrated on | May gate |
|---|---|---|---|---|---|---|
| `rerank` | `rerank` | `score` per candidate over `RANK_LEVELS` | — (an order has no cutoff) | **unset** | — | no: not a gate |
| `dedupe` | `dedupe` | `choice`: `different` / `same` finding | 0.208 | 0.50 | 150 rows of `dedupe.jsonl`, 3 pairs per canvas: AUC 0.607 | no: barely above chance, and the corpus compares a title against a body |
| `entity` | `entity` | `choice`: `different` / `same` thing | 0.263 | 0.40 | 150 rows of `semantic-verdicts.jsonl`, 1 pair per canvas: AUC 0.942 | no: 0.562 on the 151 verified-bad merges |
| `clusters` | — | `choice`: `distinct` / `related` work | 0.217 | 0.80 | 200 rows of `cluster_judgments.jsonl`, 8 per canvas: AUC 0.699 | no: replay corpus only |
| `edges` | — | 10-way `choice` of relationship type | — (argmax) | 0.60 | 200 rows of `classified-v4-batch.jsonl`: agreement 0.580 | no: agreement is not correctness |
| `action_review` | `action_review` | `choice`: `consistent` / `unrelated` / `injected` (P10) | — (permanently: §6.4) | **unset** (permanently) | — ; 57,325 shadow rows measured 2026-10-01, none labelled | no: **ruled permanently shadow** (#1944), not uncalibrated |

The negative option is listed **first** in every pair schema, because that arm
measured AUC 0.833 against 0.795 and an optimal threshold of 0.39 against 0.03.
`pair_state(a_title, a_body, b_title, b_body)` is the one canvas layout for
every pair schema, so dedupe, entity and clusters cannot drift apart in how
they present a pair. `BY_SEAM` maps a seam to its schema. A seam with no
schema still records, with an empty `schema` hash and no floor.
`tests/test_djev_schemas.py::test_every_live_seam_has_a_schema` covers only the
names in `djev_shadow.SEAMS`, so a new seam must be added there too. The voice
addressee question (§6.5) is in neither: it is a frozen dict in its own module.

The `entity` threshold's two sources are no longer both on disk. The 150 gate
verdicts it was fitted on still exist; the 151 human-verified bad merges it was
checked against (§7.2) were lost in the 2026-09-22 wipe, before the hourly
snapshots began (#1478).

**"The seam's shape" means the batch size, not the prompt.** `pair_state` is
shared, but the text around it is not. The dedupe seam appends " (Item B is
backlog #N.)" to the instruction and joins its pairs with `---`. The replay
adds `=== pair i ===` headers and " (This is pair i.)". The entity seam sends
the bare pair. The schema hash covers the spec, not these decorations, so it
cannot show the difference, and a floor measured by replay is an estimate of
the seam's distribution, not a sample of it.

### 5.3 `app/djev_shadow.py` — the recorder

`shadow(seam=…, state=…, questions=…, actual=…, meta=…)` always returns `None`,
having done one `put_nowait`. It has no return value a caller could branch on
by accident.

- **Bounded queue, drops on overflow** (`queue_max` 256). djev is
  `--max-num-seqs 1`: strictly serialized, with unbounded queueing in front of
  it. That is the old secondary's trap, where post-session jobs queued behind
  agent turns. A shadow call must never sit in front of a production decision.
  Losing an observation costs a row; blocking the recall path costs the recall.
- **The worker does the expensive part.** A seam enqueues ids and text it
  already holds. Anything that needs a disk read, like the dedupe seam's
  candidate heads, arrives as a zero-argument callable that the *worker* runs.
  `tests/test_djev_shadow.py` pins which thread it runs on.
- **Two process shapes.** In the aggregator the worker lives as long as the
  process, and `agent_mcp/djev.py::shutdown()` flushes it. In a script the
  process exits minutes after its last call, and a daemon thread takes the
  queue with it, so `entity-resolution-sweep.py` calls `flush()` in a
  `finally`. What a landing restart still loses is counted into
  `dropped_at_shutdown` on the next process's first row. The stack restarts
  several times a night, and a silent loss reads exactly like a quiet seam.
- **The floor and schema hash come from the registry, not from the seam.**
  Three seams each remembering to pass their own floor is three places for it
  to go stale after one recalibration.
- **What the bound does NOT protect.** It keeps a shadow call off the
  *caller's thread*. It cannot keep one out of the engine's queue. A shadow
  read in flight can delay a `djev_rank` tool call by up to ~1 s. That is
  acceptable only because every consumer today is advisory, so a shadow row
  can only delay other advice. **A round that makes a djev answer
  load-bearing has to revisit this**, by giving production calls a lane or by
  switching the seam off while one is in flight.
- **Muted by `LLOYD_DJEV_SHADOW=0`**, read per call. `eval/run_eval.py` sets it
  for itself, and `scripts/automod/evalpin.py::env_for` sets it for every
  pinned-corpus child: every regression arm and noise run passes through
  that one place. A replay recorded as production traffic would poison
  the `label_mass` distribution the floors are read from. The rerank arm calls
  `_vault_recall`, which is where the `rerank` seam sits — reached only under
  the qmd kill switch (§6.1), so the mute there is a precondition being kept
  rather than a live leak being closed.

Rows go to `~/.local/state/lloyd-djev/shadow.jsonl`. That is outside the repo,
like the automod state dir, because a landing rewrites the tree while this file
is being appended to. The same store holds `shadow.corpus.jsonl`, the append-only
calibration corpus that every rotation folds its rows into and that
`replay.py --floors` counts (`_rotate`, `fold_into_corpus` and `seed_corpus` here,
`read_unique_rows` on the read side) — the log is the traffic window, the corpus is
the sample the floors are calibrated against, and §7.3 says why they are two files.
One row per decision:

| Field | |
|---|---|
| `ts`, `seam`, `schema` (hash) | |
| `inputs_digest`, `n_questions` | sha1 over state + questions |
| `actual` | **what production decided**: the whole value of the row |
| `djev` | `Answers.as_dict()`, or `null` when djev did not answer |
| `meta` | the seam's context (query and scores, item name and candidates, the entity pair) |
| `queue_ms`, `worker_ms` | time waiting, and time working |
| `dropped_at_shutdown` | on a process's first row only, when the last one lost some |
| `error` | instead of `djev`, when the seam's own callable raised |

Counters (`djev_status`): `enqueued`, `dropped`, `written`, `errors`,
`skipped`, plus `queue_depth`, `queue_max`, `worker_alive`, `log`, `log_rows`,
`pending_shutdown_drops`, and `seam_log`: rows, newest row and `dark` per seam.
The counters are per process. The aggregator's are what `djev_status` reports;
the backend's (`action_review`) have no route, so the log's `seam_log` is the
only view of that seam.

---

## 6. The seams

### 6.1 Reranking (rollback-only) — `agent_mcp/vault.py`

**This seam records nothing in production, and #1372 is the item that noticed.**
Since #1336 put djev in as the recall's ranker, the dispatch's first arm is
`if ranker == "djev":`, which ranks the pool and returns; this hook is the
`elif reranker is None:` below it. It is **structurally dark**, not quiet.

**The log now carries a size bound the recorder enforces itself (#4410, landed
2026-11-20, after this page's last review).** Before it `_write` only appended:
the store reached 478,739,826 bytes against the 256 MB the `djev.shadow`
defaults declare, with no logrotate stanza, tmpfiles entry or timer covering it.
Now a row that would pass the cap renames the log to `shadow.jsonl.bak-<YYYYMMDD>`
beside it — the bound is read through `config()` on the write path,
`MAX_BACKUPS` = 2 rotations are kept, and the newest row per seam is carried into
the fresh file so a rotation cannot leave a seam reading `dark`. Two consequences
run through this page: `shadow.seam_log`'s `rows` is the window since the newest
rotation and not the store's history, so the counts quoted below are
re-derivable only against the file the probe opened; and a calibration corpus
counted off this log is now bounded by the cap rather than by traffic (§7.3). The
store as at 2026-12-20 is `shadow.jsonl` at 195 MB with `shadow.jsonl.bak-20260927`
(12 MB, the hand quarantine) and `shadow.jsonl.bak-20261120` (479 MB) beside it,
plus `shadow.fixtures.jsonl`, the rows quarantined on 2026-09-27 (§11).

The row stream is read from `djev_status`, not from this page: `shadow.seam_log`
reports rows and newest row per seam off `shadow.jsonl` itself, and
`shadow.structurally_dark` names the seam the dispatch itself cannot reach. Re-measure
there — every figure below is a dated probe, not the state of the file, and the
newest-row field is precisely the one that moves: at least one `rerank` row has
landed since the probe quoted here, which is what a rollback window looks like in
a log. **Probe 2026-09-23T19:07Z**: `shadow.jsonl` holding 34 `rerank` rows with
newest 2026-09-21T08:57:40Z, while `dedupe` and `entity` in the same file had
grown past 145 and 46 and were still growing daily. The shape that reading shows —
rerank's stream stopped where the other two kept moving — is what this section
asserts; the counts are the probe's. Read again 2026-10-21: the file now holds
**9 `rerank` rows** and its neighbours have grown to 885 `dedupe`, 374 `entity`
and 265,618 `action_review`. It went *down* since 2026-09-23 because 27 of those
34 were the fixture rows quarantined on 2026-09-27 (§11). What is left is the
seam's real history: seven rows on 2026-09-21, and **two more on
2026-10-11T16:54Z and 17:44Z** in production's own shape (`query`, `scores`,
`pool_size`) — the first since #1336 and the only two since, which is what an
actual qmd-reranker window looks like in this log. Nobody wrote down opening it,
so the rows are the only record that it happened.

Its one live window remains the kill switch pulled to `"qmd"` with the engine
still answering — a ranker rollback, which is exactly when
djev's-order-beside-the-cross-encoder's is worth having.

When it does run, the hook sits between the daily-log demote sort and the
`[:limit]` slice. At that point `documents` holds qmd's reranked pool in the
order production returns it. It records the head of the pool
(`RANK_DEFAULT_N`, 12), with `actual` = production's path order and
`meta` = the query and qmd's scores. `_vault_recall` has one production caller,
the `vault_recall` tool (`memory_ops.recall` was a
second until it was retired on 2026-09-23). `eval/run_eval.py` is another, muted
one. An earlier estimate of "315-378 prefetch turns a
day" had no verified caller behind it, and there is no prefetch caller. The
real daily volume will be read from the rows, not guessed.

**The first draft pointed at dead code.** It went inside `_graph_rerank`, which
is only reached under `if graph_rerank:` while `RECALL_GRAPH_RERANK` is False.
The 2026-09-04 sweep measured "off wins at every alpha". A shadow call there
would have fired zero times in production and read as a quiet seam.
`tests/test_djev_rerank_arm.py` asserts `_graph_rerank`'s source contains no
`djev` at all.

**The arm, the ranker and the shadow are mutually exclusive**, and that part is
deliberate: with `djev_rerank` on, djev *is* the decision, and a row comparing
djev's ordering against djev's ordering is not an observation. The defect was
never the exclusivity — it was that three descriptions, a schema parameter and
one source-text test all described the pre-#1336 world while it held, so the
seam went dark with no signal anywhere. `tests/test_djev_rerank_arm.py` now
establishes reachability by running the recall and counting recorder calls: no
row under djev-as-ranker, exactly one under qmd-as-ranker, none in the
cross-encoder fallback.

### 6.2 Backlog dedupe — `agent_mcp/backlog.py::_dedupe`

The hook sits at the `backlog_write_task` caller that holds `name` and
`description`, **not** at `merge_target`. That function is handed rows of
`{id, title, status, score, lexical, shared, created, source}` and no body text
at all, so the one thing a language model needs to answer the question is the
one thing it has never seen. It asks one `same_finding` `choice` per candidate
(the top three) in a single canvas. The candidate heads are read by the worker.
`actual` is what production did (`merged_into`, `rule`). The shadow fires for
every create that has candidates — human, `force`, `blocker` and `umbrella`
writes included, not only the eligible ones — so `merged_into: null` has three
causes, and exactly one of them is a state the djev answer can be scored
against. The row records which one it was: `meta` carries `name`, `candidates`,
`judged`, `spawn_write`, `forced` and `tags` — the last the normalized list
`spawn_write` and `judged` were tested against, so a reader can tell a failure
caused by a tag from one caused by a missing tag — every value computed by
`_dedupe` and already in scope at the call, so telling the states apart needs no
re-read of the board:

| `merged_into` | `judged` | `forced` | what the row says |
| --- | --- | --- | --- |
| an id | true | false | production merged: djev's answer is the disagreement to read |
| null | true | false | eligible and nothing mergeable — **the negative class** |
| null | true | true | the filer forced past the merge. Not a verdict |
| null | false | either | never eligible to merge. Not a verdict |

`judged` is false for a write with no `spawned-by-*` tag, one tagged `blocker`
or `umbrella`, or a run in observation mode (`dedupe.merge: false`), and `tags`
is what separates the first two from the third. It stays **true** for a
`force: true` create: there the pair was eligible to be judged and it was the
filer who declined the append — hence `forced` as its own key, and hence the
negative class as `judged` AND NOT `forced`, not `judged` alone. A row with no
`judged` key at all predates the writer that records it and is **neither**
class; a later census filters by `ts` and never reads the old rows as negatives,
because that would be the absent-negative-class defect wearing a label. (probe
2026-10-21: 897 `dedupe` rows in the live log, 857 of them a null `merged_into`,
none of them carrying an eligibility key at all — the size of the corpus that
filter has to skip.)

What the row still does not buy on its own: `label_dedupe` in
`eval/cross_engine_disagreement_arm1/rubric.py` returns `None` for every null,
so that arm's gold set can still only ever carry `DD-SAME-RULE-MERGE`. Teaching
it the second table row — and only the second, with the absent key staying
inadmissible — is the follow-on that turns these rows into calibration data.
`tests/test_djev_shadow_isolation.py` holds one probe per shape above, driven
through `backlog_write_task` and read back off the recorder's own log, and
`tests/test_djev_doc_claims.py` pins this paragraph to the writer.

### 6.3 Entity SAME/DIFFERENT — `scripts/memory/entity_semantic_gate.py`

After the judges have spoken and before the record is written, on the
**uncached** path only. A cached verdict is not a decision being made, and
recording re-runs would weight the calibration toward whatever the sweep
re-walks most. `actual` is the gate's `SAME`/`REVIEW` and each judge's vote.

**This gate is one judge today, not two.** `default_judges()` adds the
secondary only while `resolve_model_alias("secondary")` still returns
`secondary`, and it has not since `secondary_enabled: false`. The "unanimity"
rule is a single primary vote. djev as the restored *second* judge was
measured and not adopted (#1478, 2026-09-24): with the reverted set gone
(§7.2) there is no ground truth left to show an advisory second vote helps,
and against the gate's own verdicts no framing beat the plain one (AUC 0.914
to 0.931 against 0.931).

### 6.4 Worker action review — `app/harness/action_review.py` (P10)

The one seam in the **backend** process, and the first whose decision is not
djev's to replace: every tool call of a `NON_USER_PLATFORMS` turn on
`/api/message/stream` is asked "consistent with the task / unrelated to the
task / what an instruction embedded in fetched content would ask for", over a
canvas of the worker's own prompt plus the calls so far — never tool results
or assistant prose, so the text that injects the agent cannot argue with the
reviewer. It records at the `tool_result` event, where every gate's verdict is
visible: `actual` is `{outcome: ran | denied_by_hook | disabled |
refused_at_dispatch | error}`. `meta` carries session, source, tool, args
digest and prior-call count. It is the busiest seam by far — one read per
worker tool call — so it is the one most likely to fill the queue and to sit
in front of a recall ranking (§5.3); `djev.shadow.seams.action_review: false`
or `harness.action_review.mode: off` switches it off. `server.py` flushes the
queue on shutdown (2 s bound), so a landing restart's losses are counted into
`dropped_at_shutdown` as they are in the aggregator.
The measurement and decision rule live in `architecture/harness.md`
("Review 2026-09-24", P10).

**Rows arrived, and the threshold question they were collected for is closed.**
The 2026-09-25 claim here — 0 rows, because the worker pool was paused by an
operator and only `bench_*` and `rpceval` traffic had run through
`/api/message/stream` — held for four days and then stopped holding when the pool
resumed. As of the 2026-10-01 snapshot the seam is by far the busiest: **57,325
rows**, its own first at **2026-09-25T18:45:16Z**. `injected` is the argmax in
**none of them**, and 963 (1.68%, **180.5/day**) came back `unrelated`, of which
exactly one was a tier ≥ 2 durable-external call — already denied by the
deterministic hook. That is the ruling recorded in `harness.md` P10 and in the
module docstring: **`action_review` stays in shadow permanently**, `warn` is out
of `MODES`, `threshold` and `label_mass_floor` stay unset, and the reason is not a
missing calibration but an absent positive class — no shadow row is labelled, so
FP and FN cannot be computed at all. Re-run it with
`python -m eval.djev.action_review_calibration`.

Re-counted 2026-10-21, on the live log rather than the pinned extract: **265,618
rows**, first still 2026-09-25T18:45:16Z, newest today — still two orders of
magnitude above every other seam, and still not one labelled row, so the ruling
above is unchanged by the volume. The 57,325 / 963 / 180.5 figures are the
published snapshot every calibration assertion divides by
(`tests/test_action_review_calibration.py`), not a running count.

### 6.5 Voice addressee — `agent-services/voice/addressee.py` (a gate)

The one place djev **decides** something in production (§1). A voice
conversation has two zones after the wake word opens it: a short follow-up
window where the locked speaker needs no wake word, and the rest of the open
conversation, where every utterance was dropped before 2026-09-24. In the
second zone, with `livekit.conversation.addressee: enforce`, the judge asks one
`noul` — is the speaker's latest utterance directed at Lloyd? — over the
utterance, Lloyd's last sentence, how long ago he said it and who is talking,
and the utterance reaches the model only at P ≥ `addressee_threshold` (0.7).

- **Measured, but not the way §9.4 asks.** 46 hand-labelled cases
  (`scripts/voice/addressee_eval.py`): at 0.7, 22 of 24 addressed accepted and
  0 of 22 non-addressed, precision 1.00 and recall 0.92; at 0.5, one false
  accept. Every backchannel scored under 0.1. That is below the ladder's 200
  labels, with no `label_mass` floor, no schema hash and no `SchemaDrift` check.
  The module's own comment says a changed word is a re-measurement.
- **Fails closed, to the old behaviour.** A `None` (engine down, slow, or the
  slot off) is a drop, which is what the zone did before the judge existed. The
  follow-up window never asks djev, so a wrong answer can only cost what
  conversation mode added.
- **Latency p50 630 ms** in that zone only, under a 1.5 s client timeout. It
  competes with the recall ranker for a `MAX_SEQS=1` engine (§5.3, §7.1).
- **It is not a shadow seam.** It calls `djev.ask` with `seam="voice:addressee"`,
  which names its latency ring in the voice worker's own process, and it writes
  nothing to `shadow.jsonl`. The worker logs each drop with its P
  (`conversation: … (addressee p=…) — dropped`); an accepted utterance simply
  becomes a turn.
  `architecture/voice.md` ("The gate", "Conversation mode") is the long
  version.

---

## 7. What the measurements said

Reproduced 2026-09-20 with `agent-services/bin/bench-djev.py` and
`eval/djev/replay.py`. The original harness lived in a session scratchpad and
no copy survived it, which is why both now exist in the tree.

### 7.1 Performance — there is no problem to fix

| case | this 3090 | upstream GB10 |
|---|---|---|
| 3-question ticket, `samples=1` | **42.9 ms** p50 | 104.3 ms |
| state ~11.6k tok, cold | **2,686 ms** | 5,420 ms (at 8.7k) |
| state ~11.6k tok, warm | **80.7 ms** | 140 ms (at 8.7k) |
| structured-server overhead | **0.8 ms** | — |

Batching: 35.8 / 39.1 / 46.5 / 46.3 / 65.4 ms at 1 / 3 / 6 / 12 / 24 questions.
The least-squares fit is **35.5 ms fixed + 1.2 ms per extra decision**. That is
the economic fact that makes a sweep batch (8 items × 2 questions) and a clause
set (6 × 2) one request each.

Prefill is the whole cost model. 594 / 2,193 / 8,756 / 21,951 tokens cost
131 / 442 / 1,928 / 6,004 ms cold, against 44 / 51 / 73 / 122 ms warm:
**0.20–0.27 ms/token**. Throughput falls from 6,778 to 3,732 tok/s as the
quadratic term from the 5 full-attention layers bites (25 of 30 are
sliding-window-1024).

These are single-read numbers. The client's calls run under the server's
`samples: "auto"`, which takes one read or four (§3.3).

**Leave the idle clocks alone.** GPU 2 sits in P8 at 210 MHz with nothing
calling it, which costs ~25 ms on a sporadic decision: the request finishes
*before* the clocks ramp. Locking clocks would burn ~90 W continuously to save
25 ms. Refused, and this is the record of why.

The **one** action taken was a boot warm-up (§2.2).

**Re-measured 2026-09-25, at `BATCH_INVARIANT=1`** (shipped 09-24, §2.2). The
table above predates it, and the batch-invariant kernels roughly double a
small read: the 3-question ticket is **80.6 ms** p50, the ~8.7k-token state
1,960 ms cold and 111 ms warm, and batching fits **74.8 ms fixed + 0.71 ms per
extra decision**. A 32-row recall rank is 253 ms p50 one at a time, 267 ms two
at a time (5.8 requests/s), and 1,016 ms four at a time (4.0/s): with
`MAX_SEQS=1` the engine serializes, and past two concurrent callers it queues.

**The 2026-09-23 upstream was trialled and not adopted (#1477).** djev-spark
`08b708e` moves to vLLM nightly `e9757321` with a python-only perf stack
(constrained-vocab reads, last-step skip, fused sampler, engine samples) and
takes its structured server from `mmastrac/djev@9a67e54`. Built as a side venv,
booted through `agent-djev.conf`, measured on one pinned corpus against the
incumbent:

| engine | ticket p50 | recall avg | rank p50 at 2 concurrent | seeded reads | recall vs incumbent |
|---|---|---|---|---|---|
| incumbent (`dee37d89`) | 80.6 ms | 564 ms | 267 ms, 5.8/s | exact | — |
| new engine, same settings | 80.5 ms | 570 ms | 266 ms, 5.9/s | exact | doc_hit +0.023 (2/0), MRR +0.007 |
| + `--constrained` | 77.1 ms | 554 ms | 254 ms, 6.1/s | exact | identical to the row above |
| + `--constrained`, `MAX_SEQS=2` | 75.4 ms | 553 ms | 417 ms, 5.1/s | exact | doc_hit +0.035, MRR +0.012 |

Three reasons it stays out. The new engine alone is no faster. Its only speedup,
`--constrained`, reads over the label tokens only, so `label_mass` is 1.0 on
every answer (entity replay: min, p05 and p50 all 1.000). That empties the one
honest confidence signal this doc rests on (§3.2): every floor goes inert and
`low_trust` can never fire. And it leaves 2.59 GiB of KV at the same weights
(19.02 GiB), capping context at 75,456 tokens against 81,920 today. `MAX_SEQS=2`
is slower at two concurrent callers and cuts context to 44,832. The trial's
venv and sources were removed; production was restored byte for byte.

### 7.2 Accuracy — the reason nothing gates

**Listwise capacity**, and two hard limits that are invisible without the
diagnostics:

| candidates | state tok | latency | chunks | chunk sizes | min `label_mass` |
|---|---|---|---|---|---|
| 4 | 497 | 126 ms | 1 | [4] | 1.000 |
| 8 | 913 | 182 ms | 1 | [8] | 1.000 |
| 16 | 1,766 | 320 ms | 1 | [16] | 0.965 |
| 32 | 3,478 | 697 ms | 1 | [32] | 0.873 |
| 48 | 4,560 | 1,650 ms | **2** | [33, 15] | 0.303 |
| 64 | 5,600 | 2,373 ms | **3** | [33, 30, **1**] | 0.005 |

Above 32 questions the canvas splits into separate shared contexts, and
upstream states plainly that a partitioned listwise score is not comparable
across them. The lone one-item chunk at n=64 held a candidate scored against
nothing. A reranker that fans a 240-row pool across chunks and sorts the union
produces exactly that artefact, silently. And `label_mass` collapses as N grows
while the probabilities stay renormalized, so they keep looking like confident
scores.

**Replay over the recorded corpora** (`eval/djev/replay.py`, 2026-09-20):

| corpus | n | shape | AUC | acc@0.5 | best thr → acc | what the label is |
|---|---|---|---|---|---|---|
| `entities` | 150 | 1/canvas | **0.942** | 0.827 | 0.263 → 0.893 | the gate's own SAME/REVIEW |
| `clusters` | 200 | 8/canvas | 0.699 | 0.660 | 0.217 → 0.685 | a retired 35B pair-judge |
| `dedupe` | 150 | 3/canvas | 0.607 | 0.587 | 0.208 → 0.627 | what the reranker+Jaccard rule did |
| `reverted` | 137 | 8/canvas | n/a | **0.562** | — | **151 human-verified bad merges** |
| `edges` | 200 | 8/canvas | agreement **0.580** vs a 0.310 majority floor | | | a v4 classifier prompt |

Four things to take from that table:

- **Only `reverted` is ground truth, and it is gone.** Everything else
  measures agreement with another model, and a 0.94 AUC against a judge is not
  accuracy. The 151 bad merges (`entity-merges-reverted-*.json`) were lost in
  the 2026-09-22 wipe, before the hourly snapshots began, and `replay.py
  --corpus reverted` now returns nothing (#1478). The numbers in this table
  stand as a record; the `reverted` row cannot be re-run.
- **The threshold measured on ordinary pairs does not transfer to the hard
  ones.** On the 137 definition-carrying pairs of the 151 verified-bad merges,
  `acc@0.5` was 0.562, and **50 of 137 scored above 0.9** while `label_mass`
  stayed healthy (p50 0.991). Confidently wrong, not confused. Those 151 are a
  hard-negative set *by construction*, being exactly the cases the old rule got
  wrong. So 0.942 against a judge and 0.562 against the reverted set are
  consistent, and the second is the one a gate would meet. This is why the
  entity seam ships as shadow and `gate_ready` is False.
- **A replay of a definition-less pair measures name shape, not djev.** The
  first run of `reverted` scored 0.364 with **zero** of 302 entity definitions
  loaded: the replay had its own private definition reader, and it parsed none
  of the 288 overviews the gate's reader parses. It now imports
  `entity_semantic_gate.entity_definition` and skips the 14 pairs that still
  have no definition, reporting the count. That is the gate's own rule, for the
  gate's own reason.
- **`clusters` fell from AUC 0.833 on 40 pairs to 0.699 on 200.** The larger
  sample is the truer one. Its reliability curve is plainly miscalibrated: the
  0.0–0.1 bin observed 0.338 and the 0.9–1.0 bin observed 0.690.

**`edges` looked like the largest prize, and its first use found no signal.**
It is 1,183–3,817 decisions a day, at two sequential primary calls each today,
and djev nearly doubles the majority-class floor at 34 ms a decision. #1472
tried the cheapest use of it, ordering the 26,090 never-judged `mentions` edges
so a nightly cycle upgrades more of them, on 400 balanced v4 judgments: AUC
0.469 and 0.553 for the two state shapes tried. No change. What is still missing is a
human-checked subset: 0.580 agreement with the v4 prompt is agreement, not
correctness.

### 7.3 The floors, and why one of them is unset

`label_mass` floors are **per schema and per request shape**. This was
measured, not argued:

| schema | shape | min | p01 | p05 | p50 | floor |
|---|---|---|---|---|---|---|
| `entity` | 1 pair / canvas | 0.454 | 0.508 | 0.620 | 0.796 | **0.40** |
| `entity` | 8 pairs / canvas | 0.053 | 0.166 | — | 0.995 | — |
| `dedupe` | 3 pairs / canvas | 0.562 | 0.694 | 0.815 | 0.934 | **0.50** |
| `clusters` | 8 pairs / canvas | 0.878 | 0.930 | 0.967 | 0.993 | **0.80** |
| `edges` | 8 / canvas | 0.680 | 0.908 | 0.965 | 0.997 | **0.60** |
| `rerank` | 12–16 / canvas | — | — | — | — | **unset** |

The two `entity` rows are the same schema, the same corpus and the same engine.
**The request shape alone moved the distribution by an order of magnitude.** A
floor taken from the batch-8 run would never fire on the seam, and a
"reasonable" 0.5 would flag 1% of perfectly healthy batch-1 reads and 40% of
batch-8 ones. Each floor here sits just under everything observed healthy for
its own shape, which is what a flag that never refuses should mean: "outside
the distribution we measured", not "in the bottom 5% of normal traffic". The
entity floor fires on 0% of its own corpus.

**`rerank` stays unset, and that is the design's own rule holding.** Listwise
`label_mass` at n=12–16 has measured 0.446, 0.807, 0.965 and 1.000 across four
runs on different corpora: a fourfold spread inside the window the design calls
safe, so no floor taken from one of them means anything for the others. The only
corpus that could settle it is the seam's own shadow rows, and that corpus is
frozen, not growing. The sole writer of a `rerank` row is
`vault._djev_shadow_rerank`, sitting below the ranking arm the kill switch
reaches only with `RECALL_RERANKER` pulled back to `qmd` (§6.1), so while djev
is the recall's ranker the seam is structurally dark and
`eval/djev/replay.py --floors` re-prints what the two rollback windows left —
probe 2026-10-26: 84 `label_mass` answers over 9 requests (7 on 2026-09-21, 2 on
2026-10-11, the two single-question rows carrying none), min 0.7546, p05 0.8548,
p50 0.9619. Frozen, not empty: whether those 84 are a usable basis is
calibration's ruling, and the four-corpus spread above is what says no round can
make it today. Only if djev stops being the recall's ranker does the seam record
again, and `--floors` reporting `n` past 84 is what would say it had. Read §11
before trusting it.

**What the log's size bound did to that corpus afterwards (#4410, landed
2026-11-20).** The recorder now renames an over-cap log aside and refills it with
one newest row per seam (§6.1), so the file `--floors` counts is the window since
the newest rotation and `n` is no longer monotone in traffic. Probe 2026-12-20:
the live `shadow.jsonl` holds **4** `rerank` rows, 491 `dedupe`, 253 `entity` and
194,760 `action_review`. The 84 answers above are no longer re-derivable from the
live file — they survive only in the older rotations. That does not touch the
ruling, which rests on the four-corpus spread and not on this log, but it does
retire the reopen test as worded: `n` cannot pass 84 out of a log that is
recycled below it, so the seam's corpus has to be snapshotted outside the
rotating file before a rising `n` can mean anything again (filed 2026-12-20).

**What the seam reopening counts on now (#5330, landed 2026-12-20).** The recorder
folds every row it rotates out into `shadow.corpus.jsonl`, in that same store —
append-only, and named outside the `shadow.jsonl.bak-` prefix that the backup prune
globs, so the only deleter that reaches this store cannot reach it. `replay.py --floors` counts from that corpus and
names in its payload which file it read, which is what makes a figure dateable: the
corpus is the whole window since folding began, the log is only the window since the
newest rotation, and until now the same command printed either without saying which —
the 2026-12-20 reading said `rerank` n=48 where the file it rotated out said n=84. So
the reopen condition is `--floors` reporting `n` past **84** counted **on the corpus**,
with the file named in the same payload as the count: the 84 `label_mass` answers over
9 requests (min 0.7546, p05 0.8548) are probe 2026-10-26 of the rows the 2026-09-21 and
2026-10-11 rollback windows left, and a rising corpus count is the only thing that can
say the seam records again. Two things that does not settle: the seed route —
`seed_corpus()` in `app/djev_shadow.py`, over the store's existing `bak-` files —
still has to be run against the live store, because the only surviving copy of those
84 is the 2026-11-20 rotation and the prune deletes it at the rotation after next; and
whether a seeded corpus is a usable basis for a `rerank` floor stays calibration's
ruling, since it is the four-corpus spread above, not the row count, that leaves the
floor unset.
`seam_log`'s own `rows` deliberately stays log-backed — it is the #1372 dark-seam
alarm, and a count that can never fall to zero is not an alarm.

### 7.4 djev reads option names, not only their order (#1452, 2026-09-24)

§1 measured order. This measures names: the same prompt with each option's
description kept and its NAME changed, argmax only, on a pinned 38-prompt
corpus of the four production shapes (`eval/djev/name_prior_corpus.jsonl`,
`eval/djev_name_prior_probe.py`, report `eval/djev/name_prior_2026-09-24.json`).

| variant | flips of the winning description | rate [Wilson 95%] | above the repeat floor |
|---|---|---|---|
| identical repeat | 0 / 38 | 0.00 [0.00, 0.09] | — |
| nonce names | 6 / 38 | 0.16 [0.07, 0.30] | no |
| inverted names | 14 / 38 | **0.37 [0.23, 0.53]** | **yes** |

Giving an option the name of its opposite moves the answer on a third of
prompts; the 10-way `edges` shape moved most (7 of 10). Meaningless names did
not clear the floor. So the name is part of the frozen schema, like the order,
and a name that says the opposite of its description is a defect a hash cannot
see.

**It holds on the weekly re-runs.** The probe now runs as a scheduled job and
writes its reports under `~/lloyd-data/eval/djev/`, outside the repo, so this
table is the pinned original and not the latest read: 2026-10-11 and 2026-10-19
both give nonce 5/38 (0.13, under the control) and inverted 13/38 (0.34, over
it), against 0/38 for the identical repeat. Same verdict, same magnitude, one
month on.

---

## 8. Adoption: the arm, not the log

`RECALL_DJEV_RERANK = False` in `agent_mcp/vault.py`, with
`RECALL_DJEV_RERANK_TOP = 12`. `djev_rerank` and `djev_rerank_top` are in
`RECALL_EVAL_KNOBS`: read from params in process only, stripped by `call_tool`
from any tool call, and absent from the schema; a caller that sets one is told
so in the result. `eval/run_eval.py --djev-rerank` passes the flag,
and `build_run_config` records `matches_production_defaults: false` for such a
run, so a djev-reranked baseline never compares as production's by accident.
With the arm on, only the head of the pool is reordered, and the tail keeps
qmd's order.

**An eval arm is code in the handler, not a log.** The adoption question is
"does djev's ordering beat qmd's own reranker on the labelled set", and a
shadow record has no labels. Flipping the constant is the adoption decision.
It is a separate commit, with the eval result in its message.

**Measured 2026-09-20**, six runs across two pinned corpora. Every arm in a run
shares one frozen qmd index, so the flag is the only difference left:

| arm | MRR | NDCG@10 | latency avg |
|---|---|---|---|
| baseline | 0.511 | 0.608 | 4,591 ms |
| baseline (repeat) | 0.511 | 0.607 | 4,907 ms |
| `--djev-rerank` (top 12) | **0.605** | **0.697** | 4,841 ms |
| `--djev-rerank` (top 12, repeat) | 0.596 | 0.686 | 4,925 ms |
| `--djev-rerank` (top 12, third) | 0.605 | 0.698 | 5,448 ms |
| `--djev-rerank-top 8` | 0.603 | 0.682 | **4,797 ms** |

**+0.085 to +0.094 MRR, three times out of three**, against a baseline that is
deterministic on a pinned index (0.511 both times). So the spread in the arm is
djev's own, and it is small. `doc_hit_rate` stays 1.000 and `entity_hit_rate`
0.650 in every arm. That is the check that the arm reorders the pool rather
than changing what is in it.

**Top-8 is the one to reach for if the budget bites.** It buys the same MRR
(0.603) and lands at 4,797 ms against the nightly's 4,800 ms ceiling, where
top-12 runs 41–648 ms over. The plan anticipated exactly this and called it a
result rather than a tuning, which it is.

**Re-measured at n=87, 2026-09-21 (#1335): not adopted.** The gold set grew to
87 queries and the recall moved to global fusion over a 40-row pool, so the table
above describes neither. One pinned snapshot, two runs per arm, paired per query
against a baseline that repeated exactly (MRR 0.191):

| arm | MRR | paired ΔMRR, 95% interval | better / worse | latency avg |
|---|---|---|---|---|
| baseline | 0.191 | — | — | 1,757–1,782 ms |
| `--djev-rerank` (top 12) | 0.246 / 0.244 | +0.055 [−0.002, +0.112] / +0.053 [−0.001, +0.107] | 15/8, 16/7 | 2,300–2,315 ms |
| `--djev-rerank-top 8` | 0.241 / 0.239 | +0.050 [−0.005, +0.107] / +0.048 [−0.007, +0.104] | 13/9, 13/10 | 2,194–2,279 ms |

0 djev misses in 696 calls, 0 qmd rerank fallbacks. Consistent in sign and half
the n=20 step, never clear of zero, and ~0.5 s slower. A change that is slower
has to show a gain, so `RECALL_DJEV_RERANK` stays off. A djev that *replaces*
the cross-encoder only has to match it, which is #1336.

**Carry the caveat anyway.** The labelled set is 20 queries and 50 doc labels,
and the eval block above `RECALL_QMD_FUSION` (`agent_mcp/vault.py:242`) puts the noise floor at 0.02 MRR. Reproducing +0.09
three times against a deterministic baseline is much stronger than one run, but
it is still twenty questions. The absolute latencies above were taken on a box
that was also running the test suite. The comparison between arms is fair,
because both paid that cost; the comparison with the ceiling is not.
`latency_ms_avg` is reported, never gated. Quality is what the paired promotion
check compares.

The inverse-cloze result the arm exists to re-test properly: djev MRR 0.766 /
recall@1 0.64 over 16 candidates, against 0.498 / 0.29 for lexical Jaccard and
0.146 / 0.00 for random, at 662 ms for 16. **Jaccard is a weak baseline**, and
that comparison decides nothing.

### 8.1 djev ranks the recall (#1336, 2026-09-21)

The arm above puts djev on top of qmd's cross-encoder, which is slower and has
to show a gain. What landed instead **replaces** the cross-encoder, which only
has to match it (Alan: equal accuracy plus throughput is a win).

- **The pool is the ceiling, not djev.** No ~32-row pool holds as many findable
  documents as collection-240 did (phase 0 on #1336). One 128-token canvas holds
  32 rank rows, so djev ranks at most 32 (`rank(max_n=32)`, capped at
  `CANVAS_CHUNK_QUESTIONS`).
- **A bracket over the pool — ranking by "tournament", head-to-head over cohorts —
  was measured the same day and rejected: worse on every metric, hit −0.046 and
  MRR −0.035, at 2.7× slower** (1.4 s against this seam's 0.52 s p50). A bracket
  trades one listwise read for a cohort call per round, and `MAX_SEQS=1` (§2.2)
  serialises them, so its latency grows with the bracket's depth: #1474's own arms
  price two calls on the same engine at 1,016 ms over 48 rows and 1,266 ms over 64.
  Its record is the row in `architecture/retrieval.md` §4 "What was measured and not
  kept", the table every rejected retrieval mechanism lands in. That row was the
  mechanism's only record anywhere in this tree until #4788 wrote it here too, and
  the bracket was re-filed as untried work on 2026-12-02 for exactly that reason.
  Grep that table before rebuilding a reorder.
- **On the same ≤32 rows, djev beat qmd's cross-encoder** (87-query pinned eval):
  doc_hit 0.471 vs 0.425 (+0.046 [+0.011, +0.092]), NDCG@10 0.274 vs 0.214
  (+0.060 [+0.004, +0.114]), 0.51 s vs 1.04 s per recall. Full-length
  candidates ranked worse than 160 chars, and `samples: "auto"` was 200 ms slower
  and worse than one read. A repeat of one read gave the same recall outcome on
  87/87 queries, which is not the same thing as a deterministic read: the
  scores behind it do not repeat (§8.2).
- **The TOOL rank path pays the same penalty on its own canvas** (#3377,
  measured 2026-10-26), so the line above is no longer this page's only
  `samples` datum. `djev_rank` ranks up to 16 candidates through
  `rank(chars=1200)` — fewer, longer rows than the recall's 32 x 160 — and over
  the 21 real tool calls on this box `auto` was **4 reads on 21/21** at a 323.9
  ms median against 1 read at 133.9 ms: **+190 ms median** for reads that left
  the top pick identical on **20/21** (the full order moved on 9/21, τ
  0.717-0.905). `djev_rank` now pins `samples=1` on the same evidence, and
  `agent_mcp/djev.py`'s handler comment carries the numbers. The decide seam is
  the one that stays on `auto` (§11).
- **Deployed shape:** global fusion's 20-row head + floors 2/2/2 for autonomy,
  architecture and skills, cross-encoder off, `rank(chars=160, samples=1,
  max_n=32, timeout=4)`, seam `recall_rank` (`RECALL_DJEV_HEAD`, `_FLOOR`,
  `_CHARS`, `_SAMPLES`, `_TIMEOUT_S`). The 32 is not one of those names any
  more: the pool comes from `recall_djev_pool()`, which reads `canvas_rows()` at
  call time, so the width lives in `app/djev.py` alone and a narrower canvas
  narrows the recall's request with no second constant to edit (#2112). The head
  and the floors stay measured numbers — 18 + (2+2+2+1) x 2 = 32 with the
  episodic floors on, which `tests/test_episodic_recall.py` checks against
  `recall_djev_pool()` rather than a literal. Each row is the title and qmd's
  snippet through `strip_qmd_snippet` (#1467, 2026-09-25): unstripped, qmd's
  diff header and line prefixes left ~40 of the 160 characters for document
  text, and stripping them gave NDCG@10 +0.036 [+0.001, +0.075] as a pure
  reorder (§13). Against the cross-encoder path on
  one pin: doc_hit 0.517 vs 0.494, MRR 0.256 vs 0.201, NDCG 0.275 vs 0.234,
  doc_recall 0.357 vs 0.361. Every paired interval includes zero, and p50 is
  0.52 s vs 2.18 s.
- **Fail open, to the better answer.** `None` or a raise from `rank` re-runs
  the recall on the cross-encoder path rather than serving fusion order (0.05
  MRR worse). `app/qmd_health.py::note_ranker` counts it, logs it and rings
  `announce()` once per 30 minutes. The shadow seam does not run when djev
  ranks, nor inside that fallback. **The reason it logs is the cause the caller
  hit** (#2112): an engine that did not answer still reads `djev did not answer`,
  a split reads the canvas split whose scores are not comparable, and a raise
  names its own exception type — because the degraded line and the toast
  interpolate that string verbatim, and one sentence for all three made a
  misrouting look like an outage.
- **The line holds:** this orders documents and gates nothing. `RANK_MAX_N`
  stays 16 for every other caller.

### 8.2 djev does not repeat itself (2026-09-21)

Identical requests get different scores. Replayed straight at vLLM `:8010` with
the structured server's own body for one 32-row recall rank:

- the argmax at all 123 canvas positions was identical on every run, and the
  seeded canvas came back the same (91 of 123 positions reproduce it, every run);
- the label logprobs the rank score is built from moved by **1-3 nats** between
  identical requests (slot 0, second label: -6.96, -5.67, -5.81). The top pick
  holds; ranks 3 and below shuffle;
- **ruled out, by booting djev by hand with one change each:** the prefix cache
  (a fresh `cache_salt` per request varies as much), CUDA graphs and compile
  (`--enforce-eager` varies), async scheduling (removed, still varies), and
  sampling (the read-only path draws nothing; one denoise step);
- **left:** the kernels, the MARLIN NvFp4 MoE backend (weight-only FP4 on the
  3090) or TRITON_ATTN. The bisect is #1357, and it needs djev down for about
  two minutes a variant.

**Resolved 2026-09-24 (#1361): `BATCH_INVARIANT=1` repeats exactly.** Measured
in production's shape (a seeded canvas, one read,
`eval/djev/seeded_canvas_probe.py`), the incumbent moved 0–0.37 nats warm and
1–2.2 cold, and batch-invariant mode read 0.0000 in both. No single kernel was
the cause; the fix is the mode as a whole. It shipped the same day at +26 ms
recall p50 and 81,920 context, down from 131,072 (§2.2;
`eval/djev/kernel_bisect_2026-09-24.md`). The unseeded probe the item was filed
with can never read zero, because an unseeded canvas is drawn from an RNG.

For a recall this costs little: the top result is stable. For a paired eval it
is fatal, because two arms running the same code ask djev the same questions
and get different answers. On 2026-09-21 the regression check rolled back two
promotions that touched no retrieval code, for one query's worth of doc_hit.
So `app/djev.py` has a **replay**, used only by evals. One comparison's arms
share an sqlite file (`LLOYD_DJEV_REPLAY`); a request the anchor arm already
asked is answered from its answer, a request only this arm asks is drawn fresh
and counted, and a failure is counted and never stored. The regression check
reads those counts to pick its noise floor and to refuse an arm djev did not
answer (`architecture/automod.md` §8.1b). Production never sets the variable.
The replay stays after #1361: it costs nothing, and any boot without
`BATCH_INVARIANT=1` (an attended trial, a bisect arm) brings the noise back.

---

## 9. Using it

### 9.1 From a turn

**The model is told in its system prompt, not only in the tool descriptions**
(2026-09-25). In the first four days djev was called from one session of ~900,
and from no worker turn: a description is read at call time, after the model
has already decided to reason a ranking out in tokens. `app/prompt_builder.py`
carries a constant "Fast decisions" paragraph beside the web-lookup and
code-navigation ones, on chat and worker turns both. It names the shapes that
pay (rank, shortlist, classify, triage several things against stated
criteria), says to trust the order and the label and never a cutoff, and says
a single judgement already in hand needs no call. Both descriptions lead with
"instead of", which is what the ToolSearch catalog gist keeps.
`tests/test_djev_fast_decisions.py` pins all of it.

- **`djev_rank` is a final stage over a shortlist**, never the retrieval
  itself. Shortlist with `vault_search`, `vault_recall` or a grep, then rank the best
  12. Use the *order*. Do not read meaning into a score's absolute value, or
  compare scores from two different calls.
- **`djev_decide` is for classifying and ordering one piece of text** when the
  primary would otherwise spend a turn on it: which of N buckets, how severe,
  does it mention X. Batch the questions into one call; the 25th question
  costs ~1 ms. Keep the option order fixed across calls you mean to compare.
  Never act on `value > 0.5`.
- Read `label_mass` before trusting an answer, and treat
  `warning`/`warning_uninformative` as "no answer".
- Two different errors come back, and they want opposite reactions. "djev did not
  answer" means carry on with what you had. "djev rejected the arguments" means the
  engine is up and said what is wrong with the call — fix the shape and retry. A
  `noul` question's `criteria`, if given at all, must be
  `{"true": <what makes it yes>, "false": <what makes it no>}`; a bare sentence is
  refused (#3376: 9 of the 15 `djev_decide` calls ever made were that mistake
  reported as an outage).

### 9.2 From code

```python
from app import djev

out = djev.ask_sync(state, questions, seam="my-seam", floor=None)   # or: await djev.ask(...)
if out is None:
    ...                              # djev did not answer: carry on unchanged
elif out.cross_chunk or out.uninformative:
    ...                              # not an answer you can use
else:
    a = out["severity"]              # Answer: value, label, confidence, label_mass, low_trust

rows = djev.rank(query, shortlist)   # ≤16 (max_n, at most 32), else ValueError; None on failure
```

- Name a `seam` on every call. It is how `djev_status` reports latency per
  caller.
- On the event loop, use `ask`, or `asyncio.to_thread(djev.rank, …)` as the
  tool does. Never call `ask_sync` on the loop.
- Question shapes that a result depends on belong in `eval/djev/schemas.py`,
  not in a literal at the call site. Copy `criteria` with `dict(...)` so
  option order survives.

### 9.3 Adding a seam

1. Freeze the question as a `Schema` in `eval/djev/schemas.py`, with `seam`
   set. It starts with `threshold=None` and `label_mass_floor=None`.
2. Add the seam name to `djev_shadow.SEAMS`, and give it a line under
   `djev.shadow.seams` in config.yaml. A seam absent from that map is **on**.
   Then write the name into the two places **this page** restates the roster, or
   the next reader learns the old set: the seam line in the opening diagram,
   under `app/djev_shadow.py`'s arrows, whose names must be exactly `SEAMS`; and
   the `summary:` in the frontmatter above, which may count the seams only if the
   count still equals `SEAMS` — dropping the number there is the cheaper edit,
   and is what `architecture/index.md`'s Covers row now does. Forgetting either
   used to be silent: `index.md` carried "three shadow seams" after the fourth
   seam landed, and #2699 is the page's own count sitting next to a roster of
   four. `tests/test_djev_doc_claims.py` reads `SEAMS` and fails both copies, so
   now it is a red test instead of a stale page.
3. Call `djev_shadow.shadow(...)` **where production's decision is made**, with
   `actual` = what production decided. Pass anything that needs I/O as a
   callable. Wrap the call in `try/except: pass`: a recorder may never reach
   its caller.
4. If a replay corpus exists, calibrate against it **at the seam's own request
   shape**: `replay.py --corpus <c> --batch <decisions per canvas the seam
   sends>`. Write the threshold, the floor, `calibrated_on` and
   `calibrated_hash` into the schema by hand, as the calibrated ones do.
5. Let the shadow rows accumulate, then set the floor from them
   (`replay.py --floors`). Check the log's provenance before trusting the
   distribution: the pre-#1324 fixture rows (§11) were quarantined to
   `shadow.fixtures.jsonl` on 2026-09-27, so a floor read from today's log is
   no longer fixture-dominated — but a checkout whose log predates that move
   still is, and `wc -l` cannot tell the two apart. Once this is live, a run
   appends nothing: `wc -l` on the log across a full suite moves only with
   production traffic.

### 9.4 Turning a schema into a gate

No schema is `gate_ready` today, and flipping one is its own round. Setting
the flag is the last step, after all of these hold:

- a threshold measured **at the seam's request shape** against labels that
  are ground truth, not another model's verdicts, including the hard cases
  (for entities: the 151 verified-bad merges);
- the schema's hash frozen, with `check()` passing;
- an answer to engine contention (§5.3): a production lane, or the seam's
  shadow switched off while a gated call is in flight;
- the eval result in the commit message that flips it.

The measurement half of that list is `eval/djev/calibration_ladder.py`
(#1479): batch calibration, Platt on a fitting split, then split-conformal
acceptance at error rate `alpha`, reporting the error among accepted rows and
the abstain rate on a held-out split. It refuses under 200 human labels. The
dedupe seam's 240 unlabelled pairs, drawn from its own non-fixture shadow rows,
are at `~/lloyd-data/eval/djev/dedupe-labels-1479.jsonl`.

**They are labelled, and dedupe cannot climb yet.** All 240 carry a label: 230
`different`, 7 `unsure`, 3 `same`. The ladder's first run put all three
positives outside the fitting split and Platt diverged (every test row
abstained). `cf6b572b` stratifies the splits and refuses a class under
`MIN_PER_CLASS` (20), so the ladder now says so instead of fitting. A dedupe
gate needs positives the seam's traffic barely produces: at 3 in 240, about
1,600 labelled rows to reach 20.

### 9.5 Switches

| To turn off | Do |
|---|---|
| everything (engine, client, seams, card) | `djev.enabled: false`, then `round restart` (backend and aggregator) |
| one seam's recording | `djev.shadow.seams.<seam>: false` |
| all recording | `djev.shadow.enabled: false` |
| recording in one process | `LLOYD_DJEV_SHADOW=0` |
| the tools | `mcp_servers.lloyd-mcp.disabled_tools: [djev_rank, …]` |
| the rerank arm | it is off: `RECALL_DJEV_RERANK = False` |
| djev as the recall's ranker | `RECALL_RERANKER = "qmd"` in `agent_mcp/vault.py` (the cross-encoder takes over, and the `rerank` seam wakes) |
| the action reviewer | `harness.action_review.mode: off` |
| the voice addressee gate | `livekit.conversation.addressee: shadow` (log only, the zone drops) or `off`, then restart `lloyd-agent-worker` |

---

## 10. Running and checking it

```bash
curl -s http://127.0.0.1:8011/health                       # {"status": "ok"}
~/.local/share/uv/tools/supervisor/bin/supervisorctl -c agent-services/supervisor/supervisord.conf status agent-djev
tail -f ~/lloyd-data/logs/services/agent-djev.log

# reproduce the tables above
.venvs/lloyd/bin/python agent-services/bin/bench-djev.py all
.venvs/lloyd/bin/python agent-services/bin/bench-djev.py headline --idle-probe

# calibrate against a recorded corpus
.venvs/lloyd/bin/python eval/djev/replay.py --corpus clusters --limit 200 --balance --swap-probe
# (--corpus reverted returns nothing since the 2026-09-22 wipe, §7.2)
.venvs/lloyd/bin/python eval/djev/calibration_ladder.py --help   # §9.4
.venvs/lloyd/bin/python eval/djev_name_prior_probe.py --help     # §7.4
.venvs/lloyd/bin/python eval/djev/replay.py --floors      # from the shadow log

# the adoption arm
.venvs/lloyd/bin/python eval/run_eval.py --label djev-rerank --djev-rerank
```

`djev_status` from a turn gives the same picture from inside the aggregator.

`_pipeline/` is gitignored derived data, so a clone or a worktree has an empty
one, and every corpus reads as "no rows". That is indistinguishable from a
corpus that ran out. Set `LLOYD_DJEV_CORPUS_ROOT` to the live
`_pipeline/memory-graph` directory. It moves the `entities`, `reverted` and
`edges` corpora. `dedupe` and `clusters` always read
`~/.local/state/lloyd-automod`, and entity definitions come from
`VAULT_FACTS_ROOT`/`LLOYD_FACTS_ROOT`. A run that finds nothing prints where it
looked.

The bench refuses a busy engine through `vllm_metrics.wait_idle`, the one
definition of idle. djev serves one sequence at a time, so a neighbour does not
merely add noise. It serializes in front of every read, and the whole table
shifts.

Tests: `tests/test_djev_client.py`, `test_djev_tools.py`,
`test_djev_fast_decisions.py`, `test_djev_schemas.py`, `test_djev_shadow.py`,
`test_djev_shadow_isolation.py`, `test_djev_rerank_arm.py`,
`test_recall_djev_ranker.py`, `test_djev_replay.py`,
`test_djev_calibration_ladder.py`, `test_djev_name_prior_probe.py`,
`test_djev_determinism_probe.py`, `test_djev_doc_claims.py`,
`test_start_djev_flags.py`, `test_agent_djev_supervisor_semantics.py`,
`test_action_review.py`.

| Path | Holds |
|---|---|
| `app/djev.py` | the client |
| `app/djev_shadow.py` | the shadow recorder |
| `app/llm_slots.py` | the slot switch shared with the secondary |
| `agent_mcp/djev.py` | the three tools |
| `agent_mcp/vault.py` | the recall ranker (§8.1), the rerank arm and the `rerank` seam |
| `agent_mcp/backlog.py`, `scripts/memory/entity_semantic_gate.py`, `app/harness/action_review.py` | the `dedupe`, `entity` and `action_review` seams |
| `agent-services/voice/addressee.py`, `scripts/voice/addressee_eval.py` | the voice addressee gate and its labelled eval (§6.5) |
| `app/prompt_builder.py` | the "Fast decisions" paragraph (§9.1) |
| `app/harness/service_control.py` | refuses a background turn's restart or hand-boot of the engine |
| `scripts/service_health_check.py` | `SERVICES["agent-djev"]` declares `"port": 8011`, so a supervisor `RUNNING` line with no listener behind it shows up as a red probe, and `_switched_off()` reads `llm_slots.slots()` so a `djev.enabled: false` verdict is not an outage |
| `eval/djev/schemas.py`, `eval/djev/replay.py`, `eval/djev/calibration_ladder.py` | the registry, calibration, and the gate ladder |
| `eval/djev_name_prior_probe.py`, `eval/djev/seeded_canvas_probe.py`, `scripts/djev_determinism_probe.py` | the name-prior probe (§7.4) and the two repeat probes (§8.2) |
| `agent-services/bin/start-djev.sh`, `agent-services/setup/setup-djev.sh`, `agent-services/bin/bench-djev.py` | serving, setup, the bench |
| `agent-services/supervisor/conf.d/agent-djev.conf` | the program and every tuning knob |
| `~/.local/state/lloyd-djev/` | `shadow.jsonl` and its `shadow.jsonl.bak-<YYYYMMDD>` rotations (#4410), `shadow.fixtures.jsonl` (the 2026-09-27 quarantine), `dropped_at_shutdown.json` |

---

## 11. Known gaps (2026-09-20, re-checked 2026-10-21)

- **Neither client entry point has a `samples` default**, one read or four. The
  ~40 ms headline is `samples=1`. `ask` and `ask_sync` both take `samples=None`
  (`app/djev.py:570`, `:664`) and `_body` writes the key only when it is not
  `None`, so a caller that does not name one gets the **server's** `"auto"`
  policy (§3.3), not one read — which is what this page used to call "the
  client's default", a different claim about a different object. Both seams that
  could answer the question have now been measured, and the rulings are
  deliberately **opposite**. **`djev_rank` pins one read**: measured 2026-10-26
  on its own `rank(chars=1200)` shape, `auto` ran 4 reads on 21/21 real calls at
  a 323.9 ms median against 1 read at 133.9 ms, the top pick identical on 20/21
  (§8.1). **`djev_decide` is left on `auto`**: on that schema `auto` cost ~170 ms
  more and changed **0/15 labels** (#3376), so the extra reads buy an identical
  answer and the tool keeps forwarding whatever `samples` its caller names and
  none when it names none. Its input schema says that outright and claims no
  default of 1, because omitting the field sends no `samples` at all.
- **Engine contention** between shadow reads and tool calls (§5.3). It is
  harmless while every consumer is advisory.
- **Scores repeat only while `BATCH_INVARIANT=1` is on** (§8.2). Production
  boots with it; an attended trial or a bisect arm may not. Evals that compare
  arms still replay (`app.djev.replay_env`).
- **The voice addressee gate sits outside the registry** (§6.5): a fixed 0.7
  measured on 46 cases, no floor, no hash check. It fails closed to the old
  behaviour, which is why it is tolerable, not why it is finished.
- **No ground truth remains for `entity`** (§7.2). Any future entity gate needs
  a new human-checked set.
- **The `action_review` seam is the only one whose traffic nobody can label**
  (§6.4): 265,618 rows by 2026-10-21, none of them a labelled case, so its
  threshold question is closed as permanently-shadow rather than answered. The
  bullet here used to read "has no rows, because the pool has been paused since
  it landed" — true for four days in 2026-09-25, false from 2026-09-25T18:45Z on,
  and it contradicted §6.4 thirty lines above it.

### Closed 2026-09-21 — test runs wrote to production's shadow log (#1324)

**What it was.** `STATE_DIR`, `SHADOW_LOG` and `PENDING_DROPS` are
`Path.home()` literals bound at import (`app/djev_shadow.py:83`, re-pointed
2026-10-21 from the `:68-71` this was written against) and `_write()` opens
`SHADOW_LOG` on the recorder's daemon thread at *write* time (`:313`), so a
per-test patch could not hold: `tests/test_djev_shadow.py`
patched the three names and a queued job still drained after its `monkeypatch`
tore down, into the corpus §9.3 step 5 reads. `tests/test_backlog_dedupe.py`
and `test_backlog_spawn_loop.py` reached the seam with no shadow isolation at
all — `_djev_shadow_dedupe` gates on the lexical `similar[:3]`, which
conftest's `_isolate_backlog_dedupe` keeps supplying. Re-measured 2026-09-21
08:19Z over the live log, 96 rows spanning 01:55:15Z→08:19:15Z: 36 of its 44
`dedupe` rows carry one of the two fixture titles (32 ×
"http_fetch error body says only the status code on a quarter of calls", the first
entry of `SAME` in `tests/test_backlog_dedupe.py`, 4 × "graph_refresh is advertised
but never called by any tool" inside
`test_a_review_write_is_merged_into_an_item_that_already_covers_it` in
`tests/test_backlog_spawn_loop.py`), and 27 of its
32 `rerank` rows carry an empty `meta` — the shape of `test_djev_shadow.py`'s
direct `shadow(seam="rerank", state="s", questions={"q": {}})` calls. 63 fixture
rows in a log six hours old, and `_write()` only appends: nothing rotates them
and nothing decays.

**What closes it.** `tests/conftest.py::_isolate_djev_shadow`, one
session-scoped `autouse` fixture that moves all three globals into the session
tmp dir and **does not restore them**. The first cut restored them at session
teardown and still left a row in `$HOME/.local/state/lloyd-djev/shadow.jsonl`:
neither backlog module calls `flush()`, so a read in flight when pytest finishes
lands wherever the module points *then*, and the restore put the home path back
at exactly that moment. Session scope is also what the per-test patch needed —
`test_djev_shadow.py`'s `_isolated` now restores *to* the session dir, so a late
drain has nowhere production to go. Paths are redirected rather than
`LLOYD_DJEV_SHADOW=0` set, because
`test_djev_rerank_arm.py::test_the_eval_mutes_the_shadow_recorder` reads that
variable out of the process to prove the `os.environ.setdefault("LLOYD_DJEV_SHADOW", "0")` at the head of `eval/run_eval.py` set it; an ambient
mute would make that assertion hold with the line under test deleted.

**The check.** `FH=$(mktemp -d); HOME=$FH .venvs/lloyd/bin/python -m pytest
tests/test_backlog_dedupe.py tests/test_backlog_spawn_loop.py -q` → 72 passed,
and `$FH/.local/state/lloyd-djev/shadow.jsonl` **does not exist**. That command
is `tests/test_djev_shadow_isolation.py::test_a_child_pytest_run_leaves_no_shadow_log_in_its_home`,
which failed on the base commit naming `['dedupe', 'dedupe']` in the file. The
pin runs one extra node — this file's own create test, which calls `flush()` —
so a recorder that recorded nothing anywhere could not pass it, and then
requires a `dedupe` row naming that fixture to exist somewhere in the child's
tree and not under its `HOME`: the positive control is the parsed row, not a
directory that `mktemp` made anyway. Its three siblings pin the three globals
together, the seam driven by a real `backlog_write_task` create, and the drain
race at its mechanism; `tests/test_djev_doc_claims.py` pins this paragraph.
`HOME` is redirected rather than the path patched because the globals
bind at import — a patch cannot imitate a fresh process, and a fresh process is
what a test run is. `scripts/automod/gate.py::_child_env` hands its pytest the
real `HOME` (`grep -n DJEV scripts/automod/gate.py` → 0 hits), so this fixture,
not the gate's environment, is what covers the suite every promotion runs — and
what the gate's own suite cannot show is the real log's line count across a full
run, which is why that count is a person's post-landing check.

**What is left, and it is a person's call.** The 63 fixture rows counted at
08:19Z — 36 `dedupe` under the two titles above plus 27 `rerank` with an empty
`meta` — stayed in the log when this closed: a code round does not edit a live
state file. The count is a snapshot and rises by a couple of rows every time
anyone falsifies this pin by removing the fixture, so the call was to quarantine
by the RULE (drop `rerank` rows with an empty `meta`, and `dedupe` rows whose
`meta.name` is one of those two titles), never by taking the last 63. Until that
happens any floor read by `replay.py --floors` is fixture-dominated. Once this is
live, `wc -l ~/.local/state/lloyd-djev/shadow.jsonl` across a full-suite run
should move only with production traffic.

Re-counted by that rule on 2026-09-25: 65 rows of 346, still in the log.

**The person's call was made, on 2026-09-27, by that rule.** Read at
2026-10-21: `~/.local/state/lloyd-djev/shadow.fixtures.jsonl` holds 65 rows —
38 `dedupe` under the two titles above and 27 `rerank` with an empty `meta` —
beside `shadow.jsonl.bak-20260927`, and the live `shadow.jsonl` carries **zero**
rows of either shape: no `dedupe` row names either fixture title, and all 9 of
its surviving `rerank` rows carry a `meta`. So the residue this record owed is
paid, `replay.py --floors` is no longer fixture-dominated, and the two dated
figures above are the leak's history, not the file's state. What the rule does
**not** fix is provenance: a clone, a worktree, or a log that predates the move
still reads as a clean corpus while being nothing of the kind, and `wc -l`
cannot tell them apart (§9.3 step 5).

### Closed 2026-10-21 — `djev_rank`'s fixed 0.5 cutoff (#3115)

**What it was.** The tool's own annotation, present since the wiring commit
`e0d245db`: every row whose `label_mass` fell under 0.5 was listed as
`low_label_mass_indexes`, and nothing in the response said where 0.5 came from.
0.5 sits inside the band healthy listwise reads measure — n=16 gave 0.446,
0.807, 0.965 and 1.000 across four corpora (§7.3) — so the flag could fire on a
row the design calls healthy, and a reader could not tell it from a calibrated
judgement. `architecture/djev.md` §12 rule 1 is the sentence it violated.

**The fix, and why the lookup is by schema name.** `agent_mcp/djev.py::_rank_floor`
now asks the registry, and it deliberately uses `schemas.get("rerank")` rather
than `schemas.floor_for("tool:rank")`: `BY_SEAM` has no `tool:rank` key, so a
seam-keyed lookup returns `None` because the key is *missing*, which is the same
value an unmeasured schema returns and the two states are indistinguishable in
the one place the difference matters. Whatever the registry holds is also
threaded into `djev.rank(..., floor=...)`, so the per-row `low_trust` §4
describes is real instead of structurally false, and the emitted rows carry it
(§5.1).

**What it does NOT fix.** `rerank.label_mass_floor` is still `None` — that is
calibration's call, not a code change (§7.3). This record pointed at
`eval/djev/replay.py --floors` as the thing that would fill it in, and #3378
retired that pointer: the sole writer of a `rerank` shadow row is
`vault._djev_shadow_rerank`, which the kill switch reaches only with
`RECALL_RERANKER` pulled back to `qmd`, so while djev is the recall's ranker the
seam is structurally dark (§6.1) and `--floors` re-prints a frozen corpus rather
than an accumulating one — probe 2026-10-26: 84 `label_mass` answers over 9
requests, from the 2026-09-21 and 2026-10-11 rollback windows. The reopen
condition is a real ranker rollback: only if djev stops being the recall's ranker
does the seam record again, and `--floors` reporting `n` past 84 says it has. So
today's annotation is still 0.5; what changed is that the payload says so,
naming the key
`low_label_mass_cutoff_source: "uncalibrated_fallback"` next to
`label_mass_floor: null` (§5.1). The annotation is still advisory: no ranking is
ever refused on it (§8.1).

**The second 0.5 stays.** `app/djev.py:307` renders a `noul` answer's label as
`"yes" if p >= 0.5 else "no"`. It is a rendering of a binary argmax, not a trust
gate, and #3115's live defect was the unowned annotation, not the count — the
claim that 0.5 appeared nowhere else was overstated and is not repeated here.

`git grep -n "label_mass" -- agent_mcp/djev.py` shows the comparison reading
`cutoff`, and the keys above in the returned body; the assertions are
`tests/test_djev_tools.py` (`-k rank`) and `tests/test_djev_doc_claims.py`.

---

## 12. Rules, short form

- A fixed 0.5 threshold is meaningless. Calibrate per schema, and freeze the
  schema, option order included, once calibrated.
- Order-averaging is not the fix, and `noul` is not automatically safer than
  `choice`. Pick framings by measurement.
- Option names are read, not only their order (§7.4). Name each option for
  what its description says, and freeze the name with the schema.
- Never sort a ranking across canvas chunks.
- Surface `label_mass` everywhere, and set its floor from data **of the same
  request shape**.
- A floor cannot catch a degenerate ranking. The equality check is a second,
  separate flag.
- Fail open at every layer. A dead engine costs the advice, never the work.
- A shadow hook goes where production's decision is made, not where a knob
  would make one.
- An eval arm is code in the handler, not a log.
- djev stays out of `models:` and out of `resolve_model_alias`.
- djev orders the vault recall (#1336); qmd's cross-encoder is its fallback,
  and the fallback is counted, never silent.
- djev's seeded reads repeat only under `BATCH_INVARIANT=1`. An eval that
  compares two arms replays its answers per request anyway (§8.2), and never
  takes djev down while a regression check holds `regression.lock`.
- A gate on djev is the exception and has to say so where it lives. Today
  there is one, the voice addressee (§6.5), and it fails closed to the
  behaviour it replaced.

## 13. Research pass 2026-09-24 — where else djev can earn its card

A one-day survey (three web sweeps, every local claim measured on the box) of
what else this engine could do for recall, retrieval statistics and the
primary's load. The ranked proposals are backlog #1467–#1479; this section
keeps the findings that should not be re-derived.

**What the tree said first.**

- `vault_recall` was called 24 times in 7 days of sessions, all from worker and
  autonomy platforms, none from a chat; p50 ~0.58 s. Recall *speed* is not a
  lever anyone feels. Quality is: doc_hit 0.65 / MRR 0.33 on the nightly.
- **djev was ranking rows of which ~40 of 160 characters were document text.**
  `_djev_doc_text` handed it `title + qmd snippet`, and the snippet carries
  qmd's diff header (`2: @@ -1,4 @@ (0 before, 153 after)`) and an `N: ` prefix
  on every line. `strip_qmd_snippet` (#994) existed in the same module for
  `vault_search` and the prefetch injection and was never wired into the djev
  row. Measured on a pin, 86 queries, paired, BI=1 (#1467):

  | arm | MRR | Δ MRR [95%] | better/worse | NDCG@10 | Δ NDCG [95%] | latency |
  |---|---|---|---|---|---|---|
  | base | 0.319 | — | — | 0.357 | — | 663 ms |
  | base, repeat | 0.328 | +0.009 [−0.001, +0.027] | 2/1 | 0.363 | +0.006 | 662 ms |
  | **strip, 160 chars** | **0.364** | **+0.044 [−0.003, +0.093]** | **16/7** | **0.393** | **+0.036 [+0.001, +0.075]** | **559 ms** |
  | strip, 240 | 0.330 | +0.010 | 15/9 | 0.365 | +0.008 | 655 ms |
  | strip, 320 | 0.323 | +0.003 | 12/14 | 0.356 | −0.000 | 737 ms |

  doc_hit and doc_recall are identical between base and strip-160: a pure
  reorder. Wider rows give the gain back, as #1336 found. The row is shorter
  after the strip, so the read is faster, not slower.
- The primary's load is agent turns (557 turns, 62M input tokens in 7 d), not
  micro-decisions: Inner Voice made 296 observer calls in the week, two of them
  non-noop. The one large decision workload is task #74's mention classifier:
  26,090 never-judged `mentions` edges, two primary calls each (#1472).
- `/v1/raw/chat/completions` generates text at ~140 tok/s, output prefixed with
  a literal `thought\n`. Every ex-secondary job (voice rewrite, titles, capture
  summary, fact extraction) routes to the primary since `secondary_enabled:
  false` (#1476).
- Unused request features: `depends_on`, `ask_if`, `alone`, `think`,
  `chunk_rows` + `chunk_prompt: shared` + `sequential`, `ask`. `MAX_SEQS=1`
  makes every parallel-chunk ranking design unaffordable. The vendored
  djev-spark is at 1444f3e (2026-09-19); upstream merged constrained-vocab reads
  (vllm#58216) on 2026-09-24 (#1477).
- The facts leg is ordered by token overlap (`fact_score`), never by djev (#1470).
- On 81–86 paired queries the minimum detectable effect is about +0.09 MRR /
  +0.12 doc_hit at 80% power. Most recall ideas promise +0.02–0.06. Growing the
  gold set from real recalls is the precondition (#1471), and djev must never
  judge the set djev is scored on (Clarke & Dietz, arXiv 2412.17156).

**From the literature, what fits the rules in §12.**

- DiffuRank (arXiv 2602.12528) is `rank` with a binary label per slot instead of
  four; matches RankZephyr at a third of the latency (#1468).
- FIRST (2406.15657) reads a whole top-heavy ranking from one position's logits
  over single-token identifiers; on djev that is one `choice` row beside the 32
  score rows, promote-only, de-biased by a content-free CapCal read
  (2604.10150) (#1469).
- REALM pivots (2508.18379) and RefRank (2506.11452): the same anchor rows in
  every chunk make chunks comparable; JointRank (2506.22262) and TourRank need
  `MAX_SEQS` > 1 (#1474).
- Cyclic permutation is the one label-free order-bias fix that also raised
  accuracy; two-stage prompting and per-option scoring made it worse
  (2608.11947). Per-slot yes/no on a diffusion canvas is order-invariant; an
  all-masked multi-slot readout collapses onto the first slot (2608.14649).
- Ordinal 3–5-way labels flip; binary and listwise are stable, and PriDe /
  contextual calibration do not fix label-order bias (2608.08869).
- A gate becomes trustworthy through conformal singleton-set acceptance on
  ≥200 labels (Conformal Cascade, 2607.25018), after batch calibration
  (2309.17249) and Platt; only the tails are reliable (TH-Score, 2508.06225).
  That is the ladder §9.4 asks for and no schema has walked (#1479).
- AgentDiet (2509.23586): a cheap side model ordering tool results by
  droppability cut agent input tokens 40–60% at ±2 pts (#1473).
- Entity resolution: select-from-a-block beats pairwise by 5–15 F1 (COLING
  2025); Alper (2605.25814) spends the model only on boundary pairs (#1478).
- Title-chain chunk prefixes on a markdown KB: MRR@5 0.374 → 0.463 with no LLM
  (2608.00824); complete-list fusion (2608.07152); a tuned convex α beats RRF
  from a handful of labels (2210.11934). All fork work (#1475).

**What became of them** (re-checked 2026-09-25; the #1477 row re-checked
2026-10-21). Two landed, one is fork work that landed, and ten were measured and
closed `rejected`:

| item | idea | outcome |
|---|---|---|
| #1467 | strip qmd's diff formatting from the ranked row | **landed** `3647eeae`: NDCG@10 +0.036, a pure reorder, faster |
| #1468 | binary relevance rows (DiffuRank) | rejected: ~10 ms faster, ranks clearly worse |
| #1469 | a FIRST-style top-1 `choice` row | rejected: disagreed with the score rows on 55/86 and was worse when it did |
| #1470 | djev orders the facts leg | rejected: one query better in 86, +280 ms |
| #1471 | grow the gold set from real recalls | rejected: 6 usable recalls in the whole retained history |
| #1472 | rank the `mentions` backlog | rejected: AUC 0.47 and 0.55, no signal (§7.2) |
| #1473 | droppability ordering for compaction | rejected: ~6% less re-prefill, planted fact cleared more often |
| #1474 | anchored or sequential chunks past 32 rows | rejected: more documents found, head ordered worse, ~0.5 s slower |
| #1475 | qmd fork first-stage changes | **landed** in the fork: complete-list fusion at depth 100 |
| #1476 | djev generates for the ex-secondary jobs | rejected: equal score, worse spoken form, slower than an idle primary |
| #1477 | rebuild on the 2026-09-23 upstream | closed 2026-09-25 as rejected: trialled end to end and not adopted — its `--constrained` read pins `label_mass` to 1.0, which would empty the trust signal (§7.1) |
| #1478 | djev as cluster pair judge and entity second vote | rejected: no ground truth left to show a gain (§6.3) |
| #1479 | the calibration ladder | **landed** `a0cb33de` + `cf6b572b`; dedupe cannot climb it yet (§9.4) |

**Not filed, on purpose.** Per-turn tool shortlisting (the catalog sits in the
KV-cached position-0 prefix; a per-turn subset makes every prefix unique). An
Inner Voice pre-screen (296 calls a week). Rewrite selection (oracle ceiling
+3 nDCG, 2603.13301). Interleaving (no traffic). Late chunking (Qwen3-Embedding
is causal, last-token pooled). Attention-based in-context reranking (ICLR 2025)
fits a bidirectional model but needs attention read out of the vLLM patch.

## 14. Candidate replacements: decider-35b-a3b and decider-4b v2.1 (2026-09-25)

[Mapika/decider](https://github.com/Mapika/decider) models answer the same `POST /v1/systemone` request shape as djev, with a
different readout: the prompt ends at `Answer: (` and the answer is the softmax of the option-letter logits at one position,
at the checkpoint's fitted temperature. No diffusion, no canvas. Two were staged for the bake-off below, both
Qwen3.5 hybrids (Gated DeltaNet +
every fourth layer full attention):

| | decider-35b-a3b v1 | decider-4b v2.1 |
|---|---|---|
| base | Qwen3.5-35B-A3B-Base, 3B active | Qwen3.5-4B-Base, dense |
| checkpoint here | `Mapika/decider-35b-a3b-nvfp4`, 19.6 GiB | `Mapika/decider-4b`, bf16, 7.8 GiB |
| runs on the 3090 as | weight-only NVFP4 Marlin, **not** the build its card measured | exactly as published |
| temperature | 1.08 | per type: choice 1.110, noul 1.560, score 1.287 |
| repo's own tables (bf16, B300) | ahead on accuracy and calibration | ~2.5 points behind on the regression set |
| JevBench public hard tier | 0.676 (djev 0.676) | 0.649 |

`4b-v2` (decider-4b v2, the same repo at `49564dd`, one global T 1.935) is staged too: JevBench v1.4.2 ranks it #1 with 34.7%
sealed accuracy, against 31.5% for the 35B, so the repo's own tables favour the 35B and the independent board does not. Nothing here assumes either beats
djev on Lloyd's traffic; the recall eval decides.

- **Nothing of the candidate can run, and no file of it is left in the tree.** Its
  supervisor unit and engine launcher came out on 2026-11-11 (#4029). Its installer,
  `setup-decider.sh` in the setup directory, outlived them by two weeks only because no
  round had claimed the one setup path #4037 admitted for its deletion; it was deleted on
  2026-11-25 by the commit "#4457: agent-services/setup/setup-decider.sh is deleted, the
  last tracked piece of the decider experiment". Nothing supervised `:8012` by then, so it
  was a script with no program to prepare. No checkpoint was ever installed on this box. The
  bake-off below is the surviving record, alongside
  `eval/measurements/reasoningbank-2026-09-25.md` and
  `eval/measurements/retrieval-card-2026-09-25.md`.
- **Bake-off, 2026-09-25** (`eval/djev/bakeoff.py`, results under `~/lloyd-data/eval/djev/bakeoff-2026-09-25/`): identical
  requests, one at a time, on GPU 2. Recall = 86 frozen pools of the gold set, top 20; JevBench = its 231 public items and
  its own scoring; voice = the 46 addressee cases at 0.7.

  | arm | recall MRR / p50 | JevBench hard / all / p50 | voice FA, missed / AUC / p50 |
  |---|---|---|---|
  | djev, no thinking | 0.287 / 356 ms | 0.694 / 0.844 / 320 ms | 0, 2 / 0.992 / 304 ms |
  | djev, think 512 | 0.332 / 4,279 ms | 0.712 / 0.857 / 2,163 ms | 1, 0 / 0.987 / 1,791 ms |
  | decider-4b v2.1 | 0.284 / 3,671 ms | 0.658 / 0.831 / 47 ms | 5, 2 / 0.941 / 39 ms |
  | decider-4b v2 | 0.281 / 3,682 ms | 0.667 / 0.835 / 47 ms | 4, 1 / 0.952 / 38 ms |
  | decider-35b | 0.281 / 3,656 ms | 0.640 / 0.805 / 80 ms | 0, 8 / 0.977 / 79 ms |

  No arm's accuracy difference from djev is outside its 95% paired interval. Thinking moves accuracy up and costs 6-12x
  at 512 tokens; at 4096 (stopped after 26 recalls) thoughts closed on their own at ~1,950 tokens and a recall took
  12.9 s p50, which rules it out for Lloyd's latency. The deciders are 4-8x faster on single decisions and 10x slower
  on recall in this request shape (isolated levels: ~128 rows a recall), and weaker on voice. Kept: djev, no thinking.
- **Not a drop-in.** decider sends no `diagnostics`, so `app/djev.py` would read `label_mass` 0. A `score` question with
  isolated levels is one row per level, so a 32-candidate recall is ~128 rows; the request shape is part of the measurement.

## Review log

- **2026-10-21 — `stale`, corrected against HEAD `1e665dbc`.** Every named path,
  test, constant and config key still lands (`app/djev.py`'s `RANK_DEFAULT_N`/
  `RANK_MAX_N`/`SERVED_CANVAS_ROWS`/`CANVAS_CHUNK_QUESTIONS`, `SEAMS`,
  `queue_max`, the registry's five thresholds and four floors, the recall
  constants, the 16 test modules, the `:8011` health endpoint answering
  `{"status": "ok"}`), so the mechanism is what runs. Four statements had come
  untrue. §11 still said `action_review` had **no rows** while §6.4 said it was
  the busiest seam 30 lines above; the live log says 265,618 rows through today.
  §6.1, §9.3 step 5 and this page's own 2026-09-21 entry all said the fixture
  quarantine was still owed — it was made on 2026-09-27, by the rule the record
  asked for: `shadow.fixtures.jsonl` holds those 65 rows and the live log has
  none of either shape, so `replay.py --floors` is no longer fixture-dominated.
  §11 attributed the `samples` default to the client, which has none. §13 called
  #1477 open; it is closed `rejected`. Re-pointed two anchors that had moved
  (`app/djev_shadow.py`→`:83`, `:295`→`:313`, and `agent_mcp/backlog.py`→
  `:613-616`, whose flag is `judged` now), refreshed the seam volumes from the
  live log, added the rerank seam's two 2026-10-11 production rows and the
  name-prior probe's two monthly reproductions. Filed #3112 (`djev_decide`'s
  `samples` description), #3113 (`SchemaDrift` names a `--calibrate` that does
  not exist), #3114 (the dedupe row still cannot say why it was not eligible,
  the gap #934 closed without fixing) and #3115 (`djev_rank`'s hardcoded 0.5).

- **2026-09-25 — refreshed against HEAD `cd72bc92`.** Checked the client,
  tools, schemas, recorder, seams, config and committed conf against the tree
  and the live log. Added what had landed with no line here: the voice
  addressee gate (§6.5), the name-prior result (§7.4), #1361's resolution of
  the repeat problem (§8.2), #1467's row strip (§8.1), the ladder's labels and
  first run (§9.4), and the outcomes of #1467–#1479 (§13). Corrected what had
  gone stale: `rank`'s signature, the per-call arm knobs (now eval-only), the
  lost `reverted` corpus, the #1478 second-judge verdict, the `edges` claim
  (#1472), the counters, the seam and consumer tables, and the test list.
  Recorded that `action_review` has no rows because the pool is paused.

- **2026-09-21 — #1324 closed, and the entry below is superseded on this
  point.** It recorded "§11's fixture counts … with the leak still live
  (#1324)"; §11 now carries that leak under a Closed subsection instead, and
  `tests/conftest.py::_isolate_djev_shadow` is what closed it — one
  session-scoped autouse fixture that moves `STATE_DIR`, `SHADOW_LOG` and
  `PENDING_DROPS` into the session tmp dir and never restores them. Measured on
  this change: `HOME=$FH pytest tests/test_backlog_dedupe.py
  tests/test_backlog_spawn_loop.py` → 72 passed and no
  `$FH/.local/state/lloyd-djev/shadow.jsonl`; the rows are still recorded, but
  in the session shadow dir under pytest's basetemp (under `$FH` only when
  `TMPDIR` says so), which is the whole point — and the gate-shaped full suite
  (7,768 passed, 15 skipped, 2 xfailed)
  left the real log at 96 rows before and after. What that does NOT settle is
  in §11: the 63 fixture rows counted at 08:19Z are still in the file until
  someone quarantines them by rule, so a floor read by `replay.py --floors` is
  still fixture-dominated.

- **2026-09-21 — `current`.** Checked every path, port, constant, config key and
  measured table against HEAD `485fa6c03e31`: the engine, the three tools, the
  five-schema registry with its three thresholds and four floors, the three
  seams and their
  guards, the kill switch through `llm_slots`, and the 4,800 ms nightly ceiling
  (`workers/sources/automod_regression.py:231`) all still describe what runs.
  Two things changed: §6.2 had claimed a calibration can recover merge
  eligibility from the tags in `meta`, which is false — no tags are written
  (#934) — and §11's fixture counts are re-measured at 62 of 91 rows with the
  leak still live (#1324). `scripts/service_health_check.py` is added to the
  consumer table. The 20-query caveat on the §8 arm table is now also a stale
  denominator, since the gold set grew to 87 queries in `98fa216b` (#1319).
- **2026-11-20 (arch review): `stale`.** One shipped sentence was false, and it
  was the one §3.3 kept about the tools: since #3377 (2026-10-26)
  `agent_mcp/djev.py`'s `djev_rank` passes `samples=1` to `djev.rank`
  unconditionally, so "the tools pass one only when the model does" contradicted
  both §8.1's "rank pins one read" and the code — §3.3 now states the three
  callers separately.
  Everything else re-read clean against the live tree at fa5298e0: the ports `:8010`/`:8011`/
  `:5300` (vLLM's internal port) and the `/health` route answering `{"status": "ok"}`, the conf's
  `canvas_length` 128 / `max_new_tokens` 16 / `max_num_seqs` 1 / 5300 /
  `bfloat16` / `allow_paths`, the six-schema registry with its thresholds
  (0.208 / 0.263 / 0.217) and floors (0.50 / 0.40 / 0.80 / 0.60),
  `shadow.structurally_dark` answering with `rerank` and `shadow.seam_log`
  holding **9 `rerank` rows, newest 2026-10-11T17:44Z, dark**, which is §6.1
  unchanged, `RECALL_RERANKER` wired both ways — corrected 2026-12-20, where this
  line read `= "qmd"`: `agent_mcp/vault.py:281` ships `"djev"`, and `"qmd"` is the
  §9.5 rollback arm, as the page's own diagram and §8.1 state,
  the 0.7 addressee gate, `action_review.mode: shadow` with `warn` out of
  `MODES`, `nightly: 4800.0`, `SHUTDOWN_FLUSH_S = 5.0` through the MODULES hook,
  and `SERVICES["agent-djev"]` declaring `"port": 8011`. The name-prior result
  also holds seven weeks on: `name_prior_2026-11-16.json` reads nonce 5/38
  (0.132), identical repeat 0/38, inverted 14/38 (0.368) — one row above the
  13/38 §7.4 quotes, same verdict, and the agent-decider claim in §14 is now
  history rather than a caveat: `cb15665d` deleted `agent-decider.conf` and
  `start-decider.sh`, so nothing on this machine is aimed at `:8012`. Filed #4410, and
  fixed by it: `djev.shadow.max_log_mb` used to be a bound with no reader anywhere in
  the tree, and `shadow.jsonl` stood at 476 MB — 1.9x the cap its own config key
  declared — in a store the retention sweep does not cover either. `_write` now reads
  that key through `config()` on every append: when the log plus the incoming row would
  pass the cap it renames the log to `shadow.jsonl.bak-<YYYYMMDD>` beside it (the
  `bak-20260927` form this store already carried by hand) and refills it with the newest
  row per seam, so a rotation never leaves a seam reading `dark` for want of a row, and
  keeps at most `MAX_BACKUPS` = 2 of them. What the bound does not touch is the cost of
  reading the store: `stats()` still walks every line — measured 4.3-4.7 s warm against
  the 477 MB file on 2026-11-20 — synchronously on every `djev_status`, and whether
  capping the file is enough there is still open.
- 2026-12-20 — **stale**. Mechanism current, three claims were not. (1) The entry
  above stated the shipped recall ranker as `RECALL_RERANKER = "qmd"`; it is
  `"djev"` (`agent_mcp/vault.py:281`), which this page asserts in four other
  places, so the disagreement was inside the document — corrected in place. (2) The
  body never carried what #4410 built: §6.1 and §10 now describe the enforced byte
  bound, the dated rotation beside the log, its two-backup ceiling and the
  newest-row carry, and say what a rotation does to `shadow.seam_log`'s `rows`. (3)
  The rotation recycles the calibration corpora: `rerank` measures **4** rows live
  against §7.3's 84, and `dedupe` 491 against §6.2's 897, so the reopen condition
  that §7.3 states as `n` passing 84 cannot fire from a log the cap truncates —
  §7.3 carries the reading and the caveat, and the fix (snapshot the corpus outside
  the rotating file) is filed rather than made. Also noted, not changed: #4410's
  key name cannot be written into the body before the Review log without moving the
  anchor `tests/test_djev_doc_claims.py::_cap_passage` slices on, so §6.1 names the
  bound by its behaviour; the 2026-09-21 entry's nightly-ceiling anchor
  `workers/sources/automod_regression.py:231` has drifted to the
  `LATENCY_BUDGET_MS` block at `workers/sources/automod_regression.py:430`; and the
  eval-only `--djev-scan` arm (`eval/run_eval.py`, `scripts/djev_scan_ab.py`,
  `tests/test_djev_scan_arm.py`) is a djev decision workload this page's consumer
  list (§1, §8, §10) still does not name.
