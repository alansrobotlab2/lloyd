---
segment: architecture
relations:
  related-to: [infrastructure, engines, workers, harness]
tags: [architecture, lloyd, vllm, primary, kv-cache, gpu, throughput, benchmarks]
type: reference
status: implemented
date: 2026-12-21
---

# The primary engine: vLLM setup, tuning, throughput

`agent-llm-primary` is the only fast model on this box, and everything the
agent does goes through it. **Since 2026-12-21 the slot serves NemoChonk Nano
(§12). §1–§11 describe Qwen3.8-Flash-Next, the previous occupant and the revert
target**: what it is configured as, what the card can survive, what was measured.
[[infrastructure]] § Model slots covers the slots as a set and their identity checks.

The throughput half of this page began as the plan that came out of the
2026-09-09 stall investigation. That investigation is closed — §6 keeps it as
the reason the current configuration is what it is, because every value in §3
and §5 was chosen by it.

## 1. What actually runs

One process, launched by `agent-services/bin/start-qwen38-flash-next.sh` under
supervisord as `agent-llm-primary`. The live command line, verbatim:

```
.venvs/vllm-flash-next-main-1202/bin/python -m vllm.entrypoints.cli.main serve
               agent-services/llm/models/Inferact-Qwen3.8-Flash-Next-NVFP4
  --served-model-name Qwen3.8-Flash-Next-nvfp4 primary
  --port 8096 --host 127.0.0.1 --trust-remote-code
  --tensor-parallel-size 1
  --max-model-len 262144
  --max-num-seqs 8
  --gpu-memory-utilization 0.9345
  --enable-prefix-caching
  --enable-prompt-tokens-details
  --no-enable-log-requests
  --scheduling-policy priority
  --async-scheduling
  --enable-auto-tool-choice --tool-call-parser qwen3_xml --reasoning-parser qwen3
  --speculative-config {"method": "mtp", "num_speculative_tokens": 3}
  --kv-cache-memory-bytes 15569256448
  --limit-mm-per-prompt {"image": 20, "video": 0, "audio": 0}
  --mm-processor-kwargs {"max_pixels": 2119936}
  --quantization-config {"targets":{"re:.*lm_head$":{"weight":"fp8_per_channel_static"}}}
  --max-num-batched-tokens 4096
  --long-prefill-token-threshold 2048
  --gdn-prefill-backend flashinfer --no-enable-flashinfer-autotune
  --kv-cache-dtype fp8
  --engram-config {"cpu_offload": true}
```

Read the block against the running process, not against this page: `tr '\0' ' ' <
/proc/$(pgrep -f vllm.entrypoints.cli.main | head -1)/cmdline`. It is the tree's
own truth and it moves — `--language-model-only` was in this block until
2026-09-23, when `7c7d6d69` loaded the vision tower and the launcher swapped
that flag for the two `--limit-mm-per-prompt`/`--mm-processor-kwargs` lines
above (§3.1's image assert is what keeps the swap from silently reversing).

The last two are the flags this configuration exists for, and both come from
the conf's environment rather than the launcher's defaults: `--kv-cache-dtype
fp8` is emitted from `KV_CACHE_DTYPE` (§3), and `--engram-config
'{"cpu_offload": true}'` is the uva build's spelling of the PLE host-RAM
offload (§8) — on the older worker build the same request goes out as
`VLLM_PLE_CPU_OFFLOAD=1` plus `--distributed-executor-backend mp` instead.

vLLM main at `44693d511` (the venv is dated 2026-12-02; the wheel reports
`0.35.0rc1.dev42+g44693d511`, a cu132 build) — a **main** build, not a release, a habit that
started when the FP8 QSA path §3 depends on was newer than any release. The
history: until 2026-09-17 that path was PR #55557 overlaid from a contributor's
fork onto `0.28.1rc1.dev661+g6ee5bb0a0`; the PR merged as `dff1bde84dd6` on
09-16 and the venv was rebuilt at exactly that commit (plus #55309, the PLE
outer residual and QSA output gate fusions); on 2026-10-12 it was rebuilt again
at `a98247ab4db6` for the Qwen4Exp fusions and bugfixes that followed (the
setup script's header lists them; SETUP.md has the summary), with FlashInfer
0.7.0.post1 and its prebuilt cubins. Each rebuild goes to a new dated venv
path; the conf names its revert targets in date order — `vllm-flash-next-main-1012`
**first** (with `KV_CACHE_MEMORY_BYTES` back to 14.0 GiB, since that build at
14.5 leaves ~2,100 MiB) and the 09-17 build at `.venvs/vllm-flash-next-main`
second, which is also the launcher's own `VLLM_VENV` fallback since #3136
(`d2847a34`). **The second target needs the byte pin lowered too**:
`KV_CACHE_MEMORY_BYTES` back to 15032385536 (14.0 GiB), not the 15569256448 the
conf serves on — that build's own reading of 92,002 of 97,887 MiB at 11.5 GiB
prices 14.5 GiB at ~2,800 MiB free against the ~3,300 MiB of safe headroom stated
there, and the pairing appears in no retained log, so the figure is arithmetic and
not an observed death. It matters most exactly where it was missing: the fallback
lands on this build, so a conf that loses its `VLLM_VENV=` line and keeps the byte
pin boots a 09-17 engine at the 11-10 budget. #4449 put the value beside the venv
name in the conf comment and in the launcher's own revert entry. Neither instruction reached a venv that existed until 2026-10-21. The comment told a
human to switch to the 09-10 build, `.venvs/vllm-flash-next-main-0910`: deleted
by the 10-12 rebuild. The launcher defaulted to the BF16 worker build,
`.venvs/vllm-qwen38-flash-next`: not installed either, and never rebuilt.
Measured 2026-10-21, `ls -d ~/lloyd/.venvs/*vllm*` returns `-djev`,
`-flash-next-main`, `-flash-next-main-1012` and `-omni` — so either rollback
died at the launcher's venv check ("vLLM venv not found at $VLLM_VENV") with the
running engine already down (#3136). The launcher runs `vllm serve` through its
module since 10-12 (the `openai.api_server` module is deprecated upstream).

Two served names, deliberately: `primary` is the alias every caller in this
repo uses, and `Qwen3.8-Flash-Next-nvfp4` is what `models.primary.expect_model`
substring-matches at boot.

**The load-bearing values live in supervisord's `environment=`, not in the
launcher.** `agent-llm-primary.conf` carries `VLLM_VENV`, `KV_CACHE_DTYPE=fp8`,
`MAX_NUM_BATCHED_TOKENS=4096`, `KV_CACHE_MEMORY_BYTES=15569256448` (§3) **and
`LANGUAGE_MODEL_ONLY=0` with `MM_IMAGES_PER_PROMPT=20`** — the launcher's own
default is `1`, text-only, so a conf that loses those last two boots a
perfectly healthy engine that refuses every screenshot while
`models.primary.supports_vision: true` keeps claiming otherwise (§3.1's #1420
assert is what catches that, not the model identity check). Its other fallback is
`VLLM_VENV` → the 09-17 FP8 build above and `KV_CACHE_DTYPE` → empty, so a conf
that loses the KV lines boots a live engine with §3's fp8 KV undone. Until
#3136 the deleted worker venv made that regression unbootable, which was an
accident and not a guard: the thing that catches it is §3.1's assert and the boot
facts, not the venv check. The dtype half of it is
exactly what §3.1 asserts against, and the precedent is real: on 2026-09-06 an
automod rollback reverted the *secondary's* launcher under the same alias and
port.

### 1.1 Slots: identity, the other cards, and who a subagent talks to

(From CLAUDE.md's "Model slots", 2026-09-25; [[infrastructure]] § "Model slots"
carries the slot table and the identity probe in full.)

- **`models.<alias>` is only the endpoint.** What answers there is decided by
  the supervisord program's `environment=MODEL=...` and its start script — three
  places that drift. The 2026-09-06 drift above was `agent-llm-secondary.conf`
  reverted to a launcher branch serving a 4B under the 35B's alias and port.
  `models.<alias>.expect_model` is what catches it, and a slot with no
  `expect_model` reports `unchecked`, so **update it whenever a slot's occupant
  changes** or the check is inert. `expect_kv_cache_dtype` /
  `expect_kv_pool_tokens_min` are the same idea one level down (§3.1).
- **The venvs it adapts to.** `start-qwen38-flash-next.sh` reads whichever
  `VLLM_VENV` names and changes the PLE spelling, the fp8 guard and the module
  path accordingly. Four exist on this box today: `vllm-flash-next-main-1202`
  (vLLM main, UVA offload — what `agent-llm-primary.conf` serves, a main build
  since 2026-09-10, this venv since 12-02), `vllm-flash-next-main-1110` (the
  11-10 `8f2ba935` build, the first revert target), `vllm-flash-next-main-1012`
  (the 10-12 `a98247ab` build) and `vllm-flash-next-main` (the
  09-17 `dff1bde` build). The third build the script can speak
  — the PLE-offload-worker build `vllm-qwen38-flash-next`, which was also its
  fallback default until #3136 — has been deleted, so the two-venv branch is
  currently reachable only by rebuilding it; the fallback now names the 09-17
  build above.
- **The secondary (`:8091`) is Muse Glimmer 1.5 30B NVFP4 on vLLM on GPU 4
  since 2026-12-20, on standby** (§1.2; it held Qwen4-35B-A3B W4A16 there from
  2026-12-08 to 12-20): `secondary_standby: true` runs it,
  `secondary_enabled: false` keeps every caller on the primary
  (`resolve_model_alias`, `app/secondary_models.py`), so nothing Lloyd does
  reaches it — §1.2. Before that it was Qwen3.6-35B-A3B on llama.cpp on GPU 2,
  off since 2026-09-20. GPU 2 runs djev: not a chat slot, absent from `models:`
  and `resolve_model_alias`, nothing routes a turn to it. Rank with it, never
  gate on a fixed cutoff — [[djev]].
- **Subagents inherit the calling turn's model.** `subagents.<type>.model: ''`
  means "whatever spawned me"; the harness ships it in the MCP request `_meta`
  (`lloyd/model`, `lloyd/base_url`), since `Task` runs in the aggregator process
  and has no other way to know. Pin an alias there to override. An empty
  `base_url` resolves from `models:` for the chosen model — *not* from
  `default_model_base_url()`, which always returns the primary's endpoint.

### 1.2 The secondary on GPU 4: Muse Glimmer 1.5 30B, on standby (2026-12-20)

**What runs.** `agent-llm-secondary` (port 8091) is `agent-services/bin/start-secondary.sh`
`MODEL=glimmer` on GPU 4. The checkpoint is `meta-models/Muse-Glimmer-1.5-30B-NVFP4`
@ `10be8b0a` with its DFlash-2 drafter `meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant`
@ `29586efd`, both read from HF cache snapshots. The venv is `.venvs/vllm-glimmer-1220`
(`agent-services/setup/setup-vllm-glimmer.sh`): vLLM main `0baddc705` plus one patch,
`setup/patches/vllm-pr75696-muse-glimmer-1.5.patch`. It still runs on standby, unrouted
(see "Standby" below).

**Why this checkpoint on a 3090.** Glimmer 1.5 is a dense 29.6B model. 13 of its 52
layers are global attention and the other 39 use a 2048-token window, with 2 KV heads,
so long context is cheap. Meta ships two QAD-trained 4-bit schemes:

- **NVFP4** is the one vLLM loads. On SM86 `modelopt.py` serves it as FP4-weight Marlin
  with bf16 activations, the way vLLM's own RTX 4090 recipe runs it.
- **INT4** is a packed format that standard engines don't load.
- **unsloth's UD-Q4_K_XL GGUF** re-rounds the trained grid. Meta's GETTING_STARTED puts
  that at about 3% perplexity, and it needs llama.cpp.

Meta measures NVFP4 closer to BF16 than INT4 (1.3% vs 2.0% average loss).

**Why the patch.** `MuseGlimmerForConditionalGeneration` is already in main (the 1.0
text architecture). The 1.5 NVFP4 checkpoint also quantizes `embed_tokens` and the
vision encoder, and those load only with draft PR vllm-project/vllm#75696 (head
`6194ca62`). That PR changes one file, `muse_glimmer.py`. `0baddc705` is its merge base,
so the patch applies exactly. Retire the patch once #75696 lands.

**Launcher settings** (each has a comment in the script):

| Setting | Value | Why |
|---|---|---|
| Text only | `--language-model-only` | Leaves the 1.8B vision encoder off the card |
| Drafter | DFlash-2, `num_speculative_tokens` 7 (`SPEC_TOKENS`, 0 = off) | 7 measured best on this card (table below); Meta's recipe says 15 |
| KV cache | BF16, `--kv-cache-memory 5200000000` | 320,071 tokens with the drafter loaded. FP8 KV crashes the drafter on SM86: its context-KV kernel is Triton `fp8e4nv`, which Triton refuses below SM89. FP8 is the default when `SPEC_TOKENS=0`. 6.2e9 booted (381,777 tokens) and then OOMed on the first 50K prompt |
| Context | `MAX_LEN=262144` | Matches `models.secondary.context_length`; needles pass at 253K |
| Parsers | `--tool-call-parser muse_glimmer --reasoning-parser muse_glimmer` | ATEM tool calls and channel-scoped reasoning |
| Effort | `--reasoning-effort-map` none/minimal → low, max → xhigh | The template knows only low, medium, high and xhigh, and raises on anything else. `finalizer.py` sends `none`. Thinking cannot be turned off; `enable_thinking` is ignored |
| Sampling | `--generation-config auto` | temp 1.0, top_p 0.95, top_k 64 (the model card's) |

**Measured** on 2026-12-20, hand-run on port 8091 (GPU 4 carries nothing else, and the slot is unrouted).
Decode is streamed tok/s at reasoning effort high with 1024 tokens; prefill is TTFT on
unique prompts.

| Drafter tokens | Prose, 1 stream | Code, 1 stream | Prose, 4 streams | Code, 4 streams | Tokens/step (prose, code) |
|---|---|---|---|---|---|
| none | 45 | 45 | 177 | 176 | — |
| 15 | 81 | 129 | 149 | 217 | 2.27, 3.43 |
| **7 (default)** | **84** | **112** | **215** | **284** | 2.28, 3.02 |
| 3 | 78 | 98 | 246 | 311 | 2.08, 2.62 |

Checking 4 x 16 draft tokens a step is compute-bound on a 3090, which is why 15 loses
to no drafter on 4-stream prose. Acceptance runs well under Inco's DFlash-2 figures
(4.4-5.7 tokens/step on Glimmer 1.0).

| Measurement | Result |
|---|---|
| Weights on the card | 14.85 GiB text-only, 16.59 GiB with the drafter |
| GPU 4 | 22.6 GiB after boot, 23.7 GiB peak at a 253K prompt |
| Boot | 83-95 s (warm cache) |
| Prefill | ~1.6k tok/s at 5K, 1.5k at 50K, 1.3k at 118K, 1.0k average to 253K. A dense 30B costs ~58 GFLOP per prompt token, so this is roughly what the card can compute; the drafter doesn't change it. Qwen4-A3B did 7.3k |
| Needles | pass at 50K (TTFT 33 s), 127K (101 s), 253K (247 s) |
| Max context (no drafter) | `SPEC_TOKENS=0 KV_BYTES=6600000000 MAX_LEN=786432`: an FP8 pool of 954,051 tokens, 23.3 GiB peak. Needles pass at 496K (TTFT 9.9 min) and 761K (19.0 min). Nearly the full 1M window fits on the card; prefill time is what limits it in practice |

**Gaps before routing anything here** (none of these matter on standby):

- `response_format` json_schema is not enforced on a plain answer.
  `MuseReasoningParser.is_reasoning_end` flips only when a tool channel opens. The
  structured-output gate waits on that same signal, so its grammar never applies to a
  `to=user` answer. This affects `RunOptions.final_schema` and
  `scripts/automod/secondary_reader.py`.
- `tool_choice: "none"` beside a `tools` array: the model still writes an ATEM call,
  and raw `<|start|>assistant to=...` framing leaks into `content`. This affects the
  final_schema completion, which resends the tools with `tool_choice: "none"`.
- vLLM refuses `min_p` and `logit_bias` under speculative decoding. Lloyd sends neither
  today.

#### Previous occupant: Qwen4-35B-A3B (2026-12-08 .. 12-20)

To revert, set `MODEL="qwen4"` and `VLLM_VENV=".../.venvs/vllm-qwen4-moe-1208"` in
`agent-llm-secondary.conf`, and `expect_model: Qwen4-35B-A3B` with `context_length:
131072` in config.yaml. The venv and checkpoint stay on disk.


**What runs.** `agent-llm-secondary` (`:8091`) is `agent-services/bin/start-secondary.sh`
`MODEL=qwen4` on GPU 4, a 3090 nothing else is pinned to. The checkpoint is
`ultimaterex/Qwen4-35B-A3B-W4A16-AutoRound` @ `996e6ed2`, read straight from
the HF cache snapshot. It runs on vLLM main `f3f8f016d7b1` in
`.venvs/vllm-qwen4-moe-1208` (`agent-services/setup/setup-vllm-qwen4-moe.sh`, no patches).

**Why that checkpoint, on one 24 GB card.** Upstream's recipe says no official
checkpoint fits 24 GB (#71768; FP8 is 60 GB, BF16 114 GB). The int4 builds
differ in what stays BF16:

- most of them leave 23-25 GiB on the GPU once the n-gram table is subtracted;
- this one quantizes attention and the DeltaNet projections to int4 (AutoRound,
  group 128) and leaves 19.1 GiB loaded (`Model loading took 19.12 GiB`), with a
  quoted perplexity of +1.4% over a 2-card W4A16.

Marlin int4 is native on SM86, where NVFP4 is emulated. GGUF engines (llama.cpp,
Colibri, Strata) fit too, but serve one user at a time; vLLM batches.

**Why the vLLM pin.** `Qwen4MoeForConditionalGeneration` is #71659, merged
2026-12-04. The v0.35.0 release diverged before it, so this is a main per-commit
wheel (cu132). On the way it brings #71748 (no FP8 QSA indexer cache below SM89)
and #72080 (split-K HC kernels for SM8x decode).

**The n-gram table is on NVMe** (`--engram-config '{"disk_offload": true}'`;
19.1 GiB of FP8 `ple-*` shards). Host RAM is the scarce resource: the primary
pins a 95 GiB BF16 table, MemAvailable was ~47-58 GiB, and an overcommitted boot
has cost the supervisord unit to oomd twice. A page-cache read is reclaimable
where a pinned copy is not. Prefill still measured ~7.3k tok/s.

**Launcher settings** (each has a comment in the script):

| Setting | Value | Why |
|---|---|---|
| KV cache | `--kv-cache-dtype fp8 --kv-cache-memory 2400000000` | A byte budget rather than a utilization fraction, per the checkpoint's README. FP8 KV needs no patch on Ampere |
| Context | `MAX_LEN=131072` | Matches `models.secondary.context_length` |
| Concurrency | `--max-num-seqs 4`, `--max-num-batched-tokens 4096` | |
| Vision | `--limit-mm-per-prompt` image 0 / video 0 | Keeps the vision tower's 0.8 GiB off the card |
| `VLLM_SPARSE_INDEXER_MAX_LOGITS_MB=128` | | The QSA indexer's prefill scratch isn't counted at startup and OOMs the first long prompt |
| `MAX_JOBS=4` | | Caps FlashInfer's JIT compiles |
| `--trust-remote-code` | | Required: vLLM's Qwen4 renderer (`Qwen4Renderer`) calls the checkpoint's own `Qwen4Tokenizer.apply_chat_template`. Its five `.py` files and `tiktoken.model` are byte-identical to `Qwen/Qwen4-35B-A3B`'s (sha256, 2026-12-08); re-check on any revision move |
| Speculative decode | none | The checkpoint's MTP needs a patched `mtp.py` to fit 24 GB, and this venv carries no patches. The README puts MTP=1 at ~180 tok/s against the ~120 measured here, so this is the obvious measured follow-up |

**Thinking controls**, from the checkpoint's encoder (`encoding_qwen4.py`).
All of these were probed live on 2026-12-08, 18/18 as expected:

- `chat_template_kwargs.enable_thinking` (true/false).
- `reasoning_effort` in `xhigh|high|low|off`. vLLM maps `none` to `off`, and
  `--reasoning-effort-map` folds `minimal` to `low`, `medium` to `high` and
  `max` to `xhigh`. Without the map the encoder raises on those three.
- `preserve_thinking` (default on). History reasoning is read from
  `reasoning_content` or `reasoning`, and `loop.py` sends both.
- `thinking_token_budget`, which works off `--reasoning-parser qwen4` alone: a
  budget of 32 stopped at 32 reasoning tokens.
- Tool calls with thinking on (`--tool-call-parser qwen4`).
- `tool_choice: "none"` beside a `tools` array.
- `response_format` json_schema.
- Streamed reasoning arrives under `delta.reasoning`.

**Measured** on 2026-12-08, hand-run on `:8098`, thinking off, 512-token
outputs:

| Measurement | Result |
|---|---|
| Boot | ~3 min on a cold cache |
| KV pool | 179,361 FP8 tokens (1.37x a full 131K request) |
| GPU 4 | 22.9 of 24 GiB |
| Single-stream decode | 120 tok/s, TTFT 0.12 s |
| 4 concurrent | 314 tok/s aggregate (86 per stream) |
| 20K-token prompt | TTFT 2.8 s (~7.3k tok/s prefill) |

**Standby, not in use** (this applies to whichever model holds the slot). `secondary_standby: true` makes the backend's boot
reconcile start it, and `app/llm_slots.py::should_run` answers "should the
process be up". `secondary_enabled: false` is untouched: `resolve_model_alias`
still sends every `secondary` caller to the primary,
`app/secondary_models.py` keeps its jobs there, and the `requires_slot` arm
guard and the task linter read `is_enabled`, which is the flag alone. So
nothing Lloyd runs reaches this engine. It is watched like one: Services tab,
engine card, health checks, and `models.secondary.expect_model`
(`Muse-Glimmer-1.5-30B` since 2026-12-20) in the identity sweep. Making it a slot Lloyd uses is the
deliberate flip of `secondary_enabled` plus a backend restart.

The two optional slots no longer share a card, so `_sync_llm_slots` lost its
"both on GPU 2 → start neither" rule. Each launcher's VRAM preflight (#1316)
still refuses a boot its card can't hold.

## 2. The card underneath it

GPU 1, an RTX PRO 6000 Blackwell Workstation Edition, 96 GB. It is clamped
below rated spec, and that clamp is not a tuning preference — it is the
mitigation for a hardware defect.

*(This section absorbed `architecture/gpu-power-limit-persist.md`, retired to
`.archive/` on 2026-09-11. The power clamp only ever mattered because of what
runs on that card, and splitting the two meant reading both to understand
either.)*

### 2.1 Why the clamp exists

The card repeatedly drops off the PCIe bus under sustained inference — Xid 79
→ Xid 154, unrecoverable without a power cycle. **14 events in the 47 days to
2026-07-21**, across two GSP versions, two engine builds and unrelated models,
and since 2026-07-18 reproducible on demand in **~11 minutes** with a
saturation workload. The card is stable only when clamped below spec. RMA
open; the report is `~/rma/gpu-xid79-falloff-report.md`.

The unit's own `Documentation=` line is the one route from `systemctl status
nvidia-power-limit.service` to why the clamp exists at all, so it has to reach
`~/rma/gpu-xid79-falloff-report.md`, the report named just above. It did not
until 2026-10-25 (#3300): the line named a copy inside this checkout that git
never tracked, and a reader under an incident got a dead path out of
`systemctl status`. `tests/test_install_services_arms_units.py` now parses the
target out of every unit and timer under `agent-services/systemd/` and fails on
one that does not exist, so a documentation path that rots reddens the gate
instead of an incident. What no test can close is the gap to the copy systemd
actually reads: `/etc/systemd/system/` follows the repo only when a person
reinstalls it (the recipe is the comment block in the unit file itself), so on
a box that has not been reinstalled, `systemctl status` still prints the old
target while the repo copy is right.

### 2.2 Why it needs a unit at all

`nvidia-smi -pl <watts>` sets the power **limit** and is runtime-only: it
resets every boot. Without the unit the PRO 6000 comes back at its 600 W
default — the exact envelope that reproduces the fault.

`-pm 1` sets persistence **mode**, which keeps the driver resident so settings
do not drop when the GPU idles. It does not set or remember a power limit, and
it also resets on reboot. The supported mechanism is the `nvidia-persistenced`
daemon, which is what runs here. This driver's `--help` (610.57.04) does not
flag `-pm` as deprecated, so treat "deprecated" as NVIDIA's guidance rather
than something the tool will tell you.

Neither flag survives a reboot on its own.

### 2.3 The unit, and the values in force

`nvidia-power-limit.service`, since 2026-08-22 (`7a12496`). Two files, each
with a repo source of truth and an installed copy that must be refreshed by
hand:

| Role | Repo | Installed |
|---|---|---|
| unit | `agent-services/systemd/nvidia-power-limit.service` | `/etc/systemd/system/` |
| script | `agent-services/bin/set-gpu-power-limit.sh` | `/usr/local/sbin/` |

`ExecStart` runs from `/usr/local/sbin`, **not** the checkout, deliberately: it
executes as root, and a user-writable script running as root is a
privilege-escalation path. The cost is that editing the repo copy does nothing
until you reinstall:

```bash
sudo install -m 0755 agent-services/bin/set-gpu-power-limit.sh /usr/local/sbin/
sudo install -m 0644 agent-services/systemd/nvidia-power-limit.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl restart nvidia-power-limit.service
```

`Type=oneshot`, `RemainAfterExit=yes`, `WantedBy=multi-user.target`, enabled.

| GPU | Card | Clamp | Card default | Accepted range |
|---|---|---|---|---|
| 0 | RTX 3090 (01:00.0) | 275 W | 350 W | 100–375 W |
| 1 | RTX PRO 6000 Blackwell (41:00.0) | **450 W** | 600 W | 150–600 W |
| 2 | RTX 3090 (42:00.0) | 275 W | 350 W | 100–375 W |
| 3 | RTX 3090 (61:00.0) | 275 W | 350 W | 100–375 W |
| 4 | RTX 3090 (62:00.0) | 275 W | 350 W | 100–375 W |

`GPU_POWER_LIMIT_W` (275 W) is the fallback for any index without its own
`GPU_POWER_LIMIT_W_<n>`, and since 2026-10-07 it is what clamps every 3090:
only GPU 1 keeps an override, so a 3090 added later is clamped without an
edit. The numbers have moved three times: **500 W** flat
while the report was being written (it is the figure in the report's own
system table), **300 W** flat from 2026-08-22, per-card **275/400/275** from
2026-09-11 (`bb0dbca`), **275/450/275** from 2026-09-17 (#1107), and 275 W on all four 3090s
with 450 W on GPU 1 since 2026-10-07, when the box went from three cards to
five (the two new 3090s had been sitting on the old 300 W fallback).

**GPU 1 runs above the only pairing ever described as stable.** That pairing
was 400 W with a **≤2400 MHz** graphics clock, and no clock cap is set
anywhere on this box. SM read 2527–2707 MHz against a 3090 MHz max on
2026-09-11. This driver answers applications-clock queries with "Requested
functionality has been deprecated", so the old `-ac` route is not available
either. Both raises, 300 → 400 W and then 400 → 450 W, were deliberate choices
made with that gap open. **If Xid 79/154 returns on GPU 1, drop this value
before suspecting anything else**, including anything in §3–§5.

**Runtime can disagree with the unit.** Nothing reconciles the two: the unit
is `oneshot` and exited long ago, so a hand-set `nvidia-smi -pl` stands until
the next boot and is then overwritten without any message. That happened twice
before the unit carried 450 W. GPU 1 was raised to 450 W by hand at 08:43 on
2026-09-11, thirteen minutes after the unit applied 400 W. The 2026-09-15 boot
put it back to 400 W and logged a success line, and it was then raised by hand
again. `nvidia-smi` tells you what is in force; the unit tells you what will
be.

The script bounds rather than trusts: a value outside a card's own
`[power.min_limit, power.max_limit]` is clamped into range instead of being
handed to `nvidia-smi` to reject, every card's result is printed to the
journal with the knob it came from, and a failure sets a non-zero exit.
Integer math only (no `bc` on this host), and fields are queried one at a time
because GPU names contain spaces and cannot be split with `read`.

**The index is not a stable hardware id**, and the known defect is precisely a
card falling off the bus. If GPU 1 drops, the remaining cards shift down and a
3090 inherits the override meant for the PRO 6000. The per-card range clamp is
what bounds that: 450 W against a 3090's 375 W maximum lands at 375 W, not at
an error.

### 2.4 The index trap

Three numbering schemes on this box, and only two of them agree:

| `nvidia-smi` | PCI | `/dev/nvidiaN` | Card | Serves |
|---|---|---|---|---|
| 0 | 01:00.0 | `/dev/nvidia3` | RTX 3090 | the voice worker (`lloyd-agent-worker`), the desktop, and qmd (`agent-qmd-daemon`, `agent-qmd-watcher`), since 2026-12-08 |
| 1 | 41:00.0 | `/dev/nvidia2` | RTX PRO 6000 | **this engine** (`agent-llm-primary`, pinned in its launcher, not its conf) |
| 2 | 42:00.0 | `/dev/nvidia4` | RTX 3090 | djev (`agent-djev.conf`, `GPU=2`) |
| 3 | 61:00.0 | `/dev/nvidia0` | RTX 3090 | the omni TTS (`agent-tts-omni`, pinned by GPU UUID, not index) |
| 4 | 62:00.0 | `/dev/nvidia1` | RTX 3090 | the secondary, Muse Glimmer 1.5 30B (`agent-llm-secondary`, `GPU=4`), since 2026-12-20 |

The node column is `/proc/driver/nvidia/gpus/<pci>/information`'s `Device
Minor:`, read on the box 2026-10-21. Rows 2–4 are new here and were overdue:
`2e08e6d3` (2026-10-07, "moar gpus") took §2.3's clamp table to five cards and
left this one at three, so it still read index 2's bus id as `61:00.0` (now
index 3) and still gave index 2 "the llama.cpp secondary" — a tenant that has
been off since 2026-09-20 (`secondary_enabled: false`, §1.1) and is djev now.
That file used to pin the §2.3 table and §GPUs at five rows and exclude *this*
one by header, which is the hole #3137 closed. It now harvests this table by its
own `nvidia-smi`/PCI header and holds it to the tree: one row per card, this PCI
column against §2.3's copy of the same bus ids, every tenant named here against
the pin that program's own conf or launcher sets, a card no conf pins against a
row that says so in words, and no tenant whose switch is off in `config.yaml` at
all — which is what "the llama.cpp secondary" was. The node column is the one
column no in-tree check can hold: outside this table, `/dev/nvidiaN` appears
nowhere in the tree, so it stays a hand reading of `/proc` and #3137 leaves it
owed to a person rather than pinned to the live box.

`-i <n>` is nvidia-smi enumeration, i.e. PCI bus order — the same order the
engine launchers pin with `CUDA_DEVICE_ORDER=PCI_BUS_ID`, so the clamp table
and `CUDA_VISIBLE_DEVICES` agree. The **device-node number does not**, and after
the two cards were added it is not even close to reversed (`01:00.0` is
`/dev/nvidia3`, `61:00.0` is `/dev/nvidia0`). When attributing GPU usage from `/proc` or an fd list,
map through the PCI bus id and never trust the node number. CUDA's default
order is FASTEST_FIRST, so any process that forgets the pin puts its
"device 0" on the Blackwell. `start-qwen38-flash-next.sh` exports the pin
itself rather than taking it from the conf — see [[infrastructure]] § GPUs.

### 2.5 Persistence mode rides on this unit

All three cards report persistence mode enabled and `nvidia-persistenced` is
running — yet its unit file is `disabled`. It is started by the
`Wants=nvidia-persistenced.service` line in `nvidia-power-limit.service` and
by nothing else: `systemctl list-dependencies --reverse` shows exactly one
reverse dependency. **Disabling the power clamp takes persistence mode with
it.**

`Wants=` does not order. It pulls the daemon in; it does not sequence against
it. There is no `After=nvidia-persistenced.service`, only
`After=multi-user.target`. (This page's predecessor claimed the `Wants=` line
ordered the two — it never did.) That is tolerable because `-pl` does not need
the daemon to have started first, but do not read the line as ordering.

A decoy worth knowing about: `~/.config/systemd/user/nvidia-power-limit.service`
is a symlink to the repo copy, state `linked`, pulled in by no target and
never started. The real unit is the system one, and a user-scope copy could
not do the job anyway — setting a board power limit needs root.

```bash
systemctl status nvidia-power-limit.service      # active (exited) + per-card lines
journalctl -u nvidia-power-limit.service -b      # what it actually set this boot
nvidia-smi --query-gpu=index,name,power.limit,enforced.power.limit --format=csv
```

Read the journal lines, not the unit state: `oneshot` + `RemainAfterExit`
means a unit that set nothing still shows `active (exited)`, so the per-card
output is the only real evidence.

## 3. The KV cache is FP8, and that is the single most important setting

Booted 2026-09-10 (`e35ab2b`). Live `vllm:cache_config_info`:

| label | value |
|---|---|
| `cache_dtype` | `fp8` |
| `kv_cache_size_tokens` | **692,263** (BF16 held 398,175 — ×1.74); **844,969** from 2026-09-15 at `KV_CACHE_MEMORY_BYTES` 14.0 GiB in the program's conf (3.22× at 262k; GPU 1 has nothing else resident and read 5.9 GiB free at the 4096 chunk, so 14.0 leaves ~3.3 GiB); the -1110 build packs fewer tokens into the same bytes (813,381 at 14.0 GiB), so since 2026-11-10 the conf carries 14.5 GiB: **840,330** (3.21×), and a 251,635-token cold prefill peaked at 94,426 of 97,887 MiB (3,461 MiB free) |
| `block_size` / `mamba_block_size` | **3200** (BF16 used 1600) |
| `kv_cache_memory_bytes` | 15,569,256,448 (14.5 GiB since 2026-11-10; 14.0 GiB from 2026-09-15; pinned explicitly in the program's `environment=`; the launcher's own default is still 11.5 GiB) |
| `kv_cache_max_concurrency` | 2.64 at 11.5 GiB, 3.22 at 14.0 — the pool holds ~3 full-length contexts |
| `enable_prefix_caching` | `True` |
| `mamba_cache_mode` | `align` |

Two separate wins, and the second is the one that fixed the 09-09 stall:

- **Capacity.** ×1.74 more tokens resident, so fewer prefixes get evicted.
- **The prefill cliff moved past `max_model_len`.** The prefill kernel's cost
  near BF16's ~150-page wall is a *page count*, not a token count. At
  1600-token pages that wall sat inside the usable context: 233k prefilled in
  26 s, 238k in **130 s**. At 3200-token pages the same wall lands beyond
  262,144, so it cannot be reached.

The cost, measured: decode is **0–17% slower depending on text type**, because
the MTP drafter accepts fewer tokens through an e4m3 cache. The step time
itself is unchanged. Quality sat at the noise floor.

**The venv guard.** `start-qwen38-flash-next.sh` refuses `KV_CACHE_DTYPE=fp8`
on a venv whose QSA kernel has no fp8 path (it greps for `IS_FP8` or, since
the 11-10 build, `is_fp8` in `qsa.py`), rather than booting BF16 quietly. That refusal is why
`VLLM_VENV=.venvs/vllm-flash-next-main-1202` and `KV_CACHE_DTYPE=fp8` must travel
together.

### 3.1 Pinned and asserted, twice, from two sources

A BF16 boot serves perfectly well while undoing everything above, which makes
it the kind of regression nobody notices. Three independent checks:

- **`agent-services/bin/flash-next-bootfacts.sh`** asserts against the last
  boot log (sliced at the launcher's `A/B config:` line): the engine config
  must say `kv_cache_dtype=fp8` and the pool must be ≥ 600,000 tokens. Exit 1
  on a regression, **2** while the boot has not logged its pool yet.
  `EXPECT_KV_DTYPE=` / `EXPECT_KV_POOL_MIN=0` waive them for a deliberate arm.
  It also fails a boot with no image input (no non-zero `limit_mm_per_prompt`
  image count), since `models.primary.supports_vision` depends on it;
  `EXPECT_IMAGE_INPUT=` waives that for a text-only arm (#1420).
- **`app/model_identity.py`** reads the same two facts off the engine's live
  `/metrics` against `models.primary.expect_kv_cache_dtype` and
  `expect_kv_pool_tokens_min`, and logs ERROR at boot on a miss. The plain
  identity check would have called a BF16 boot healthy: right model, served
  the wrong way.
- **`tests/test_flash_next_launcher.py`** runs the launcher with `DRY_RUN=1`
  under exactly the production environment.

## 4. Context: 262k native, and YaRN is built but switched off

`--max-model-len 262144`, matching the checkpoint's own
`text_config.max_position_embeddings` and `models.primary.context_length`.
The served model's rope block is plain: `rope_type: "default"`.

**YaRN exists as a staged, opt-in arm and is not in use.** A shadow checkpoint
sits at `agent-services/llm/models/Inferact-Qwen3.8-Flash-Next-NVFP4-yarn2` —
every file symlinked to the original except `config.json`, which carries
`rope_type: "yarn"`, `factor: 2.0`,
`original_max_position_embeddings: 262144`, i.e. a 524,288 horizon. It is
generated by `agent-services/bin/flash-next-yarn-model.py --factor 2.0` and
booted with:

```bash
MODEL_DIR=.../Inferact-Qwen3.8-Flash-Next-NVFP4-yarn2 MAX_MODEL_LEN=524288 \
  bash agent-services/bin/start-qwen38-flash-next.sh
```

Three things about it are worth not rediscovering:

- **It must be a shadow `config.json`, never `--hf-overrides`.** vLLM applies a
  *dict* override to the target model only —
  `SpeculativeConfig.compose_draft_hf_overrides` forwards callables to the MTP
  draft's config and deliberately drops dicts. This model's draft is a full QSA
  layer reading `rope_parameters` from the same `text_config`, so an
  `--hf-overrides` YaRN block leaves the **drafter on plain RoPE with a 262,144
  horizon while the target runs past it** — speculation degrades beyond native
  and nothing in the log says so.
- **YaRN goes in `text_config` only; the outer block stays native** (`83b42f5`).
  The first shadow died before loading a weight with
  `AttributeError: 'Qwen4ExpConfig' object has no attribute
  'max_position_embeddings'`: vLLM's outer config copies `rope_parameters` from
  `text_config` before the transformers constructor runs, and that dataclass's
  `__post_init__` evaluates `self.max_position_embeddings` eagerly for
  `rope_type: "yarn"` — key present or not. The outer config has no such
  attribute. So the shadow passes the native block outward and puts YaRN only
  where the QSA attention, the MTP draft and the `max_model_len` derivation
  read it. The generator refuses a source config whose rope is already scaled,
  rather than stacking.
- **It is static, so it reaches every request — and on text quality that
  costs nothing measurable** (2026-09-21,
  `eval/measurements/yarn-2026-09-21.md`). The model card warns YaRN
  "potentially impact[s] performance on shorter texts"; only 12 of the 48
  layers use RoPE, on a quarter of each head. Measured on the production build
  against production reproducing itself bit-for-bit: mean NLL on 450 short
  windows +0.0014 [−0.004, +0.007]; next-token NLL at 2k/20k/150k/250k inside
  zero; exact-match retrieval 160/160 vs 160/160 (1 code among 4) and 79/80 vs
  78/80 (1 among 24 confusable names) from 16k to 250k, and 72/72 at 300k,
  400k and 480k. What it does do is flip close calls: 19% of short-window
  top-1 tokens, the same rate as changing the request's window length.
- **The one signal against it is tool choice.** Across the 35 web and
  code-nav tool-choice queries, three runs each, production 95/105 and YaRN
  89/105: five queries worse, one better (sign test p ≈ 0.22), with one flip
  persistent under an identical prompt ("is `_prune_reasoning` dead code?" →
  `graph_explain` 3/3 on production, grep 3/3 on YaRN). Because it is static,
  that would reach every worker round, not only long threads. Settling it
  needs a few hundred distinct decisions; until then it stays opt-in.

Capacity and cost, if it is turned on: ~845k tokens at the 14.0 GiB the conf
carried from 2026-09-15 (~840k at 14.5 GiB on the -1110 build) (the YaRN boot *reports* 940,884 from the same memory
and block size — unexplained). On `dff1bde` a 480k prefill peaks at 95.4 GiB
with 2.4 GiB free, so the production budget is safe to full length, and
prefill is 26 s at 300k, 35 s at 400k, 43 s at 480k (61/74/129 s on the 09-10
build — the page-count cliff is gone). A chat decoding beside a cold 400k
prefill stays responsive (max gap 0.32 s) but runs at 5.2 tok/s for 37 s, where
a 200k one costs 7.3 tok/s for 18 s. Turning it on does not by itself raise
`models.primary.context_length`, which is what compaction keys off; raising
that moves every session's truncation from ~210k to ~472k and is a separate
decision. Past 480k needs more card — 2× RTX PRO 6000 at TP=2 measured a
3.12M-token pool upstream; 1M on one card is impossible.

## 5. The tuning knobs

Every knob is an environment variable the launcher reads, so an arm is one
`env` away and production overrides live in the program's `environment=`.

| Knob | Default | Production | Notes |
|---|---|---|---|
| `VLLM_VENV` | `vllm-flash-next-main` (the 09-17 FP8 build) | **`vllm-flash-next-main-1202`** | which installed build to boot (dated per rebuild; `-1110` is the first revert target, `-1012` the one before, the undated path the 09-17 build). The fallback used to name the BF16 worker build `vllm-qwen38-flash-next`, which is not installed — #3136 (`d2847a34`) moved it to a path that exists (§1) |
| `KV_CACHE_DTYPE` | *(empty = BF16)* | **`fp8`** | §3 |
| `MAX_NUM_BATCHED_TOKENS` | *(empty = vLLM's 8192)* | **`4096`** | §5.1 |
| `LONG_PREFILL_TOKEN_THRESHOLD` | *(empty = off)* | **`2048`** | §5.2: a long prefill's share of each step while another request is eligible |
| `MAX_MODEL_LEN` | `262144` | default | §4 |
| `MODEL_DIR` | the NVFP4 checkpoint | default | the YaRN shadow is the alternative |
| `MAX_NUM_SEQS` | `8` | default | |
| `GPU_MEMORY_UTILIZATION` | `0.9345` | default | the headroom is vLLM's own prefill scratch, not the desktop's |
| `KV_CACHE_MEMORY_BYTES` | `12348030976` | **`15569256448`** | pinned rather than derived; raised to 14.0 GiB 2026-09-15, to 14.5 GiB 2026-11-10 (the -1110 build's pool per byte is 3.7% smaller). On -1202 the same bytes hold the same 840,330 tokens; a 258k cold prefill peaks at 94,317 MiB with `LM_HEAD_FP8=1` (3,570 free) and 95,099 without it (2,788 free), so the BF16 head on -1202 wants 14.0 GiB |
| `MTP_ENABLED` / `MTP_TOKENS` | `1` / `3` | default | multi-token prediction, k=3 |
| `GDN_PREFILL_BACKEND` | `flashinfer` | default | |
| `FLASHINFER_AUTOTUNE` | `0` | default | |
| `LANGUAGE_MODEL_ONLY` | `1` (text-only) | **`0`** | `0` loads the vision tower and replaces `--language-model-only` with `--limit-mm-per-prompt`, since 2026-09-23 (`7c7d6d69`). A conf that drops this line boots a text-only engine that still *claims* vision — §3.1's #1420 assert is the only thing that notices |
| `MM_IMAGES_PER_PROMPT` | `0` (refuse images) | **`20`** | must stay ≥ `harness.images.max_outbound` (`config.yaml`, 20) — the count the harness evicts down to, so below it a screenshot-heavy turn dies at the engine and the harness never re-sends it |
| `MM_MAX_PIXELS` | `2119936` (1456²) | default | bounds one image near 2.1k tokens; the same value the aux fallback uses |
| `MOE_BACKEND` | *(empty)* | default | auto resolves to FLASHINFER_CUTLASS; `flashinfer_b12x` killed the engine on 2026-09-08 (vllm#50189, still open 2026-12-02) and `flashinfer_cutedsl` is sm_100-only — the launcher's paragraph |
| `LM_HEAD_FP8` | `0` | **`1`** | since 2026-12-02 (`-1202`, vLLM #70214): the BF16 head the checkpoint leaves unquantized is quantized online to FP8 per-channel. The drafter shares it, so it is read on the verify pass and each of the k=3 draft steps: 15.29 → 13.44 ms per decode step at one user, 20.73 → 18.89 at four, MTP tok/step −1 to −4%, 0.6 GiB of weights back as headroom. Quality and the rest of the measurement: the launcher's paragraph. §3.1's bootfacts fails a boot whose head did not land on an FP8 kernel |
| `EXTRA_ARGS` / `ARM_ENV` | — | — | one-shot arm plumbing; since 2026-09-17 the arm file is sourced above **every** row of this table (it used to sit below the first five, so an arm could not move them and said nothing) |

`--scheduling-policy priority` matters to the rest of the stack: the harness
sends a per-request priority, and vLLM orders *equal* priorities by arrival.
That is why the Inner Voice observer running at its watched turn's priority
(§6.4) is safe — an observer call cannot preempt the turn that spawned it.

### 5.1 The chunk budget is 4096, not vLLM's 8192

A cold long prompt beside a chat costs the chat one engine step per chunk, so
this knob is the one that decides what a *neighbour* feels. Measured in §7.3:
halving the budget cut the neighbour's step from 608 ms to 333 ms for +7%
prefill time, and removed every step over half a second.

It also removes a KV overshoot that acts on the stall's own mechanism — see
§7.2. Dropping the variable returns to 8192.

A budget below 8192 makes vLLM log `max_num_scheduled_tokens is set to N based
on the speculative decoding settings. This may lead to suboptimal performance`,
once from the API server and once from the engine core. It is about draft-token
slots: with MTP k=3 every running request takes four of the step's tokens, 32
at `max_num_seqs=8`, which even a 2048-token budget absorbs. It cost nothing
measurable — decoding alone stepped at 17.8 ms p50 at both 8192 and 4096.

### 5.2 A long prefill takes at most 2048 of a step (2026-11-09)

`--scheduling-policy priority` orders only the *waiting* queue. vLLM's V1
scheduler serves running requests first, so a worker's cold 100k-token prefill
that is already running takes the whole 4096-token step, step after step, and
a spoken turn's prefill (priority 0) waits behind it however urgent it is.
This was most of the slow first words in `architecture/voice.md` "First
token". `--long-prefill-token-threshold 2048` caps a long prefill's share of
each step whenever another request is eligible; alone it still takes the whole
budget.

Measured with `agent-services/bin/bench-admission-stall.py` (the pool paused,
`regression.lock` held, four repetitions; `voice` shape = an 8k-token spoken
prompt issued while a 100k cold prefill runs; `cold` = a decoding 20k request
beside a 100k cold prefill):

| | threshold off | 2048 |
|---|---|---|
| spoken prompt's TTFT beside the cold prefill, median | 8.13 s | **1.62 s** |
| spoken prompt's TTFT alone, median | 0.80 s | 0.63 s |
| the 100k prefill beside the spoken prompt | 8.87 s | 8.56 s |
| a decoding request's step during the cold prefill, p50 | 255 ms | **146 ms** |
| the 100k prefill beside that decoding request | 8.54 s | 9.72 s |

The price is the last row: a cold prefill that shares its steps with a
decoding neighbour finishes about 1.2 s (14%) later. A worker turn is minutes
of decoding and tool calls around one such prefill, so it is kept. Dropping the
variable turns it off; the launcher passes the flag only when it is set.

## 6. Throughput: the 09-09 stall, and what keeps it fixed

### 6.1 What it was

On 2026-09-09 chat dropped to 1–5 tok/s for the first sentences of its
answers, repeatedly, while the worker pool was busy. The expectation — three
or four concurrent streams aggregating 400–500 tok/s — was right for decode.
The engine was spending its time elsewhere.

**Cold re-prefills of 100–200k-token prompts.** Every agent-loop iteration is a
fresh HTTP request re-submitting the whole conversation. When the engine still
holds that prefix, the iteration pays for what was appended — 4–7k tokens on a
200k prompt. When the prefix was evicted in between, the whole prompt is
prefilled again, one chunk per engine step, and every other request gets one
token per step until it finishes.

- **Why cold:** eviction under KV pressure. The stalls sat at 60–100% of the
  then-398,175-token pool with three or four long-lived re-admitting turns
  churning the free pool. Short-lived youtube digests (~100k, 3–11 iterations)
  never came back to miss, which is why seven at once at 81.5% KV ran clean
  the night before.
- **Why ~1 s a chunk:** the page-count cliff of §3 — 233k prefilled in 26 s,
  238k in 130 s.
- **Evidence:** all 27 stall episodes in the 09-09 engine log show KV climbing
  50–190k tokens *during* the episode with ~0 prompt tokens counted, then
  100–360k landing afterwards. Fleet baseline over 09-08/09, valid data only:
  194 of 1,754 iterations at ≥100k re-prefilled ≥50k uncached tokens — 20.6M
  tokens, ~34 minutes of prefill, none at iteration 1–2.

**What fixed it:** the FP8 cutover of §3. A reproduction on the new build read
zero stall-shaped windows.

Exonerated along the way, so nobody re-derives them: the 09-08 vLLM tuning
(the stalls predate it), `harness.parallel_tool_calls` (never on), the
worker → Inner Voice migration, `#529` (no callers), the "widest row sets the
decode clock" hypothesis, and vLLM `priority` (it orders the queue and cannot
shorten a chunk).

### 6.2 A miss is counted, and announced

The data was always on disk — `cache_read` per iteration since `5531f21` —
what was missing was a number and a bell. `app/prefix_miss.py` is both, and
all three usage writers call it: the streaming and sync paths in
`app/routers/messages.py`, and `app/run_recorder.py` for direct background
runs.

- **A prefix miss** is an iteration ≥ 3 whose prompt is ≥ 100k tokens and less
  than half cached. Logged as `brain1.prefix_miss` on the session event log
  and as one INFO line — the guardian reads only ERROR/CRITICAL, so a slow
  iteration cannot roll back a promotion.
- **The turn's usage row** carries `reprefill_tokens` and `prefix_misses`, and
  so does the final assistant row's `stats`. The dashboard's Tokens panel
  shows the last 24 h beside how many turns were measured at all.
- **The announcement** is `announce()` on the guardian fan-out: news, not an
  incident. It fires when a turn's misses pass 100k tokens *while another
  request was running*, once per turn, at most every 30 minutes, journal and
  toast only. A cold prefill on an idle engine hurts nobody.

Three rules decide whether the count means anything, each one a trap the
investigation hit:

1. **Iterations 1–2 never count.** A turn's first iteration legitimately
   re-admits history the engine may not have seen for hours.
2. **A turn reading zero on every counted iteration is *unmeasured*, not
   cold** — stored NULL. Before `5531f21` nothing parsed `cached_tokens` and
   every session read 0 everywhere; a regression of that parser would look
   exactly like every iteration missing.
3. **Only a miss counts toward `reprefill_tokens`.** A healthy iteration's
   uncached tail is 3.8–6.5k, so summing every iteration would make a
   60-iteration round with a perfect cache read ~300k and fire the alert on
   health.

`app/engine_pressure.py` supplies the "was anything else running" half: one
task scrapes /metrics every 5 s into a five-minute ring through a stateless
parser, so the dashboard's own rate baseline is undisturbed. It serves all
three readers (the announcement, the KV gate, the dashboard), and the
dashboard's KV meter carries the ring's 5-minute p90 against a 65% line. The
gauge counts blocks *referenced by running requests*; a paused turn's cached
prefix sits in the free remainder, which is where it has to survive until its
next iteration.

### 6.3 Keep prefixes alive

- **The KV gate** (`workers/pool.py`, [[workers]] §2): a source declaring
  `LONG_LIVED = True` — autocode, autotriage, deep-research, arch-review, owed-check, fitness, watch — is
  not claimed while the primary's KV is over `workers.kv_gate.max_kv_usage`
  (0.60). It judges the **one-minute median**, not the newest sample, for the
  reason in §7.2. A hold keeps the item's attempt; no reading means open.
- **`workers.slots` is 6, not the 2 this page prescribed until 2026-09-17.**
  `e20fdba0` took it to 5 and `e0098082` to 6 on the rule "autocode rounds +
  triages + 1" (four rounds today), which `tests/test_loop_depth.py` pins — so
  the slot count is no longer the bound on how many long-lived contexts are
  resident at once. The KV gate above is. That trade is deliberate; §10 carries
  the bar re-stated for this shape and the first full day counted at it
  (2026-09-25): KV sat well under the gate and the misses came anyway.
- **The compaction wall** (`compaction.microcompact`) moved from 0.8/0.6 to 0.72/0.52 of the 210k
  threshold — trigger ≈168k → 151k, target ≈126k → 109k. The target moved with
  the trigger so the band stays 0.2 wide: every compaction rewrites the middle
  of the prompt and forces a cold re-prefill of what follows, so a narrower
  band would trade resident KV for more of exactly those. **The in-turn pass
  had never read these fractions** — it ran on `RunOptions` defaults — so
  lowering them would have moved the wall for the first request of a turn and
  not the sixty after it.
- **`harness.parallel_tool_calls` stays off.** See §8.

### 6.4 The observer runs at its watched turn's priority, or one step below

`attach_observer_for_turn` passes `_observer_priority(options, platform)`
(the call site is `app/routers/_messages_inner_voice.py:432`, the
`_observer_priority` def 259; since `97a86cc0` on 2026-09-12),
which is two-valued: **the turn's own `RunOptions.priority`** for a user
platform, so a chat's second opinion runs at 0 beside the chat instead of
queueing at 1 behind every worker iteration; **`priority + 1`** for a platform
in `NON_USER_PLATFORMS`, because a worker round's observer calling the primary
at the round's own priority puts a second-opinion request in front of a human's
first token, and no human is waiting on the round. The original rule — always
1, "to yield to the agent it is watching" — guarded something equal priority
already guarantees (§5). Not a throughput lever; an intent fix, widened once
the observer started watching unattended turns too.

## 7. Benchmarks

All on the production engine with the rest of the stack down, through
`agent-services/bin/bench-admission-stall.py` — the durable reproducer that
replaced the scratchpad drafts every earlier measurement used. A = a ~119k
context decoding continuously; B = ~200k. Every request at priority 1.

**Do not run it casually**: it wants the engine to itself — the worker pool
paused and drained or the backend down — and it waits for an idle engine and
refuses to start otherwise (`wait_idle`, :136). Every request it issues goes at
priority 1 (`PRIORITY`, :69), so a live chat still outranks it; the reason for
the idle gate is that the measurement is A's step gap, and any other tenant is
noise in the number.

### 7.1 End to end (`verify`)

B ran fifteen iterations as an agent loop through the harness's own client,
with iteration 13 re-admitted with its first message changed:

| iteration | prompt | cached | uncached | TTFT | prefix_miss |
|---|---|---|---|---|---|
| 1 | 199,821 | 0 | 199,821 | 21.5 s | — (not counted) |
| 2 | 200,293 | 195,200 | 5,093 | 0.93 s | — (not counted) |
| 3–12 | 200.8k–205.4k | 195,200–201,600 | 3,795–6,547 | 0.84–1.13 s | none |
| **13** | **206,077** | **0** | **206,077** | **21.3 s** | **yes** |
| 14 | 206,606 | 201,600 | 5,006 | 0.94 s | — |
| 15 | 207,173 | 201,600 | 5,573 | 0.99 s | — |

- **Field mapping on this build:** `cache_read` is populated and reuse engages
  on the *second* request of a prefix. The old build's rule — nothing cached
  until pass 3 — does not hold here, so a cold re-admission is one miss, not
  two.
- Exactly one `prefix_miss` and one announcement, journal + desktop, voice off.
- A's step gaps: alone p50 17.8 ms; beside the warm loop p50 20.7 ms, p99
  380 ms; **during the cold re-prefill p50 622 ms, 30 of 55 steps over
  500 ms**. Zero preemptions.

Re-run on the adopted 4096 budget: same result where it matters — 0 misses
across warm iterations, exactly one `prefix_miss` at iteration 13. What moved
is the neighbour: **p50 349 ms, 1 of 84 steps over 500 ms** against 30 of 55
at 8192; KV peaked at 0.53 against 0.96. The price was 23.2 s of prefill
against 21.3 s, **+9%**.

### 7.2 The KV gauge lies during a cold prefill

`vllm:kv_cache_usage_perc` every 2 s:

| moment | reading |
|---|---|
| A (119k) decoding alone | 0.203 |
| A + B decoding, warm loop | 0.50–0.52 |
| during A's own cold 119k prefill | climbs to 0.43, then 0.203 once it lands |
| during B's cold 200k prefill beside A | climbs 0.20 → **0.956** over 21 s, then **0.498** the moment the prompt is in |

At 8192 a prompt being prefilled references ~2.5× its resident footprint and
releases the excess the moment it lands. **The overshoot belongs to the chunk
budget, not the prompt:** at 4096 the same cold 200k prompt climbs only to
0.51. The mechanism is not pinned; per-block prefix-cache checkpoints of the
linear-attention state (`mamba_cache_mode=align`, 3200-token blocks) are the
likeliest suspect, since an 8192-token chunk never ends on a block boundary.

What matters is where the excess comes from: **the free pool, which is exactly
where paused turns' cached prefixes wait for their next iteration.** At 8192
every cold long prefill transiently took ~70% of the pool and could evict the
neighbours whose prefixes it displaced — a miss that manufactures the next
miss. Two consequences:

- **A gate on the last sample would engage on every cold prefill.** Hence the
  one-minute median; `tests/test_kv_gate.py` pins that a spike to 0.96 amid a
  minute at 0.30 does not engage it and a sustained 0.66 does.
- **"KV p90 < 60% on a normal day" is stricter than it looks** — p90 is mostly
  prefills. The dashboard shows p50 beside it.

### 7.3 The chunk budget

Cold shape: A decoding, B one nonce-prefixed ~200k prompt admitted beside it,
then the same B with A stopped. The bar: take a smaller budget if A's p50
during B's prefill drops under 300 ms for at most 10% more prefill time.

| `max_num_batched_tokens` | A gap p50 / p90 / max | steps > 500 ms | B prefill beside A | B alone | KV peak |
|---|---|---|---|---|---|
| 8192 (vLLM default) | 608 / 651 / 660 ms | 29 of 54 | 20.19 s | 19.91 s | 0.90 |
| **4096 (production)** | **333 / 351 / 354 ms** | **0 of 85** | **21.64 s (+7.2%)** | **21.28 s (+6.9%)** | **0.51** |
| 2048 | 195 / 219 / 224 ms | 0 of 146 | 25.68 s (+27.2%) | 25.32 s (+27.2%) | 0.51 |

A decoding alone stepped at 17.8–17.9 ms p50 in all three: the budget costs
decode nothing. Every boot kept the FP8 pool and passed the §3.1 asserts.

**4096 is adopted, and it misses the bar.** Neither arm cleared both halves:
4096 is inside the cost budget and 33 ms over the latency line; 2048 is under
the line at nearly three times the cost. 4096 is taken for two reasons the bar
did not weigh — it is the only arm inside the cost budget while removing every
step over half a second, and it removes the KV overshoot of §7.2, which acts
on the stall's *mechanism* where the bar priced only the symptom. 2048 buys
another 140 ms of neighbour latency for +27% prefill and no further KV benefit.

## 8. Operating it

- **Boot is slow and `startsecs=900` is deliberate.** Warm caches ~240–265 s
  (170 GiB read); ~775 s after a venv change. Below the real boot time a boot
  failure becomes an *unexpected exit* that `autorestart` retries forever
  instead of parking in FATAL. `supervisorctl start` will not return for up to
  900 s.
- **Never boot it onto a host that cannot take it.** `supervisorctl stop`
  returns when processes are signalled, not when the kernel has reclaimed their
  memory, and the engine holds a **95.37 GiB** BF16 n-gram table in *host* RAM.
  On 2026-09-08 an A/B sweep started the next boot before the old one's pages
  were freed, twice, and `systemd-oomd` killed the **whole
  `agent-supervisord.service` unit** — 953 processes the first time, 793 the
  second. Peak RSS 230.3 GiB. It has happened twice since (2026-09-15 23:52Z,
  620 processes; 2026-09-17 17:09).
- **The RAM wait is not what keeps oomd off the unit** — read the header of
  `agent-services/bin/ram-boot-gate.sh`, which says so in full, before leaning on
  it. On 2026-09-17 that wait
  passed at 198 GiB and the unit was killed 129 s later, because **one** boot
  drives its own cgroup to ~226 GiB (a 170 GiB checkpoint read plus a 95 GiB
  shared mapping, page cache charged to the reader's cgroup) and so consumes the
  very gauge the wait reads — `MemAvailable` fell to 79 GiB mid-load. What
  protects the stack is `Slice=lloyd.slice` on `agent-supervisord.service`
  (oomd watches only `app.slice`); the wait answers the narrower question it
  was written for — has the *previous* engine's mapping been released — and
  raising its floor will not stop a kill.
- **Two routes, one definition.** Both thresholds live in
  `agent-services/bin/ram-boot-gate.sh` and neither route keeps a copy: the
  landing route reads it through `scripts/automod/ram_gate.py`, the sweep route
  shells in the same file. Production restarts go through
  `scripts.automod.round restart --only agent-llm-primary`, whose
  `_restart_primary` (in `scripts/automod/promote.py` — find it by that symbol,
  this page used to carry a line number and it was 596 lines wrong) waits
  `MemAvailable` back to `PRIMARY_RAM_FLOOR_GIB` and refuses under
  `PRIMARY_RAM_ABORT_GIB`. `flash-next-run-arm.sh` is the A/B sweep runner, and
  waits to `SWEEP_RAM_WAIT_GIB` and aborts below `SWEEP_RAM_ABORT_GIB` — a lower
  bar by design (the definition's header says why), so it is not the production
  restart route even though it restarts the same program. Both pairs are
  machine- and day-specific; read that file and `/proc/meminfo`, not this page.
- **A venv switch compiles, and the compile is its own memory event.** The
  primary venvs each carry a flashinfer whose `build.ninja` embeds that venv's
  absolute include paths — so every switch between `vllm-flash-next-main` and
  `-main-0910` rebuilt all ~64 `fused_moe_120` objects `nproc` (32) wide: on
  2026-09-18 09:39 that put 83 GiB of `cicc` on top of the PLE table, hit
  `MemAvailable` 0, and the boot had to be stopped. Since `0150e88b` the
  launcher defaults `FLASHINFER_WORKSPACE_BASE` to `$VLLM_VENV` (one kernel
  cache per venv, so a switch costs nothing) and `MAX_JOBS` to 8 (a real
  rebuild peaks near 45 GiB).
- **Don't start a second Flash-Next engine on GPU 1** while this one is up:
  two 95 GiB PLE tables is that same OOM.
- `flash-next-bootfacts.sh` after any boot you did not watch.

**Parallel tool calls remain off.** The original plan listed
`harness.parallel_tool_calls.enabled: true` on the grounds that fewer
iterations mean fewer re-admissions. That reason was wrong: the flag changes
how an iteration's tool calls are *dispatched*, not how many the model emits,
and the prompt is identical either way. What it saves is tool wall time inside
an iteration. Its soak checklist — `mcp_pool:` warnings in `logs/server.err`,
`[iv.observer] inject` placement, `harness.empty_terminal_iteration` counts —
has still not been run as of 2026-09-11.

## 9. Don'ts

- Don't raise KV bytes on BF16, touch the power cap (§2), or revisit
  `--async-scheduling`, `GDN_PREFILL_BACKEND` or the MTP arms — none was the
  cause of anything in §6.
- Don't read `tokens/step` or `prompt_tokens_total` as evidence about prefill:
  on this build both are blind until a request completes. Read KV climb and
  per-iteration `cache_read`. Don't compute a reuse rate from `usage.db`'s
  aggregate columns (`input_tokens` is the peak, `cache_read` the sum). Don't
  select sessions by filename date — worker ids were minted in UTC until
  2026-09-10.
- Don't use `pool.pause()` as a mitigation — every landing's `round restart`
  clears it.
- Don't put YaRN in `--hf-overrides` (§4).

## 10. Still open

- **The acceptance bar, for the fleet as it runs today** — `workers.slots` 6
  and `workers.sources.autocode.max_inflight` 2 (4 until the evening of
  2026-09-24), so two long-lived rounds resident beside triage, the scheduled tasks and a chat. The bar is met
  by **one named full UTC day** — the day an extract on disk covers, which is a checkable
  thing, where the phrase this bullet used to carry was not — when that day's window
  carries **chat turns** and all four of its conditions hold: (a) no chat turn carries a prefix
  miss, (b) the fleet's misses and re-prefilled tokens per day are at or under
  §6.1's per-day baseline, (c) KV p50 is under the gate
  (`workers.kv_gate.max_kv_usage`, 0.60), and (d) no two-request window runs
  under 15 tok/s that is not a cold admission. Chat turns present in the window is a
  population requirement, not a fifth measurement: (a) is equally true of a day with no chat
  in it at all — zero of zero — so a window carrying no chat turn does not test (a) and
  cannot clear the bar. (d) is counted per engine status
  line over what the engine computed in its 10 s — prompt *and* generation —
  which is a stricter population than the decode speed a person feels: a pass
  there is a claim about the engine, not about chat. The bar written for
  slots = 2 asked for *zero* misses after iteration 2; with several long-lived
  contexts sharing one pool, each idle between its own iterations (below), that
  cannot hold, so the re-stated bar asks for what a person feels (a, d) and a
  budget for the rest (b). Clearing it needs a day with real chat in it, and
  the day counted below is still the reading this page marks the four criteria
  against, and 2026-10-09 is recorded below as a later day on which all four
  hold as well — with 2026-10-23 the newest such day as counted through
  2026-10-24 — yet naming a later clearing day re-points neither that counted
  reading nor the four marks made against it, which stay 2026-09-25.
- **The counted reading: 2026-09-25 00:00 → 2026-09-26 00:00 UTC** (one full
  UTC day at the shape the bar names — slots 6, 2 rounds, the
  844,969-token FP8 pool — and the first day counted at it, since the 09-23
  reading below was taken at four rounds), from `usage.db`, the
  `brain1.prefix_miss` events and the engine's status lines, derived by
  `scripts/vllm_prefix_miss_window.py` over the extract committed as
  `tests/fixtures/vllm_prefix_miss_2026-09-25.json`: **443 turns, 443
  measured, 16 turns carrying 46 misses and 5,664,101 re-prefilled tokens**,
  worst turn 929,365. The day need not be free of bench and worker turns for any of this to
  be about chat: `session_kind` separates the two before (a) counts anything, so a window of
  443 turns can carry 23 that a person typed. What this day adds over 09-23 is the chat in
  it. By session kind (misses / re-prefilled):
  archreview 18 / 2.4M, autonomy 16 / 1.9M, deepresearch 4 / 0.5M, autocode
  4 / 0.4M, youtubediges 3 / 0.3M, autotriage 1 / 0.1M. **That list is a miss breakdown, not
  the day's turn mix** — it is derived over the 16 turns that missed, grouped by kind
  (`scripts/vllm_prefix_miss_window.py:305`), so every turn that missed at least once is
  in it and the turns that never missed are not. So this page states no turn-mix figure and
  no chat-session count, because the extract
  cannot produce either: its turn rows are `[iso_ts, kind, misses, tokens]` with no session id
  in them, and the kind is already resolved at extract time. Carrying raw session ids in the
  extract is therefore decided against, not left open: raw ids would add no figure (a)-(d)
  needs, and every question about a day that a raw id could answer is answerable by a live
  query against `usage.db` — the one in (a)'s bullet is the standing example. Re-open
  trigger, both halves required: some future bar clause needs a figure that is load-bearing
  for acceptance *and* not answerable by a live `usage.db` query. At that point `extract` is
  extended and this fixture re-cut in the same round, so this page never cites a figure the
  extract cannot produce. 46 miss iterations
  logged, 42 of them fully cold (nothing cached) and 4 partial.
- **(a) passes**, and now over a population one can point at. 0 of the day's 23 chat turns
  carries a prefix miss — the criterion the 09-23 reading could not test at all, since its
  chat count was a handful and its rounds were four. A **chat turn** is a turn row whose
  session id `session_kind` (`scripts/vllm_prefix_miss_window.py:84`) classifies as
  `chat`, and that classifier counts `chat` by exclusion: an id is chat unless it starts
  `task:` or splits on `_` into four or more parts, whose third part is then the producer
  slug (`20260925_041134_autocode_bd3f` → `autocode`). The mint behind nearly every chat id
  is `create_session`, which appends the literal `iv` to every chat session it pre-creates
  (`app/routers/sessions.py:917`, `suffix = "iv" + secrets.token_hex(2)`). That line runs
  ahead of anything the request body is asked, so the three-part `<ts>_iv<hex>` shape is
  what a pre-created chat id *is*, not a mark of anything the caller opted into. The
  `inner_voice` body flag is read later in that same handler and picks what a session does,
  never what it is called — the association this bullet used to state the wrong way round,
  and the reason no chat population can be read back out of an id's prefix. The other mint
  is the message path's fallback (`app/routers/messages.py:2117`), reached only by a
  `POST /message` arriving with no session id to append to; in ordinary operation the chats
  this engine serves come through the mint above, so these are not two equally-weighted
  sources of the 23. Three parts each, so neither is mistaken for a producer's. 23 is
  therefore every turn that came from a chat-shaped id, and a turn whose
  id parses to another kind is invisible to (a) rather than counted in it. The mint that is
  *not* in the 23, though its shape looks like a chat id's, is `new_background_session_id`
  (`app/sessions_io.py:282`): its four-part ids carry a producer slug as that third part, so
  they are counted as whichever slug they name. #1719 was filed asking this bullet to cite
  that mint as the chat id's, which is how a chat population would end up naming background
  turns. **(a) is day-scoped — the mark names the day it is counted over — and its
  population requirement is CLOSED.** The mark above is a claim about the day the window
  covers, not about chat in general: it says no chat turn carried a miss on that day. And
  (a) does discriminate, because chat turns carry misses on other days at a pooled rate
  across the record. This page writes down neither that rate nor the per-day counts, because
  both come out of the one read-only query below, and a hand-copied figure would be a number
  that rots the week the record moves. That query selects chat exactly the way `session_kind` does — not
  `task:`-prefixed, and too few `_`-separated parts to carry a producer slug — and prints
  per-day chat turns beside the per-day count carrying at least one miss:
  `sqlite3 -readonly ~/lloyd-data/usage.db "select substr(ts,1,10) as day, count(*) as chat_turns, sum(prefix_misses>0) as chat_turns_with_a_miss from usage where session_id not like 'task:%' and length(session_id)-length(replace(session_id,'_',''))<3 group by day order by day"`.
  It is also the re-count. owed-check ruled on 2026-09-29 that 23 chat turns is the
  machine's own chat volume and the busiest chat day in the record up to 2026-09-30 — the
  record being what that query can see, which starts where (b) says `usage.db` starts and
  ends at the date just named — and that a day at that volume clears the bar's population
  requirement: closed, not open, and the last time it is asked here as an open question.
  The ruling is owed-check's and stands until a re-count moves it, and moving it means that
  query returning a day at or above that volume on which a chat turn carries a miss — both
  halves read off the two columns that query already prints, because a larger day with no
  miss only says the machine chats more, and a miss on a smaller day is trigger one's to
  fire, not this ruling's to move. A round does not get to re-ask the question instead of
  running it.
- **Against §6.1, per day: (b) passes.** §6.1's baseline is 194 misses and
  20.6M tokens over *two* days (09-08/09) — 97 misses and 10.3M tokens a day.
  This window is 46 and 5.7M in *one* day, about 0.5x the misses and 0.5x the
  tokens a day of the stall that §6 exists for, which is the whole of what (b)
  asks. The definitions differ at the edge (§6.1 counted ≥ 50k uncached, the
  counter counts < 50% cached, both at ≥ 100k); at half the budget, that edge
  is not what decides it. The 2026-09-11 spot reading this page used to quote
  (135 misses, 20.4M, 24 h) and the 09-19..21 days read off the old database
  by #1339's triage are history now: `usage.db` starts at 2026-09-22 20:17
  UTC, after the 09-22 wipe, and cannot re-derive them. The day this section
  counted before, 2026-09-23, is history for a different reason — its extract
  is still on disk as `tests/fixtures/vllm_prefix_miss_2026-09-23.json`, and
  its figures are deliberately not quoted here, so they cannot rot beside
  this one.
- **Where a KV history can come from.** Not `engine_pressure`: its ring is
  300 s (`DEFAULT_WINDOW_S`, `engine_pressure.window_seconds`) in the backend's
  memory, emptied by every restart. The engine's own status line is the only
  record — `Running: N reqs, Waiting: N reqs, GPU KV cache usage: NN.N%`
  every 10 s while it has work, in `logs/services/agent-llm-primary.log*`,
  stamped in local time with no year. Rotation is what bounds a day's life as
  something that can still be counted, and it is bounded by bytes, not days:
  supervisor rotates this logfile at `stdout_logfile_maxbytes` (10 MB per
  file, a handful of rotations kept), so how many days of status lines survive
  depends on how busy the engine was — days on this machine, and a number this
  page will not quote because it is a fact about a log directory on the day you
  look at it. What follows from it is not a number: the engine lines behind (c)
  and (d) expire, so count a day the day it happens. Over the window, 5,968
  such lines: **KV p50 0.20 / p90 0.45 / max 0.90**,
  `Running:` 1 at the median. Idle intervals print no line, so the true p50 is
  lower still, and (c) passes.
- **Eviction: gate-level KV in most of the gaps, free-pool churn in three.**
  Each miss joined to the lines in its *gap* — from the previous iteration's
  last proposed tool call, when its request ended and its blocks went back to
  the free queue, to the miss iteration's request: gap p50 0.1 s; KV peak in
  the gap **p50 0.671 / p90 0.804**, max 0.852; 26 of 46 at or over the 0.60
  gate, **none over 0.90**. The day before this one had the opposite shape —
  gaps of minutes, KV at moderate level, churn in most of them. Here half the
  misses came back inside a second with the pool sitting at gate level while
  they were out, and the gate holds *new* long-lived claims on a one-minute
  median, so a gap's peak says the pool was busy between claims rather than
  that the gate misread it. What the gaps do *not* show is churn: vLLM's free
  queue is LRU, and only in **3 of 46** gaps did the engine compute at least
  as many tokens as the free pool held at the gap's tightest, which is the
  most that could have reclaimed a paused prefix. The other 43 misses have no
  churn to explain them and are the candidates for the branch below, and that
  branch was ruled on (owed-check `20260927_232609_owedcheck_46d6`, #1720), with a
  re-open condition that has since fired, as the end of this paragraph says:
  **the non-churn misses are accepted as a bounded, documented loss, and
  the upstream unannotated draft-group annotation is not chased**. The causal
  attribution is unmeasured rather than merely unfinished — this build's warning
  does not claim reuse is disabled, and the day's 4 partial misses show reuse
  works — so filing an upstream issue against a build at `dff1bde` would be a
  capability chase with no measured gain. Re-open conditions, both countable from
  a future counted window: (i) any counted window in which a chat turn carries a
  prefix miss, or (ii) any counted day exceeding §6.1's per-day budget of 97
  misses / 10.3M re-prefilled tokens.
  The condition this ruling set for an upstream filing, a chat-turn miss with
  neither free-pool churn nor a gate-level KV explanation, has since been met on
  two independent counted days, each with its own bullet below and its own
  committed extract: 2026-09-29 (`tests/fixtures/vllm_prefix_miss_2026-09-29.json`)
  and 2026-09-27 (`tests/fixtures/vllm_prefix_miss_2026-09-27.json`). So the
  re-open has fired, and the report those two extracts would have supported —
  written from them and claiming only what they show, that churn and gate
  pressure are excluded for those events and nothing about cause — is **DROPPED,
  not owed**: **Alan ruled by hand on 2026-10-12**, on #2250, that the
  vLLM#57032 comment is not to be posted. That ruling is his alone to reverse, and
  a further counted day does not re-open it: the item closed `#2250 closed rejected:
  do not post the vLLM#57032 comment; dropped, not owed`, and the extracts stay committed and
  the exclusions they establish stay on the page, and what is not carried
  forward is the ask. The accepted
  loss still stands for every non-churn miss that is not such a chat-turn event.
  What the ruling above does with a LATER day is now on the record, because
  **2026-09-28 00:00 → 2026-09-29 00:00 UTC** fired **both** of its triggers,
  and it is recorded here as a re-open that attribution then closed rather than
  as grounds to chase. Trigger (i) fired: **1 of the day's 10 chat turns**
  (`2026-09-28T03:42:25`) carried misses, and that turn's **3 misses cost
  396,528 re-prefilled tokens**.
  Trigger (ii) fired: **243 misses / 30,028,609 tokens** against §6.1's per-day
  budget of **97 misses / 10.3M tokens**, the fleet baseline that sentence names
  divided by the two days it spans. Read trigger (ii) before reading anything into it:
  **231 of those 243 misses and 28,688,550 of the 30,028,609 tokens are
  autocode**, and §6.1's budget is a **2026-09-08/09** fleet baseline computed
  over a different load mix, so trigger (ii) firing on a day that is 95% one
  autonomous kind is not by itself evidence for the upstream chase — it is at
  least as much evidence the budget's denominator is the 09-08/09 fleet.
  Attribution first, on the rule the 09-25 split above uses: of the day's
  **242 miss events, 89 had free-pool churn in their gap and 153 did not**, and
  all **3** of that chat turn's misses churned — two of them with the gap's KV
  peak at or over the **0.60** gate (**0.897** over 634.7 s, **0.619** over
  541.1 s), and the third at a shallow peak of **0.429** over 470.1 s with
  **991,759** tokens computed inside the gap — past the **482,477** free blocks
  that peak implies on this pool, so LRU reclaims a freed prefix regardless.
  The ruling's
  own condition for an upstream filing is a chat-turn miss with **neither**
  churn **nor** a gate-level KV explanation, and this day produced none — so the
  2026-09-28 re-open **closes on its own evidence**: the day's non-churn misses
  are the same accepted loss, and no upstream report follows from it. The
  extract that carries this day is committed as
  `tests/fixtures/vllm_prefix_miss_2026-09-28.json`, because the status lines it
  was counted from are byte-rotated (about 17 h per 10 MB file at this load) and
  without the extract this paragraph would be unverifiable within the week; it
  is a SECOND extract, and 09-28 does not displace 09-25 as the counted reading,
  since a day whose chat turns carry a miss is a day that fails (a).

  Trigger (ii) is a tripwire calibrated to a fleet, not a quota this machine is
  expected to hold. Its two figures are §6.1's 09-08/09 fleet baseline divided by the
  two days that reading spans, and no per-kind mix for that fleet survives anywhere: the
  `usage.db` every per-day query on this page reads starts where (b) says it starts, which
  is after §6.1 was measured. So at the current load mix a counted day exceeds that budget
  routinely, and the days with a paragraph of their own are the exception rather than the
  pattern — they are the days this page has attributed, while the same per-day query prints chat turns
  carrying a miss on other days too, and trigger (i) is not called until the churn join says
  whether any of those is unexplained. The ruled consequence, so that the next over-budget day is
  not litigated again: **a day that fires (ii) and not (i) earns the load-mix and
  churn attribution this bullet already prescribes and produces no new §10 paragraph.**
  2026-09-28 stays the worked exemplar for the (ii) side because it is the day where
  both triggers fired and the attribution was done in full, not because over-budget is
  rare. The budget's home stays §6.1's baseline sentence: nothing here edits it. Whether
  (ii) firing routinely is itself grounds to re-point that budget at this machine's mix
  is no longer an open question: owed-check ruled it on 2026-10-01 (#1919), and the
  verdict is no re-point. Routine firing of trigger (ii) at the current load mix is not
  grounds, because the budget stands as a tripwire and not as a quota. A re-point requires a
  measured current-mix baseline naming the input that restores **97 misses / 10.3M
  tokens a day**, which is that baseline divided by the two days it spans, before any
  figure in §6.1 moves.
- **Two-request windows, and what (d) counts.** `two_request_throughput`
  reads every status line the window has. Lines with `Running:` 2 or more:
  **2,895**, median **2464.8 tok/s** combined, slowest **9.2**. Lines under the
  bar's 15 tok/s: **1**. Excluded as an admission in flight: **1** — 0 of them
  with a cold re-admission (§6.2's own floor: a prompt of ≥ 100k tokens with
  under half of it cached) overlapping the interval, and 1 with a chunked
  prefill climbing across it: KV rising, almost nothing counted, the whole
  prompt landing on the next line, which is §6.1's episode signature. Windows counted against (d): **0**, and (d) passes. That
  exclusion is the bar's own words — "that is not a cold admission" — turned
  into a predicate the script applies, and a line it excludes has to name
  which of the two evidences did it. A slow line with no cold re-admission
  across its interval and no rising KV is counted, and this day had none.
- **The 2026-09-29 re-open: the first day the ruling's own filing condition is met.**
  **2026-09-29 00:00 → 2026-09-30 00:00 UTC** is counted the same way, over the extract
  committed as `tests/fixtures/vllm_prefix_miss_2026-09-29.json` and derived by
  `scripts/vllm_prefix_miss_window.py` at the `workers.kv_gate.max_kv_usage` gate; every
  figure in this paragraph is that derivation's output, recomputed by
  `tests/test_vllm_doc_claims.py::test_the_filing_day_figures_are_the_derivation`, and
  this is a THIRD extract — 09-29 does not displace 2026-09-25 as the counted reading, for
  the reason 09-28 does not: a day whose chat turns carry a miss is a day that fails (a).
  Both triggers fired again. Trigger (i): **1 of the day's 3 chat turns**
  (`2026-09-29T03:13:17`) carries a prefix miss, so criterion (a) does not hold. Trigger
  (ii): **139 misses / 16,403,836 tokens** against §6.1's per-day budget of **97 misses /
  10.3M tokens**, over on both sides, so criterion (b) does not hold either. Read (b) the
  way 09-28's was read: **135 of those 139 misses and 16,042,399 of the 16,403,836 tokens
  are autocode** — **97%** of the day is one autonomous kind — and §6.1's budget is a
  **2026-09-08/09** fleet baseline measured over a different load mix, so (b) failing here
  is at least as much evidence about the budget's denominator as about this engine.
  (c) and (d) both hold: **7,155 such lines**, **KV p50 0.20 / p90 0.41 / max 0.87**,
  `Running:` **2** at the median; and of **3,579** lines with two requests resident
  (median **2205.9 tok/s**, slowest **7.9**) the **6** under the bar's 15 tok/s are all
  excluded as admissions in flight — **6 of them with a cold re-admission** overlapping
  the interval and **0 with a chunked prefill** climbing across it — so nothing is
  counted against (d). The day's gap join, on the rule the 09-25 split above uses:
  **gap p50 100.1 s**; KV peak in the gap **p50 0.378 / p90 0.550**, max **0.873**, with
  only **6 of 138** at or over the **0.60** gate and none over 0.90; and of the day's
  **138 miss events, 43 had free-pool churn in their gap and 95 did not**. So the day's
  shape is 09-25's — a low peak, churn in a minority of the gaps — not 09-28's, and those
  95 non-churn misses are the same accepted loss the ruling above describes.
  What makes this day a different record is that one chat turn, and it is one event on
  one day: `2026-09-29T03:13:17`, **iteration 24**, a prompt of **120,406 tokens** with
  **cache_read 0**, whose gap is **0.2 s** — a single engine status line — with a gap KV
  peak of **0.574**, which is under the **0.60** gate. Inside that gap the engine computed
  **84,448** tokens against the **359,957** free blocks that peak implies on the
  **844,969**-token pool — a quarter of it, nowhere near the walk LRU needs to reclaim a
  paused prefix — so the gap explains nothing. This is therefore a chat-turn miss with
  **neither free-pool churn nor a gate-level KV explanation**, which is exactly the
  condition the accepted-loss ruling named as what an upstream filing was waiting for. The
  09-28 paragraph above produced none and closes on that; this day produced one, and the
  two statements do not contradict each other because they are two measurements: all three
  of 09-28's chat misses churned, this one did not and did not sit at the gate either. What
  followed was replication rather than a filing on one event. This was the **first counted
  day on which the condition is met**, and the earlier day whose chat turns also carry
  misses had not been counted when this paragraph was written. It has been since: the next
  bullet counts 2026-09-27 over `tests/fixtures/vllm_prefix_miss_2026-09-27.json`, and the
  condition holds there too, so it now stands on two independent days and two committed
  extracts, that one and this day's. The engine lines behind both expire the way every
  other day's do, which is why each day was committed as an extract when it was counted. The
  escalation this day was the first to meet the condition for is **DROPPED, not owed**:
  **Alan ruled by hand on 2026-10-12**, on #2250, that the vLLM#57032 comment is not to
  be posted, and no counted day re-opens it.
- **The 2026-09-27 count: the filing condition is met on a second, earlier day.**
  **2026-09-27 00:00 → 2026-09-28 00:00 UTC** is the earlier day the paragraph above left
  uncounted, counted the same way over the extract committed as
  `tests/fixtures/vllm_prefix_miss_2026-09-27.json`; every figure in this paragraph is
  recomputed from it at the `workers.kv_gate.max_kv_usage` gate by
  `tests/test_vllm_doc_claims.py::test_the_replication_day_figures_are_the_derivation`. It
  is a FIFTH extract and moves none of the other four: this day does not displace
  2026-09-25 as the counted reading. Trigger (i): **2 of the day's 4 chat turns**
  (`2026-09-27T22:17:08` and `2026-09-27T23:34:02`) carry prefix misses, **17 misses /
  2,268,892 tokens** between them, so criterion (a) does not hold. Trigger (ii): **201
  misses / 25,082,453 tokens** against §6.1's per-day budget of **97 misses / 10.3M
  tokens**, over on both sides, so criterion (b) does not hold either, with the caveat the
  other two days carry: **161 of those 201 misses and 20,201,674 of the 25,082,453 tokens
  are autocode** (**80%**), read against a **2026-09-08/09** fleet baseline measured over
  a different load mix. (c) and (d) both hold: **6,521 such lines**, **KV p50 0.19 / p90
  0.51 / max 0.99**, `Running:` **1** at the median; and of **3,244** lines with two
  requests resident (median **2408.4 tok/s**, slowest **8.0**) the **6** under the bar's 15
  tok/s are all excluded as admissions in flight — **6 of them with a cold re-admission**
  overlapping the interval and **0 with a chunked prefill** climbing across it. The gap
  join: **gap p50 0.5 s**; KV peak in the gap **p50 0.520 / p90 0.789**, max **0.964**,
  with **78 of 202** at or over the **0.60** gate and **5** of them over 0.90; and of the
  day's **202 miss events, 52 had free-pool churn in their gap and 150 did not**.
  The chat misses, event by event, on the rule the 09-29 attribution uses: of the **17
  chat miss events**, **6** had free-pool churn in their gap, **7** more had a gap KV peak
  at or over the gate, and **4** had neither. Those 4 are all in the turn
  `2026-09-27T23:34:02`, every one a prompt with cache_read 0 on the **844,969**-token
  pool, and they are:
  iteration 4, a prompt of 116,805 tokens after a gap of 0.1 s, gap KV peak 0.547, with
  3,973 tokens computed in the gap against 382,771 free blocks;
  iteration 12, a prompt of 125,371 tokens after a gap of 0.7 s, gap KV peak 0.595, with
  86,516 tokens computed in the gap against 342,212 free blocks;
  iteration 13, a prompt of 126,471 tokens after a gap of 0.1 s, gap KV peak 0.468, with
  187,300 tokens computed in the gap against 449,524 free blocks;
  iteration 38, a prompt of 123,864 tokens after a gap of 0.1 s, gap KV peak 0.148, with
  546 tokens computed in the gap against 719,914 free blocks.
  The iteration 12 event is marginal and is named as such: its peak of 0.595 is 0.005
  under the 0.60 gate, one status line's rounding from a gate-level explanation, and the
  verdict does not rest on it. Set it aside and three events remain whose peaks are well
  under the gate, the last of them on a pool that was 85% free with 546 tokens computed
  while the prefix was out. So this is a second independent day carrying a chat-turn miss
  with **neither free-pool churn nor a gate-level KV explanation**: **the condition is met
  on two independent counted days**, 2026-09-29 on one event and this day on three, or
  four with the marginal one. What the two extracts, as counted through 2026-09-29, support is
  an exclusion and not a cause: free-pool churn and gate pressure are ruled out for these
  events, and nothing on this page measures that the unannotated draft group below is the
  reason. The upstream
  escalation that would have followed from this and the day above it is **DROPPED, not
  owed**: **Alan ruled by hand on 2026-10-12**, on #2250, that the vLLM#57032 comment is
  not to be posted, so this page promises no write to a third-party repository and records
  no issue URL.
- **The 2026-10-01 count: the filing condition is met on a third counted day, and the gap
  shape of every qualifying event is on the page.** **2026-10-01 00:00 → 2026-10-02
  00:00 UTC** is counted the same way over the extract committed as
  `tests/fixtures/vllm_prefix_miss_2026-10-01.json`; every figure in this paragraph is
  recomputed from it at the `workers.kv_gate.max_kv_usage` gate by
  `tests/test_vllm_doc_claims.py::test_the_sixth_day_figures_are_the_derivation`. It is a
  SIXTH extract and moves none of the other five: like the two days before it, this day
  does not displace 2026-09-25 as the counted reading, because a day whose chat turns carry
  a miss is a day that fails (a). Trigger (i): **1 of the day's 10 chat turns**
  (`2026-10-01T17:16:27`) carries a prefix miss, so criterion (a) does not hold. Trigger
  (ii): **1,189 turns, 47 of them carrying** misses gives **154 misses / 19,597,119
  tokens** against §6.1's per-day budget of **97 misses / 10.3M tokens**, over on both
  sides, so criterion (b) does not hold either, with the caveat the other counted days
  carry: **147 of those 154 misses and 18,848,653 of the 19,597,119 tokens are autocode**
  (**95%** of the day is one autonomous kind) against a **2026-09-08/09** fleet baseline
  measured over a different load mix. (c) and (d) both hold: **7,814 such lines**, **KV p50
  0.24 / p90 0.46 / max 0.89**, `Running:` **2** at the median; and of **4,512** lines with
  two requests resident (median **2162.6 tok/s**, slowest **7.4**) the **16** under the bar's
  15 tok/s are all excluded as admissions in flight — **7 of them with a cold
  re-admission** overlapping the interval and **9 with a chunked prefill** climbing across
  it — so nothing is counted against (d). The day's gap join, on the rule the two paragraphs
  above use: **gap p50 24.8 s**; KV peak in the gap **p50 0.411 / p90 0.640**, max
  **0.894**, with **24 of 154** at or over the **0.60** gate and **0** of them over 0.90;
  and of the day's **154 miss events, 56 had free-pool churn in their gap and 98 did not** —
  09-25's shape again, not 09-28's. The chat miss, event by event: the day has **1 chat
  miss event**, **0 of them with free-pool churn in the gap**, **0 more with a gap KV peak
  at or over the gate**, and **1 with neither**. That one is `2026-10-01T17:16:27`,
  **iteration 20**, a prompt of **159,350 tokens** with **cache_read 0**, **a gap of 0.1
  s** — a single engine status line — with a gap KV peak of **0.453**, which is under the
  **0.60** gate, and **15,363** tokens computed in the gap against the **462,198** free
  blocks that peak implies on the **844,969**-token pool: under a fifth of it, nowhere near
  the walk LRU needs to reclaim a paused prefix, so the gap explains nothing. This is
  therefore a chat-turn miss with **neither free-pool churn nor a gate-level KV
  explanation**, one event on one day, and the **third counted day on which the condition
  is met** after 2026-09-29 and 2026-09-27. What a third day adds is the shape of the gap,
  because a gap is the one quantity on this page thin enough for a reader to mistake a
  day's distribution for an event's. The eight chat miss events now meeting the condition are
  2026-09-27's four at 0.1, 0.7, 0.1 and 0.1 s, 2026-09-29's one at 0.2 s,
  2026-10-01's one at 0.1 s, 2026-10-15's one at 126.5 s and 2026-10-25's one at 0.1 s:
  none of the six before
  2026-10-15 exceeds 0.7 s, and each one is spanned by a single engine status line, while
  2026-10-15's 126.5 s gap spans 14 status lines. Those are the qualifying events' gaps, not
  the days' — the same five windows' overall gap p50s are 0.5, 100.1, 24.8, 100.2 and 205.1 s,
  medians over every miss event of a day, and the largest of them, 205.1 s, is
  2026-10-25's, while the longest qualifying gap of all is 2026-10-15's 126.5 s. So the five
  days do not agree on one shape: the three this paragraph counted are a prefix dropped between two
  consecutive requests inside one status line, and 2026-10-15's is a prefix dropped across a
  two-minute idle stretch, on a pool that neither churned nor reached the gate. A third
  qualifying day adds evidence, not stance: owed-check
  ruled on 2026-10-06 (#2248's owed entry 3, recorded here by #2268) that the condition was
  already met on the second counted day and its consequence published, so the accepted-loss
  ruling and its consequence stand as written for every non-churn miss. The ask that
  consequence left open is a separate matter, and it is closed below.
  What the third day does change is the report's evidence set — and that set has since
  grown, because 2026-10-25 below is the **fifth counted day on which the condition is
  met**. What this paragraph's ruling now points at is therefore the five extracts
  2026-09-27, 2026-09-29, 2026-10-01, 2026-10-15 and 2026-10-25, each committed because the engine
  lines behind it expire the way every other day's do. What those five support is the
  exclusion they measure and not a write: the escalation they were assembled for is
  **DROPPED, not owed** — **Alan ruled by hand on 2026-10-12**, on #2250, that the
  vLLM#57032 comment is not to be posted, and no counted day re-opens it.
- **The 2026-10-15 count: the filing condition is met on a fourth counted day, and its
  qualifying gap is the first that is neither sub-second nor one status line.**
  **2026-10-15 00:00 → 2026-10-16 00:00 UTC**, gate **0.60**, the seventh extract —
  `tests/fixtures/vllm_prefix_miss_2026-10-15.json`, committed byte-for-byte as the daily job
  wrote it (#2852). **508 turns, 50 of them carrying misses gives 110 misses / 12,251,791
  tokens** (worst turn 856,098), and **1 of the day's 10 chat turns** carries one, so
  this day cannot close criterion (a) either, and `chat_turns_with_misses` is the 1 that
  §10's accepted-loss ruling is about.
  Load mix is the reason the day looks quiet and is not: autocode's four rounds take
  11,780,462 of the 12,251,791 tokens and 106 of the 110 misses, and chat takes 1 miss of
  112,821 tokens. **KV p50 0.17 / p90 0.39 / max 0.86** with Running requests at **1** for
  the median sample, so **(c) holds** with room to spare, and 109 misses join a status line
  behind them at **gap p50 100.2 s** with **KV peak in the gap p50 0.363 / p90 0.583, max
  0.749** — **10 of 109** at or over the **0.60** gate and **0** of them over 0.90, so the
  misses are not admission pressure either. Criterion **(d) holds** on its own rule: 2,861
  two-request windows, **2165.3 tok/s** at the median, slowest 8.6, and both of the two under
  the 15 tok/s bar are cold admissions in flight rather than an idle engine.
  `2026-10-15T15:54:11` is that one chat miss: **iteration 17** of a **112,821 tokens**
  prompt admitted with **cache_read 0**, so a prefix was dropped rather than never built,
  over **a gap of 126.5 s** spanning **14 engine status lines** whose peak is **0.511**,
  **under the 0.60 gate**, while **408,165 tokens computed in the gap** against the
  **413,190 free blocks** that peak implies on the **844,969-token pool** is 98.8% of what
  the walk would have to evict, so neither free-pool churn nor a gate-level KV
  explanation covers it — exactly §10's filing condition — and 2026-10-15 is therefore, as
  counted through 2026-10-15, the **fourth counted day on which the condition is met** and the
  report's evidence set is **the four extracts 2026-09-27, 2026-09-29, 2026-10-01 and
  2026-10-15**; the set has grown since, and the 2026-10-25 paragraph below states what it is
  now.
  That arithmetic sits on a pool this window never measured, and saying so is part of the
  reading: this is the first counted day with **no boot line** inside it, because #2665
  bounds a `GPU KV cache size:` line to its own window and a day the engine was not restart
  for legitimately ships none — which is why the extract's own churn join is unmeasured
  rather than zero. The **844,969** above is therefore the size read from the committed
  boot-line extract `backlog/data/agent-llm-primary.log`: the last boot before the window is
  `INFO 10-12 16:21:06 … GPU KV cache size: 844,969 tokens`,
  and the file spanning the whole day holds no boot line at all, so the engine that served
  2026-10-15 ran on the pool it booted with at **2026-10-12 16:21**. At that pool the day's
  churn join is **44 of 109** gap-joined misses churning the free pool. The margin on THIS
  event is thin and a reader should not take it as comfortably as 2026-10-01's, where 15,363
  tokens went against 462,198 free blocks: not-churned survives here only above an
  834,693-token pool, 1.2% under the one named, and on the 484,612-token pool the engine
  ALSO booted on 2026-10-12 this same gap would read as churned. So the day qualifies on the
  denominator that served it, and it is the weakest of the four as counted through 2026-10-15.
  One more thing this day moves, and it moves it against the page's own prose: the gap-shape
  generalisation above, that every qualifying gap is sub-second and spanned by a single status
  line, was true of the six events counted through 2026-10-01 and is false of this seventh at
  126.5 s over 14 lines — the first qualifying drop across an idle stretch rather than between
  two consecutive requests, which is a different mechanism and cannot be folded into that
  sentence. A fourth qualifying day again adds evidence, not stance: the accepted-loss ruling
  and its consequence stand as written for every non-churn miss, and this day's event joins the
  four-extract evidence set as counted through 2026-10-15 rather than an ask — the escalation is
  **DROPPED, not owed**: **Alan ruled by hand on 2026-10-12**, on #2250, that the
  vLLM#57032 comment is not to be posted, and no counted day re-opens it.
- **2026-10-09 is the newest day, as counted through 2026-10-19, on which all
  four acceptance-bar criteria hold.** That bound is no longer the page's
  headline: as counted through 2026-12-18, 2026-12-17 clears all four, and that day
  now carries the page's headline — 2026-12-15 held that claim before it, as counted
  through 2026-12-15, 2026-12-11 held that claim before it, as counted
  through 2026-12-11, 2026-12-08 held it before that, as counted through 2026-12-10,
  and 2026-10-23 held it before those, as counted
  through 2026-10-24 — and what
  follows re-derives this day's own figures unchanged rather than restating them
  from memory. Derived by
  `scripts.vllm_prefix_miss_window.derive` over the extract committed as
  `tests/fixtures/vllm_prefix_miss_2026-10-09.json`, byte-identical to the
  standing daily job's copy, at the gate `config.yaml` carries (0.60): 0 of the
  day's 9 chat turns carries a prefix miss, so (a) holds over a population a
  person can point at rather than over zero of zero; 90 misses and 10,120,616
  re-prefilled tokens against §6.1's per-day 97 and 10.3M, which is 92.8% of the
  misses and 98.3% of the tokens, so (b) holds with 1.7% of the token budget
  left and the page calls that thin rather than rounding it up; KV p50 0.172, so
  (c) holds with room; and 4 of 2,318 two-request windows run under 15 tok/s,
  all 4 of them excluded as cold admissions in flight with 0 counted against, so
  (d) holds. The day is 406 turns, 406 measured, 37 turns carrying the 90
  misses, and its pool comes from a boot line inside the window: **844,969**
  tokens, the FP8 size named above. What this day does not do is replace
  anything. 2026-09-25 stays the counted reading the four criteria are marked
  against, and the filing-condition evidence set is unmoved — `derive` gives 0
  chat turns with a miss, so no event on 2026-10-09 meets the accepted-loss
  filing condition and the paragraphs above still count four days. Nor is it
  today's engine: the day predates the **2026-10-12 16:21** boot, so it was
  served before the vLLM main `a98247ab4db6` build §1 names, and what carries to
  the fleet as it runs now is the bar's shape, not its engine. 2026-10-03 clears
  the same four on the daily job's copy, which is not in the tree, so this page
  states no figure for it and headlines it nowhere.

- **2026-10-23 cleared all four acceptance-bar criteria as counted through
  2026-10-24, and held the page's headline until 2026-11-10 displaced it.**
  Derived by
  `scripts.vllm_prefix_miss_window.derive` over the extract committed as
  `tests/fixtures/vllm_prefix_miss_2026-10-23.json`, byte-identical to the
  standing daily job's copy, at the gate `config.yaml` carries (0.60): 0 of the
  day's 3 chat turns carries a prefix miss, so (a) holds — over a chat
  population of 3, thinner than 2026-10-09's 9, and still not the zero of zero
  the bar refuses to test; 79 misses and 8,482,836 re-prefilled tokens against
  §6.1's per-day 97 and 10.3M, which is 81.4% of the misses and 82.4% of the
  tokens, so (b) holds with 17.6% of the token budget left and the page calls
  that margin a budget it is inside rather than a trend; KV p50 0.160, so (c)
  holds with room; and 3 of 2,391 two-request windows run under 15 tok/s, which
  `derive` splits 2 with a cold engine still loading the model in flight and 1
  sitting on a cold prefill — all 3 excluded as cold admissions, **0 counted
  against**, so (d) holds on the ruled exclusion rather than on an unexamined
  count. The day is 496 turns, 496 measured, 35 turns
  carrying the 79 misses. Its pool is the one figure here this day cannot
  produce: `derive` reports **no measured pool** for the window at all, because
  `#2665` bounds a `GPU KV cache size:` line to its own window and this day was
  served without a restart inside it, so the **844,969** the free-pool arithmetic
  divides by comes from the pinned provenance beside `NO_BOOT_POOL` in
  `tests/test_vllm_doc_claims.py`, whose committed witness puts the boot that
  served this day at `INFO 10-19 17:59:37 … GPU KV cache size: 844,969 tokens`.
  That boot postdates the **2026-10-12 16:21** engine, so unlike 2026-10-09 this
  is not a pre-`a98247ab4db6` reading; which build served it is not a figure the
  extract can produce, so this page names none. What this day does not do is
  replace anything. 2026-09-25 stays the counted reading the four criteria are
  marked against, and the filing-condition evidence set is unmoved — `derive`
  gives 0 chat turns with a miss, so no event on 2026-10-23 meets the
  accepted-loss filing condition and the paragraphs above still count four days.
  Of the days between the two counted ones, the standing daily job's copies for
  2026-10-20, 2026-10-21, 2026-10-22 and 2026-10-24 clear none of the four;
  those copies are not in the tree, so this page states no figure for them and
  the bound was a counting one, owed-check's to move with the next extract. It
  moved on 2026-11-11, when #3693's DISPLACE ruling landed and 2026-11-10 took the
  headline in the bullet that closes this section. Clearing
  the bar is a measurement, not a ruling, and this day settles nothing by itself:
  owed-check still owes the flip its ≥7 days of real ticks clearing both numbers and
  the `autocode.status_pipeline` / `close_on_settle` handover decision carried from
  #3089, and a better day moves none of the four marks made against 2026-09-25 —
  which stays the counted reading, as §6.1's budget keeps its home above and is
  quoted against it and no other.

- **The unannotated draft group.** `_warn_if_unannotated_eagle_mamba` — name the
  function, not the line, because the file it lives in moves between builds: the
  venv the conf pins now (`vllm-flash-next-main-1202`, vLLM main `44693d511`) has
  no copy of it at all — neither the function nor its warning text is anywhere
  in the installed package (checked 2026-12-02). In the `-1110` revert target
  (vLLM main `8f2ba935a`) it sits in `v1/core/kv_cache_planning.py`, def 1068
  and its `logger.warning` 1091, with the one-sentence text below. The def 2190 /
  warning 2215 this page quotes is the older
  `v1/core/kv_cache_utils.py`, in the `-main` (`dff1bde`) revert target; the
  2133/2166 this page used to quote is the
  `-0910` revert target's copy, and the kv_cache_utils.py in older
  notes is the *worker* build's. On the `-1110` build it says only "Speculative decoding (method=mtp) is enabled but no
  KV cache group could be identified as the draft model's" — the older
  builds' "prefix-cache reuse across requests will be disabled" is not in
  its text. Reuse across requests is not off wholesale here: 4 of the day's
  46 misses still read part of their prompt from cache.
- **YaRN's tool-choice effect is unsettled** (§4). Its short-prompt,
  long-context, retrieval, memory and prefill costs were measured on
  2026-09-21 and are nil or acceptable; 35 tool-choice queries leaned 95 vs
  89 of 105 against it, which is not conclusive and is the only thing
  standing between the staged arm and a decision.
- **The ≤2400 MHz clock cap from the only configuration described as stable
  on GPU 1 is not set** (§2.3), and the unit now clamps the card at 450 W, not
  that configuration's 400 W.

- **The 2026-10-25 count: the filing condition is met on a fifth counted day, and its
  qualifying event clears the gate by 0.2 pp, two quanta of the gauge.**
  **2026-10-25 00:00 → 2026-10-26 00:00 UTC**, gate **0.60**, the eleventh extract —
  `tests/fixtures/vllm_prefix_miss_2026-10-25.json`, committed byte-for-byte as the daily job
  wrote it (#3692). **463 turns, all 463 measured, 46 of them carrying misses gives 104 misses /
  11,891,022 tokens** (worst turn 1,012,048): **1.07x and 1.15x** of §6.1's per-day 97 / 10.3M,
  so **trigger (ii) fires**, and **1 of the day's 4 chat turns** carries misses, so **trigger (i)
  fires too** — and §10's only published exemption covers a day that fires (ii) *and not* (i), so
  this day is not exempt and the paragraph below is the record. Load mix, which must be read
  before (ii) carries any weight: autocode takes **85 of the 104 misses and 9,709,548 of the
  11,891,022 tokens — 81.7%**, autonomy 12, chat 5, deepresearch 1, owedcheck 1. That is nearer
  2026-09-27's 80% than the 09-28 exemplar's ~95%, so (ii) is one autonomous kind's volume on
  this day too, but at four-fifths rather than nineteen-twentieths. **(c) holds** with room:
  **KV p50 0.178 / p90 0.411 / max 0.870** over **6,371** in-window status lines, Running
  requests at **1** for the median sample, and the day's 104 misses join a status line behind
  them at **gap p50 205.1 s** with **KV peak in the gap p50 0.402 / p90 0.634, max 0.870** —
  **14 of 107** at or over the **0.60** gate and **0** over 0.90, so the misses are not admission
  pressure either. Criterion **(d) holds** on its own rule: **2,781** two-request windows,
  **2060.5 tok/s** at the median, slowest **8.5**, and **all 7** under the 15 tok/s bar are cold
  admissions in flight rather than an idle engine — **0 not-cold**.
  At that pool the day's **107** gap-joined misses split **46 churned / 14 at or over the gate / 7 both / 54 neither** — a churn-to-pressure ratio of **3.3** where 2026-09-28's was **6.8**, so this day leans on gate-level pressure far harder than the exemplar it is shaped like, and the five chat misses of its one chat turn split **2 churned / 3 at or over / 1 both / 1 neither**.
  One chat turn, `2026-10-25T03:32:33`, holds all **five** of the day's chat misses, and unlike
  every chat-miss day before it this one has to be walked event by event rather than characterised
  once, because its five misses are not one shape: **iteration 17** (a **124,848-token** prompt,
  **cache_read 0**) waited **499.9 s** across **50 status lines** peaking at **0.517**, under the
  gate, and **750,604 tokens computed in the gap** against the **408,120 free blocks** that peak
  implies on the **844,969-token pool** is 184% of what the walk could evict — **free-pool churn**,
  the drop this engine admits to on purpose. **Iteration 19** (**127,774 tokens**, gap **0.1 s**)
  sits behind a gap peaking at **0.656** and **iteration 29** (**142,578 tokens**, gap **0.1 s**)
  behind **0.616** — both **at or over the 0.60 gate**, which is the second explanation §10
  recognises. **Iteration 24** (**136,670 tokens**) is both at once: **502.8 s** across **51
  status lines** peaking at **0.792**, over the gate, with **1,975,393 tokens computed** against
  **175,754 free blocks**, so 11.2 times what could be evicted — churn and pressure together.
  That leaves **iteration 25** (**137,817 tokens**, **cache_read 0**, gap **0.1 s**, one status
  line, gap KV peak **0.598**, **634 tokens computed** against the **339,678 free blocks** that
  peak implies): neither free-pool churn nor a gate-level KV explanation covers it, so by the
  standing rule it is the day's one qualifying event, and **2026-10-25 is the fifth counted day
  on which the condition is met** — the report's evidence set is **the five extracts
  2026-09-27 (four events), 2026-09-29 (one event), 2026-10-01 (one event), 2026-10-15 (one
  event) and 2026-10-25 (one event)**.
  Say what kind of qualifying event it is, because the margin is the finding — and the margin is
  stated in the gauge's own units, not in a precision the gauge does not have. **0.598 clears the
  0.60 gate by 0.2 pp**: all 6,620 `kv_samples` values in this extract carry exactly one decimal in
  percent (min 0.0, max 87.0 — the same width as the day's own 0.870 peak), so the status line's
  least count is **0.1 pp**, and 59.8 sits **two quanta** of it below the 60.0% gate
  (0.2 pp = 2 × 0.1 pp). `0.002` is
  the same gap in fraction units, kept only because it is the unit this section has quoted the
  event in since #3692 filed it. What an earlier draft of this paragraph left open is ruled now, and
  the least count is what rules it: whether 0.598 is a real sub-gate reading or a rounding artefact
  is settled, not open — a value two quanta below 60.0 is not one rounded up onto it from over the
  gate, so 0.598 is a real sub-gate peak. And admission is an **exclusion test**, ruled and not
  open: an event with neither free-pool churn nor a gate-level KV explanation qualifies, so a
  margin that thin does not have to be argued into the qualifying set — it is in, however thin, and
  is recorded as marginal on the 0.595 precedent with its margin named, the way the page names its
  second 2026-09-27 event ("clears the gate by 0.005 and is not the load-mix shape at all — but the
  margin is thin, so it is named here rather than counted silently"). A marginal-only qualifying
  day moves the evidence set and nothing else: §6.1's budget, this section's newest-clearing-day
  headline and the vLLM#57032 ask are all unchanged, DROPPED, not owed. The status line after the
  one inside the gap belongs to this prompt too: it reports **68.9%**, +9.1 pp on the 59.8 reading,
  and its reported interval begins one interval after that in-gap line — about 9.5 s after the gap
  ends, so it is this prompt's own post-admission pressure and not a second admission. Stamps here
  are whole-second and truncated, so that wait is 9 to 10 s, not a measured 9.5. The day's own
  aggregate gives the join its context: **46 of 107**
  gap-joined misses churned the free pool and **14** sat at or over the gate, so on a day where
  gate-level KV was common it was the likelier outcome that this turn's five misses were already
  explained — and four of the five were.
  Like 2026-10-23 and unlike the September days, this window never measured its own denominator:
  the extract ships `pool_tokens: []` (#2665's windowing — no boot inside the window or its
  lookback), and the pool above is read from the committed boot-line extract
  `backlog/data/agent-llm-primary.log`, whose last boot record is `(EngineCore pid=7382) INFO
  10-19 17:59:37 [kv_cache_utils.py:2320] GPU KV cache size: 844,969 tokens` — the same boot
  2026-10-23 names, still not the one 2026-10-15 divides by, and it predates this window by six
  days. The witness holds no boot later than it and the day's own extract shows no restart, so
  2026-10-25 was served start to finish by the 10-19 engine, and the pin is recorded so
  `_gap_events` runs for this day at all instead of raising. Nothing here asks for anything: this
  event joins the five-extract evidence set rather than an ask — the escalation is
  **DROPPED, not owed**: **Alan ruled by hand on 2026-10-12**, on #2250, that the vLLM#57032
  comment is not to be posted, and no counted day re-opens it.
- **The twelfth tracked day: 2026-10-29 00:00 → 2026-10-30 00:00 UTC.** Committed as
  `tests/fixtures/vllm_prefix_miss_2026-10-29.json` by #3691, byte-identical to the copy the
  standing daily job wrote on 2026-10-30. It is the inverse of every other day in this list:
  the day that fired trigger (i) **alone**, with (b), (c) and (d) all holding. **(a) does not
  hold** — 1 of 3 chat turns carrying a miss, 102,858 re-prefilled tokens on that one turn
  (`chat_turns_with_misses` / `by_kind["chat"]`, the turn row `2026-10-29T17:54:01`).
  **(b) the budget holds**: 63 misses and 7,076,768 tokens against §6.1's per-day budget of
  97 misses and 10.3M tokens — 0.65x and 0.69x. **(c) holds**: KV p50 **0.163** over 4,552
  status lines (p90 0.363, max 0.834) against the 0.60 admission gate. **(d) holds**: 1,660
  windows of two requests ran at the bar's fleet shape, 2 under it, both cold admissions and
  0 not cold, the slowest 8.8 tok/s. The sample count is `derive`'s own in-window figure and
  not the extract's stored list length, which carries an hour of lookback and one trailing
  interval on top of the day: the two are not the same quantity, and #3695 owns the family's
  having mixed them up. What earns the day a paragraph rather than a silence is the shape of
  (b): it is comfortably *under* budget, so the over-budget noise that swamps a chat miss on
  the days that fire (ii) is absent here, and the chat miss is the single thing that failed.
  The escalation this day was filed to decide does not arise. §10's condition for an upstream
  filing is a chat-turn miss with **neither** free-pool churn **nor** a gate-level KV
  explanation, and this one has the churn half: the window holds no engine boot, so `derive`
  reports `misses_gap_churned_free_pool: None` (`pool_tokens: []`) — and on the pool the day
  actually ran on, 844,969 tokens, its one chat miss churned. That miss ran a gap of 181.0 s
  across 19 engine status lines to a peak of **0.535**, which is *under* the gate, so the
  gate-level arm is unavailable for it too, while **502,766** tokens were computed inside the
  gap against **392,911** free blocks at that peak. Its gap ends `2026-10-29T17:52:43.8Z`, a
  different row from the turn named under (a) and cited as one: the turn row is where (a)'s
  number comes from, and the gap figures come from the `misses` row. The same walk splits the
  day's 70 gap-joined misses 31 churned / 39 not, and 8 of those 70 sat with a gap peak at or
  over the gate — none of those eight belongs to a chat turn. The pool is the size the
  rotation says the day ran on: `(EngineCore pid=5968) INFO 10-26 14:58:24
  [kv_cache_utils.py:2320] GPU KV cache size: 844,969 tokens`, engine-local, two days and two
  hours before the window, with every boot line from 10-19 to 11-01 reading the same except
  two brief 484,612 dips — 359 s from 10-29 23:12:47 to 23:18:46, and 302 s from 10-30
  04:26:06 to 04:31:08, both engine-local, which are 06:12 and 11:26 UTC on 10-30 and so
  outside this UTC day. Because the window has no boot of its own,
  `tests/test_vllm_doc_claims.py` carries the figure in `NO_BOOT_POOL` beside 2026-10-15's,
  2026-10-23's and 2026-10-25's, with that line quoted into the test file rather than cited to
  a rotation that stops being readable. 2026-10-29 joins nothing: it is not a counted day, so
  the five-extract evidence set the accepted-loss ruling is read against — 2026-09-27,
  2026-09-29, 2026-10-01, 2026-10-15 and 2026-10-25 — is exactly the set it was before this
  paragraph, and `test_the_twelfth_day_is_not_a_counted_day_and_moves_no_evidence_set`
  re-counts it from the fixtures instead of trusting this sentence. What the day does settle
  is the shape itself — trigger (i) can fire on a day whose other three criteria hold, and
  when it does the miss is explained by the mechanism §10 already names rather than escalated,
  exactly as 2026-09-28's was. This page asserts no upstream filing, comment or ask for it,
  and none is owed: #2250 dropped the vLLM#57032 comment on 2026-10-12 and ruled that a
  further counted day does not re-open it.

- **2026-10-28 clears all four acceptance-bar criteria on ONE chat turn, which is why
  it sat under a ruling rather than landing as a headline.** Derived by
  `scripts.vllm_prefix_miss_window.derive` over the extract committed as
  `tests/fixtures/vllm_prefix_miss_2026-10-28.json`, byte-identical to the standing
  daily job's copy, at the gate `config.yaml` carries (0.60): 0 of the day's 1 chat
  turn carries a prefix miss, so (a) holds over a population thinner than
  2026-10-23's 3 and thinner than the 4 whose chat count this section called a
  handful in refusing 2026-09-23; 6 misses and 624,225 re-prefilled tokens against
  §6.1's per-day 97 and 10.3M, which is 6.2% of the misses and 6.1% of the tokens, so
  (b) holds with 93.9% of the token budget left; KV p50 0.121, so (c) holds with
  room; and (d) was **never asked of this day**: the slowest of its 636 two-request
  windows is 41.3 tok/s against the bar's 15 tok/s, so no window reaches the bar and
  (d) is UNEXERCISED — the 0 `derive` reports under it is a population with nothing in
  it, not a day that withstood the stall test. The day is 267 turns, 267 measured, 2 turns carrying the
  6 misses, and its pool is pinned rather than measured: `derive` reports no measured
  pool for the window at all, and the **844,969** the free-pool arithmetic divides by
  comes from the pinned provenance beside `NO_BOOT_POOL`, whose quoted boot line
  served this day from before the window opened. What this bullet is: owed-check's
  `owed_settled` ruling on #3693 of 2026-11-07 ruled this day **DISPLACE**, lifting the
  deferral that had kept it out of the section, and the diff that lands it empties
  `_UNRULED_CLEARING_DAYS` in the same commit so the ruling cannot be half-landed.
  What it is not: a second newest-day claim. #3693's own entry-1 ruling is why a
  single chat turn does not un-clear the day — the bar's only population requirement
  is non-zero chat, and inventing a larger floor now would fit a bar to its own
  measurement — and the page states this day's thin load beside that, not instead of
  it. Clearing the bar is a measurement, not a ruling, and this day settles nothing by
  itself: the four marks made against 2026-09-25 are unmoved, and `derive` gives 0
  chat turns with a miss, so the accepted-loss filing condition has nothing to fire on
  here.

- **2026-11-10 cleared all four acceptance-bar criteria as counted through 2026-11-10,
  and held the page's headline until 2026-11-11 displaced it.** Derived by
  `scripts.vllm_prefix_miss_window.derive`
  over the extract committed as `tests/fixtures/vllm_prefix_miss_2026-11-10.json`,
  byte-identical to the standing daily job's copy, at the gate `config.yaml` carries
  (0.60): 0 of the day's 10 chat turns carries a prefix miss, and 10 was then the
  thickest chat population of any day this section counts the bar on except
  2026-09-25's 23 — thicker than 2026-10-09's 9 and 2026-10-23's 3 — until
  2026-11-11's 20 passed it, so (a) held over a population a person can point at
  rather than over zero of zero. 15 misses and
  1,794,137 re-prefilled tokens against §6.1's per-day 97 and 10.3M, which is 15.5% of
  the misses and 17.4% of the tokens, so (b) holds with 82.6% of the token budget
  left, and this page calls that a quiet day that clears rather than a busy one: the
  thinness is the load — 63 turns against 2026-10-23's 496 and 2026-10-09's 406 — and
  not the chat population. KV p50 0.251, so (c) holds with room, over 2,193 in-window
  engine status lines (`derive`'s in-window count, not the 2,374 rows the extract
  stores, which carry an hour of lookback before the window opens). And 1 of 1,364
  two-request windows runs under the bar's 15 tok/s — at 0.0 tok/s, which `derive`
  classifies as a cold engine still loading the model in flight and not as a cold
  prefill, excluded as a cold admission, **0 counted against** — so (d) holds on the
  ruled exclusion AND was exercised: the bar was touched once, which is more than a
  zero with nothing under it can claim. The day is 63 turns, 63 measured, 7 turns
  carrying the 15 misses, worst turn 504,514 re-prefilled tokens. Its pool is
  **measured, not pinned**: one `GPU KV cache size:` line falls inside the window at
  **844,969** tokens — the size 2026-10-09 measured inside its own window and the size
  pinned beside `NO_BOOT_POOL` for every day whose window booted nothing — so the free-pool
  arithmetic divides by a reading: 9 of the day's 15 gap-joined misses churned the
  free pool and 5 ran with a gap peak at or over the gate. Which build served the day
  is not a figure the extract can produce, so this page names none. What this day does
  not do is replace anything: 2026-09-25 stays the counted reading the four criteria
  are marked against, and the filing-condition evidence set is unmoved — `derive` gives
  0 chat turns with a miss, so no event on 2026-11-10 meets the accepted-loss filing
  condition and the paragraphs above still count four days. Clearing the bar is a
  measurement, not a ruling, and this day settles nothing by itself: owed-check still
  owes the flip its ≥7 days of real ticks clearing both numbers and the
  `autocode.status_pipeline` / `close_on_settle` handover decision carried from #3089,
  and a better day moves none of the four marks made against 2026-09-25.

- **2026-11-11 cleared all four acceptance-bar criteria as counted through 2026-11-11,
  and held the page's headline until 2026-11-18 displaced it.** Derived by
  `scripts.vllm_prefix_miss_window.derive`
  over the extract committed as `tests/fixtures/vllm_prefix_miss_2026-11-11.json`,
  byte-identical to the standing daily job's copy, at the gate `config.yaml` carries
  (0.60): 0 of the day's 20 chat turns carries a prefix miss, and 20 is the thickest
  chat population of any day this section counts the bar on except 2026-09-25's 23 —
  thicker than 2026-11-10's 10, 2026-10-09's 9 and 2026-10-23's 3 — so (a) holds over
  a population a person can point at rather than over zero of zero. 49 misses and
  5,943,417 re-prefilled tokens against §6.1's per-day 97 and 10.3M, which is 50.5% of
  the misses and 57.7% of the tokens, so (b) holds with 42.3% of the token budget left:
  the day carried more than three times the re-prefill load 2026-11-10's did and stayed
  inside the budget, which is what a day this size costs. KV p50 0.158, so (c) holds
  with room, over 4,682 in-window engine status lines (`derive`'s in-window count, not
  the 4,683 rows the extract stores, which carry an hour of lookback before the window
  opens). And 1 of 1,786 two-request windows runs under the bar's 15 tok/s — at 0.0
  tok/s, which `derive` classifies as a cold engine still loading the model in flight
  and not as a cold prefill, excluded as a cold admission, **0 counted against** — so
  (d) holds on the ruled exclusion AND was exercised: the bar was touched once, which
  is more than a zero with nothing under it can claim. The day is 314 turns, 314
  measured, 26 turns carrying the 49 misses, worst turn 795,454 re-prefilled tokens.
  Its pool is **measured, not pinned**, and the phrase cannot be read as **one**
  `GPU KV cache size:` line: measured inside the window and its lookback, the day holds
  boot lines at **three** distinct sizes — 813,381, 840,330 and **844,969** — the three
  §3's capacity table already carries, the
  smaller two being 14.0 and 14.5 GiB of `KV_CACHE_MEMORY_BYTES` either side of the
  2026-11-10 raise, and 844,969 the size every day from 2026-09-15 through that change
  measured and the one pinned beside `NO_BOOT_POOL` for a day whose window booted
  nothing. `derive` divides the free-pool arithmetic by the **largest** of them, which
  makes the churn figure a **lower bound**: 15 of the day's 54 gap-joined misses
  churned the free pool and 15 ran with a gap peak at or over the gate. Which build
  served the day is not a figure the extract can produce, so this page names none. What
  this day does not do is replace anything: 2026-09-25 stays the counted reading the
  four criteria are marked against, and the filing-condition evidence set is unmoved —
  `derive` gives 0 chat turns with a miss, so no event on 2026-11-11 meets the
  accepted-loss filing condition and the paragraphs above still count four days. Nor did
  it reach the re-open trigger: 49 misses and 5,943,417 tokens are inside §6.1's per-day
  97 and 10.3M, so trigger (ii) did not fire either. Clearing the bar is a measurement,
  not a ruling, and this day settles nothing by itself: owed-check still owes the flip
  its ≥7 days of real ticks clearing both numbers and the `autocode.status_pipeline` /
  `close_on_settle` handover decision carried from #3089, and a better day moves none of
  the four marks made against 2026-09-25.

- **2026-11-18 cleared all four acceptance-bar criteria as counted through 2026-11-18,
  and held the page's headline until 2026-11-26 displaced it.** Derived by
  `scripts.vllm_prefix_miss_window.derive`
  over the extract committed as `tests/fixtures/vllm_prefix_miss_2026-11-18.json`,
  byte-identical to the standing daily job's copy, at the gate `config.yaml` carries
  (0.60): 0 of the day's 3 chat turns carries a prefix miss, so (a) holds over a
  population a person can point at rather than over zero of zero. Whether three chat
  turns is enough to take this page's headline is a question §10 has already answered:
  #3693's 2026-11-07 ruling put on this page a day that cleared the bar on ONE chat
  turn, and the bar's only population requirement is non-zero chat, so 3 sits above
  that floor and inventing a larger one now would fit the bar to its own measurement.
  What is new about this day is volume rather than chat: 31 turns against
  2026-11-10's 63 and 2026-11-11's 314, the lightest day this section counts the bar
  on. 7 misses and 785,738 re-prefilled tokens against §6.1's per-day 97 and 10.3M,
  which is 7.2% of the misses and 7.6% of the tokens, so (b) holds with 92.4% of the
  token budget left; `derive`'s `by_kind` puts all 7 misses and all 785,738 tokens in
  `autocode`, so none of the re-prefill this day spent belonged to the chat population
  (a) is marked on. KV p50 0.140, so (c) holds with room, over 528 in-window engine
  status lines (`derive`'s in-window count, not the 814 rows the extract stores, which
  carry an hour of lookback before the window opens). And **0 of 145 two-request
  windows** run under the bar's 15 tok/s — the slowest of the 145 is 38.0 tok/s — so
  (d) is **UNEXERCISED**: `derive` reports 0 windows under the bar and 0 counted
  against it on a population with nothing in it, which is a zero under a bar nothing
  reached and cannot be read as a day tested against the stall threshold and found
  clean. The day is 31 turns, 31 measured, 4 turns carrying the 7 misses, worst turn
  293,199 re-prefilled tokens. This bullet states **no pool, free-block or churn
  figure at all**: the extract ships `pool_tokens` empty because no engine booted
  inside the window or its lookback, so `derive` has no measured pool and nothing to
  divide by, and the free-pool arithmetic the neighbouring bullets quote is unspeakable
  for this day rather than borrowed from a boot line this section has not pinned.
  Which build served the day is not a figure the extract can produce, so this page
  names none. What this day does not do is replace anything: 2026-09-25 stays the
  counted reading the four criteria are marked against, and the filing-condition
  evidence set is unmoved — `derive` gives 0 chat turns with a miss, so no event on
  2026-11-18 meets the accepted-loss filing condition and the paragraphs above still
  count four days. Nor did it reach the re-open trigger: 7 misses and 785,738 tokens
  sit inside §6.1's per-day 97 and 10.3M and `derive`'s `misses_gap_over_gate` is 0, so
  neither trigger (i) nor trigger (ii) fired. Clearing the bar is a measurement, not a
  ruling, and this day settles nothing by itself: owed-check still owes the flip its
  ≥7 days of real ticks clearing both numbers and the `autocode.status_pipeline` /
  `close_on_settle` handover decision carried from #3089, and a better day moves none
  of the four marks made against 2026-09-25.

- **2026-11-26 cleared all four acceptance-bar criteria as counted through 2026-11-26, held the
  page's headline until 2026-12-02 displaced it.** Derived by `scripts.vllm_prefix_miss_window.derive`
  over the extract committed as `tests/fixtures/vllm_prefix_miss_2026-11-26.json`,
  byte-identical to the standing daily job's copy and re-produced from the same service
  logs by the same invocation, at the gate `config.yaml` carries (0.60): 0 of the day's 7
  chat turns carries a prefix miss, so (a) holds over a population a person can point at
  rather than over zero of zero. What is new about this day is volume: 374 turns was the
  highest turn count for a day this section counts the bar on anywhere between 2026-10-23's 496
  and 2026-12-08's 421, and 343 more than the 31 that 2026-11-18 counted when it took the
  headline. Its headroom is thinner
  than the recent clearing bullets were: 68 misses and 7,435,846 re-prefilled tokens
  against §6.1's per-day 97 and 10.3M, which is 70.1% of the misses and 72.2% of the
  tokens, so (b) holds with 27.8% of the token budget left — against 2026-11-18's 92.4%,
  2026-11-10's 82.6% and 2026-11-11's 42.3%, though still thicker than 2026-10-09's 1.7%
  and 2026-10-23's 17.6%. This is a busy day that cleared, not a quiet one. `by_kind` puts
  63 of the 68 misses and 6,809,316 of the 7,435,846 tokens in `autocode`, `autonomy` at 4
  and 511,414, and `youtubediges` at 1 and 115,116 — the key the extract's own turn rows
  carry for that kind — and ships no `chat` key at all, which is (a) from the other side:
  none of the re-prefill this day spent belonged to the chat population (a) is marked on.
  KV p50 0.143, so (c) holds with room, over 5,639 in-window engine status lines
  (`derive`'s in-window count, not the 5,779 rows the extract stores, which carry the
  3,600 s lookback before the window opens and one trailing interval). And **9 of 1,647
  two-request windows** run under the bar's 15 tok/s — 3 excluded as a cold engine still
  loading the model in flight and 6 as a cold chunked prefill climbing across the line, so
  `derive`'s `two_request_under_stall_not_cold` reports **0 counted against** — and (d)
  holds on those ruled exclusions AND **was exercised**: nine windows really reached the
  threshold and were adjudicated against it, which is the shape 2026-11-11's bullet had
  and is not the empty-population zero the day this one displaced reports. The day is 374
  turns, 374 measured, 35 turns carrying the 68 misses, worst turn 636,038 re-prefilled
  tokens. This bullet states **no pool, free-block or churn figure at all**: the extract
  ships `pool_tokens` empty because no engine booted inside the window or its lookback, so
  `derive` has no measured pool and nothing to divide by, and the free-pool arithmetic the
  neighbouring bullets quote is unspeakable for this day rather than borrowed from a boot
  line this section has not pinned. Which build served the day is not a figure the extract
  can produce, so this page names none. What this day does not do is replace anything:
  2026-09-25 stays the counted reading the four criteria are marked against, and the
  filing-condition evidence set is unmoved — `derive` gives 0 chat turns with a miss, so no
  event on 2026-11-26 meets the accepted-loss filing condition and the paragraphs above
  still count four days. Nor did it reach either re-open trigger: 68 misses and 7,435,846
  tokens sit inside §6.1's per-day 97 and 10.3M, so trigger (ii) did not fire, and trigger
  (i) is not called at all, because it is called on a chat turn carrying a miss and (a)
  counts 0 of 7 — the day's 4 gap-joined misses at or over the gate are not chat turns.
  Clearing the bar is a measurement, not a ruling, and this day settles nothing by itself:
  owed-check still owes the flip its ≥7 days of real ticks clearing both numbers and the
  `autocode.status_pipeline` / `close_on_settle` handover decision carried from #3089, and
  a better day moves none of the four marks made against 2026-09-25.

- **2026-12-02 cleared all four acceptance-bar criteria as counted through 2026-12-02, held the
  page's headline until 2026-12-05 displaced it.** Derived by `scripts.vllm_prefix_miss_window.derive` over the
  extract committed as `tests/fixtures/vllm_prefix_miss_2026-12-02.json`, byte-identical to the
  standing daily job's copy and re-produced from the same service logs by the same invocation, at
  the gate `config.yaml` carries (0.60): 0 of the day's 4 chat turns carries a prefix miss, so (a)
  holds over a population a person can point at rather than over zero of zero. Whether four chat
  turns is enough to take this page's headline is a question this section has already answered:
  #3693's 2026-11-07 ruling put on this page a day that cleared the bar on ONE chat turn, the
  bar's only population requirement is non-zero chat, and 4 sits above that floor. What this day
  does not do is win on volume: 300 turns is 74 fewer than the 374 that 2026-11-26 counted when it
  held the headline, and the family's turn-count leader is still 2026-10-23's 496, so this
  section makes no volume claim for this day at all. Its margin is the story: 82 misses and
  9,617,472 re-prefilled tokens against §6.1's per-day 97 and 10.3M is 84.5% of the misses and
  93.4% of the tokens, so (b) holds with 6.6% of the token budget left — thinner than
  2026-11-26's 27.8%, 2026-11-18's 92.4%, 2026-11-10's 82.6%, 2026-11-11's 42.3% and
  2026-10-23's 17.6%, and thicker only than 2026-10-09's 1.7%. A busy day that cleared on a nearly
  spent budget, not a quiet one. `by_kind` puts 80 of the 82 misses and 9,406,807 of the 9,617,472
  tokens in `autocode`, `autonomy` at 2 and 210,665, and ships no `chat` key at all, which is (a)
  from the other side: none of the re-prefill this day spent belonged to the chat population (a) is
  marked on. KV p50 0.152, so (c) holds with room, over 4,827 in-window engine status lines
  (`derive`'s in-window count, not the 4,979 rows the extract stores, which carry the 3,600 s
  lookback before the window opens plus one trailing interval). And **4 of 1,488 two-request
  windows** run under the bar's 15 tok/s — 2 excluded as a cold engine still loading the model in
  flight and 2 as a cold chunked prefill climbing across the line, so `derive`'s
  `two_request_under_stall_not_cold` reports **0 counted against** — and (d) holds on those ruled
  exclusions AND **was exercised**: four windows really reached the threshold and were adjudicated
  against it, which is the shape 2026-11-26's bullet had and is not the empty-population zero
  2026-11-18's reports. The day is 300 turns, 300 measured, 31 turns carrying the 82 misses, worst
  turn 968,230 re-prefilled tokens. This bullet states **no pool, free-block or churn figure at
  all**: the extract ships `pool_tokens` empty because the engine log carries no boot line inside
  the window or its lookback, so `derive` has no measured pool and nothing to divide by, and the
  free-pool arithmetic the neighbouring bullets quote is unspeakable for this day rather than
  borrowed from a boot line this section has not pinned. Which build served the day is not a figure
  the extract can produce, so this page names none. What this day does not do is replace anything:
  2026-09-25 stays the counted reading the four criteria are marked against, and the
  filing-condition evidence set is unmoved — `derive` gives 0 chat turns with a miss, so no event on
  2026-12-02 meets the accepted-loss filing condition and the paragraphs above still count four
  days. Nor did it reach either re-open trigger: 82 misses and 9,617,472 tokens sit inside §6.1's
  per-day 97 and 10.3M, so trigger (ii) did not fire, and trigger (i) is not called at all, because
  it is called on a chat turn carrying a miss and the day's 4 gap-joined misses at or over the gate
  are not chat turns. Clearing the bar is a measurement, not a ruling, and this day settles nothing
  by itself: owed-check still owes the flip its ≥7 days of real ticks clearing both numbers and the
  `autocode.status_pipeline` / `close_on_settle` handover decision carried from #3089, and a better
  day moves none of the four marks made against 2026-09-25.

- **2026-12-01 is counted here as a day that does NOT clear the acceptance bar, and until
  2026-12-10 it was the only tracked day whose sole failing criterion was (d).** Derived by
  `scripts.vllm_prefix_miss_window.derive` over the extract committed as
  `tests/fixtures/vllm_prefix_miss_2026-12-01.json`, byte-identical to the standing daily job's
  copy and re-produced from the same service logs by the same invocation, at the gate
  `config.yaml` carries (0.60). **(a) holds**: 0 of the day's 2 chat turns carries a prefix miss,
  and `by_kind` ships no `chat` key at all — `autocode`'s 31 misses and 3,254,114 tokens,
  `review` 1 and 100,341, `autonomy` 1 and 81,668, `owedcheck` 1 and 60,363 — so none of the
  re-prefill this day spent belonged to the population (a) is marked on. **(b) holds**: 34 misses
  and 3,496,486 re-prefilled tokens against §6.1's per-day 97 and 10.3M is 35.1% of the misses and
  33.9% of the tokens, so (b) holds with 66.1% of the token budget left. **(c) holds**: KV p50
  0.140 against the 0.60 admission gate, over 5,291 in-window engine status lines — `derive`'s own
  recount, not the 5,405 rows the extract stores, which carry the 3,600 s lookback before the
  window opens plus one trailing interval. **(d) FAILS**: 4 of 1,620 two-request windows ran under
  the bar's 15 tok/s, and `derive` rules 3 of them cold admissions — 0 as a cold engine still
  loading the model in flight, 3 as a cold chunked prefill climbing across the line — which leaves
  `two_request_under_stall_not_cold` at 1 counted against. One window that came in under the bar
  without a cold engine behind it is exactly what (d) exists to catch, so this day does not clear
  the bar: it is counted, and it is counted as a failure. What earns it a paragraph is the shape —
  over the committed family of extracts three days now have (d) as their sole failing criterion,
  this one, 2026-12-10 and 2026-12-18: every other day the family carries either clears, or fails
  (a) or (b) or both, and none of
  them fails (d) at all. `tests/test_vllm_doc_claims.py` re-derives that ranking per criterion
  from the committed bytes and checks its own helper against `_clears_all_four` on every day in
  the family, so the sentence above cannot outlive a fixture that contradicts it. The claim is
  scoped to the committed family on purpose: the standing job's own extract directory holds other
  days with a non-cold window under the bar, and this page says nothing about them. 2026-12-01
  joins no evidence set — `derive` gives 0 chat turns with a miss, so no event on it meets the
  accepted-loss filing condition — and it clears nothing, so `_NEWEST_CLEARING_DAY`,
  `_COUNTED_THROUGH` and the pinned clearing list do not move for it. This bullet sits below that
  headline although the day it counts pre-dates it, because the page's last claim stays the newest
  clearing day's. The window holds no engine boot line, so `derive` has no measured pool and this
  bullet states no pool, free-block or churn figure at all; it states no turn-count figure either,
  because none of the four criteria turns on the day's volume.

- **2026-12-05 cleared all four acceptance-bar criteria as counted through 2026-12-05, held the
  page's headline until 2026-12-08 displaced it.** Derived by `scripts.vllm_prefix_miss_window.derive` over the
  extract committed as `tests/fixtures/vllm_prefix_miss_2026-12-05.json`, byte-identical to the
  standing daily job's copy and re-produced from the same service logs by the same invocation, at
  the gate `config.yaml` carries (0.60): **0 of the day's 1 chat turn carries a prefix miss**, so
  (a) holds over the chat population this page has already ruled admissible rather than over zero
  of zero. Whether ONE chat turn is enough to take this page's headline is a question this section
  has already answered — #3693's 2026-11-07 ruling put on this page a day that cleared the bar on
  ONE chat turn, the bar's only population requirement is non-zero chat — and this day sits exactly
  on that floor, which is why the sentence names the floor instead of claiming a population a
  person can point at beyond it, and why it states no chat-population superlative: the day
  #3693 ruled in cleared on the same ONE chat turn and stays the thinnest by date order, so this
  day ties that floor rather than breaking it. What this day does not do is win on volume: 367 turns is 7 fewer
  than the 374 that 2026-11-26 counted when it held the headline, and the family's turn-count
  leader is still 2026-10-23's 496, so this section makes no volume claim for this day at all. Its
  margin is the middle of the family's range: 35 misses and 3,787,419 re-prefilled tokens against
  §6.1's per-day 97 and 10.3M is 36.1% of the misses and 36.8% of the tokens, so (b) holds with
  63.2% of the token budget left — thinner than 2026-11-18's 92.4% and
  2026-11-10's 82.6%, and thicker than 2026-11-11's 42.3%, 2026-11-26's 27.8%, 2026-10-23's 17.6%,
  2026-12-02's 6.6% and 2026-10-09's 1.7%. `by_kind` puts 32 of the 35 misses and 3,526,799 of the
  3,787,419 tokens in `autocode`, `review` at 2 and 153,006, `owedcheck` at 1 and 107,614, and
  ships no `chat` key at all, which is (a) from the re-prefill side: none of the tokens this day
  re-prefilled belonged to the population (a) marks. 367 turns, 367 measured, 23 turns carrying the
  35 misses, worst turn 552,370 re-prefilled tokens, `median_turn_misses` 1 — the §5/§6.1 reading,
  not §8's. (c): KV p50 0.143 < the 0.60 gate, p90 0.298 and max 0.895 over 5,350 in-window engine
  status lines, which is `derive`'s own recount and not the 5,497 rows the extract stores — that
  window opens with 3,600 s of lookback and closes with one trailing interval, so the 147-row
  difference is those rows doing their job and not a loss, which is why the two counts stay
  visibly unequal here. (d): **1 of 1,248 two-request windows ran under the bar's 15 tok/s**, and
  `derive` rules it a cold admission — 0 excluded as a cold engine still loading the model in
  flight, 1 as a cold chunked prefill climbing across the line, and `two_request_under_stall_not_cold`
  reports 0 counted against — so (d) holds and was exercised: a real line reached the threshold and
  was adjudicated against it, which is the shape 2026-12-02's and 2026-11-26's bullets had and not
  a count taken over a population that never arrived at the bar. The exercise is thin and the page
  says so rather than smoothing it: one window, and `two_request_tok_s_min` 0.0, so that line
  computed nothing inside its own 10 seconds and was attributed by the contiguous KV-usage-rise arm
  of `two_request_throughput` (`scripts/vllm_prefix_miss_window.py:253`) — §6.1's chunked-prefill
  signature, and not the boot line that arm also excludes. `derive` publishes the count and the
  ruling, never which window, so this bullet names no timestamp and no throughput figure for it.
  All 35 misses have a gap (`misses_with_gap` 35, `gap_s_p50` 242.6 s), and the day's 7 gap-joined
  misses at or over the gate are not chat turns: `misses_gap_over_gate` counts events on the
  autocode, review and owedcheck paths, while trigger (i) is called on a chat turn carrying a miss
  and (a) counts 0 of 1, so trigger (i) is not called at all; `misses_gap_over_90` is 0. Trigger
  (ii) is measured over §6.1's per-day figures, and 35 misses and 3,787,419 tokens sit inside
  §6.1's per-day budget, so trigger (ii) did not fire either. The window holds no engine boot line, so this day has no
  measured pool, and this bullet states no pool, free-block or churn figure at all: `derive` returns a null `misses_gap_churned_free_pool` because
  there is no denominator to divide by, so the absence has a reason the page can name. A pool number
  for 2026-12-05 could only be invented or carried in from a restart this section has not pinned,
  and the silence here is stated as a silence rather than borrowed from a boot line this section has
  not pinned — and it names no
  build, because the committed extract cannot produce one. So 2026-12-05 is a new data point, not a
  ruling: it settles nothing about the escalation, 2026-09-25 stays the counted reading the four
  marks are made against, and the filing-condition evidence set is unmoved — the paragraphs above
  still count four days. The day this bullet displaces took the headline in #4793 and held it until
  2026-12-05 displaced it, and its own bullet stays on this page as that history.

- **2026-12-08 cleared all four acceptance-bar criteria as counted through 2026-12-10, and held the page's headline until 2026-12-11 displaced it.** Derived by `scripts.vllm_prefix_miss_window.derive` over the
  extract committed as `tests/fixtures/vllm_prefix_miss_2026-12-08.json`, byte-identical to the
  standing daily job's copy and re-produced from the same service logs by the same invocation, at
  the gate `config.yaml` carries (0.60): **0 of the day's 13 chat turns carries a prefix miss**, so
  (a) holds over a population a person can point at rather than over zero of zero. That standing is
  a derived figure, not an assertion: re-ranking every tracked clearing extract at this one gate
  puts this day's 13 chat turns 3rd of the fifteen clearing days that sweep finds, behind
  2026-09-25's 23 and 2026-11-11's 20, and the fattest any clearing day has carried since
  2026-11-11. What this day does not do is win on volume: its 421 turns are 75 short of
  2026-10-23's 496, which has led the family since the count began, so this section makes no volume
  claim for this day at all. Its margin is the middle of the family's range: 38 misses and
  3,987,359 re-prefilled tokens against §6.1's per-day 97 and 10.3M is 39.2% of the misses and
  38.7% of the tokens, so (b) holds with 61.3% of the token budget left — thinner than
  2026-12-05's 63.2% and 2026-11-18's 92.4%, thicker than 2026-11-11's 42.3%, 2026-11-26's 27.8%,
  2026-12-02's 6.6% and 2026-10-09's 1.7%. `by_kind` puts 31 of the 38 misses and 3,445,347 of the
  3,987,359 tokens in `autocode`, `review` at 5 and 385,170, `owedcheck` at 1 and 54,513,
  `youtubediges` — the key as the extract ships it, truncated at its own twelfth character —
  at 1 and 102,329, and ships no `chat` key at all, which is (a) from the re-prefill side: none of
  the tokens this day re-prefilled belonged to the population (a) marks. 421 turns, 421 measured,
  27 turns carrying the 38 misses, worst turn 604,075 re-prefilled tokens, `median_turn_misses` 1
  — the §5/§6.1 reading, not §8's. (c): KV p50 0.146 < the 0.60 gate, p90 0.313 and max
  0.751 over 5,479 in-window engine status lines, which is `derive`'s own recount and not the 5,610
  rows the extract stores — that window opens with 3,600 s of lookback and closes with one
  trailing interval, so the 131-row difference is those rows doing their job and not a loss, which
  is why the two counts stay visibly unequal here. (d): **5 of 1,468 two-request windows ran under
  the bar's 15 tok/s**, and `derive` rules all five cold admissions — 1 excluded as a cold engine
  still loading the model in flight, 4 as a cold chunked prefill climbing across the line, and
  `two_request_under_stall_not_cold` reports 0 counted against — so (d) holds and was exercised:
  five real lines reached the threshold and were adjudicated against it, four more than the
  displaced day's one, which is the shape 2026-12-02's and 2026-11-26's bullets had and not a count
  taken over a population that never arrived at the bar. `two_request_tok_s_min` is 0.0, so the
  slowest of those lines computed nothing inside its own 10 seconds and was attributed by the
  contiguous KV-usage-rise arm of `two_request_throughput`
  (`scripts/vllm_prefix_miss_window.py:253`) — §6.1's chunked-prefill signature, and not the boot
  line that arm also excludes. `derive` publishes the count and the ruling, never which window, so
  this bullet names no timestamp and no throughput figure for them. All 38 misses have a gap
  (`misses_with_gap` 38, `gap_s_p50` 300.8 s), and the day's 1 gap-joined miss at or over the gate
  is not a chat turn: `misses_gap_over_gate` counts events on the autocode, review, owedcheck and
  youtubediges paths, while trigger (i) is called on a chat turn carrying a miss and (a) counts 0 of
  13, so trigger (i) is not called at all; `misses_gap_over_90` is 0. Trigger (ii) is measured over
  §6.1's per-day figures, and 38 misses and 3,987,359 tokens sit inside §6.1's per-day budget, so
  trigger (ii) did not fire either. The window holds no engine boot line, so this day has no
  measured pool, and this bullet states no pool, free-block or churn figure at all: `derive` returns
  a null `misses_gap_churned_free_pool` because there is no denominator to divide by, so the absence
  has a reason the page can name. A pool number for 2026-12-08 could only be invented or carried in
  from a restart this section has not pinned, and the silence here is stated as a silence rather
  than borrowed from a boot line this section has not pinned — and it names no build, because the
  committed extract cannot produce one. So 2026-12-08 is a new data point, not a ruling: it settles
  nothing about the escalation, 2026-09-25 stays the counted reading the four marks are made
  against, and the filing-condition evidence set is unmoved — the paragraphs above still count four
  days. The day this bullet displaces cleared all four as counted through 2026-12-05, took the
  headline in #4902 and held it until 2026-12-08 displaced it, and its own bullet stays on this page
  as that history. And this day's own turn at the headline ended the same way: #5155 commits
  2026-12-11, the same sweep clears the bar on it, and 2026-12-11 now carries the page's headline
  as counted through 2026-12-11 — which is why this bullet reads as re-bound history and not as
  the page's newest-day claim, with every figure above left exactly as it was derived here.
- **2026-12-11 cleared all four acceptance-bar criteria as counted through 2026-12-11, and held the
  page's headline until 2026-12-15 displaced it.**
  #5155 lands the extract committed as `tests/fixtures/vllm_prefix_miss_2026-12-11.json`,
  byte-identical to the standing daily job's copy and re-produced from the same service logs by
  the same invocation inside its own automod round's worktree, and states its no-boot rotation
  facts in `tests/test_vllm_doc_claims.py` beside the sweep's denominator. This day is tracked,
  so it joins the family the §6.1 bar is measured against, and it was the day that took the
  page's headline from 2026-12-08, which held it as counted through 2026-12-10 and keeps its own
  bullet as that history — and 2026-12-15 below is now where this day's headline went. The move is the second half of the pair #4051 applied to 2026-11-10: this round
  lands the ruling that the §10 counting bound and the page's headline are moved together when a
  committed day clears every one of the acceptance-bar criteria, and the ruling's consequence — 12-11 named as the
  headline, the bound moved, 2026-12-08's heading re-bound to the bound it stood against, and
  the sweep's hold set emptied — is in the same commit as the ruling itself, because the tree
  offers no green state that lands one without the other. **Criterion (a): 0 of the day's 2 chat
  turns carries a miss**, the strongest reading the criterion has ever had on a counted day.
  That is a thin chat sample — 2 chat turns, where 2026-11-10 took the headline on 10 and
  2026-12-02 on 4, and the family's thinnest chat day cleared on ONE — and it is exactly the shape of sample #3693
  ruled countable on 2026-11-07, the ruling that sits in this section two bullets above this
  one: "the only population requirement for a day to be countable at all is a non-zero chat
  population, and one chat turn is non-zero." That ruling is not this round's to make — it is
  published, and it says a thin sample does not disqualify a day. What this round adds is that
  the same bar is no longer a bar a day can sit above on an empty sample: criterion (d) was
  exercised on this day, so a reader is not being asked to accept a headline on a day nothing
  was measured against. A day that clears four criteria on a chat sample thinner than the one it
  displaces (13 turns on 2026-12-08 against these 2) is still the editorial call owed-check
  reviews, and the re-derivation below is what that review reads. #5257 put that call the other way
  up: 2026-12-15 clears (a) on 5 chat turns against these 2, so the sample grew and the headline
  moved without the hesitation this paragraph records. **Criterion (b) holds inside
  §6.1's per-day budget: 31 misses and 3,714,804 re-prefilled tokens, which is 32.0% of the misses
  and 36.1% of the tokens against §6.1's per-day 97 and 10.3M, leaving 63.9% of the token budget
  unspent.** The 31 are not evenly spread: `by_kind` puts 26 of the 31 misses and 3,252,103 of the
  3,714,804 tokens in `autocode` — 84% of the misses and 87.5% of the re-prefilled tokens on one
  autonomous worker — with `archreview` at 2 misses over 245,629 tokens, `autonomy` at 2 over
  164,555 and `review` at 1 over 52,517, and the extract ships no `chat` key at all, which is
  criterion (a) seen from the token side. **Criterion (c): KV p50 0.143 < 0.60**, p90 0.316 and
  max 0.857 over 4,474 in-window engine status lines, which is `derive`'s own recount and not the
  4,547 rows the extract stores — that window opens with 3,600 s of lookback and closes with one
  trailing interval, so the 73-row difference is those rows doing their job and not a loss, which
  is why the two counts stay visibly unequal here. The day has no
  measured pool, and no pool / free-block or churn figure for it is stated here rather than
  borrowed from a boot line this section has not pinned. **Criterion (d): the stall bar was
  exercised this day — 1 of 1,111 two-request windows ran under the bar's 15 tok/s, and `derive`
  excludes it: 0
  excluded as a cold engine still loading the model in flight
  (`two_request_under_stall_cold_in_flight`) and 1 as a cold chunked prefill climbing across the
  line (`two_request_under_stall_cold_prefill`), which together are the whole
  `two_request_under_stall_cold_admission` arm of 1, so `two_request_under_stall_not_cold` reports 0 counted
  against, and `two_request_under_stall_not_cold` is 0 for the day.** `two_request_tok_s_min` is 0.0, so that one line computed nothing
  inside its own 10 seconds and was attributed by the contiguous KV-usage-rise arm of
  `two_request_throughput` (`scripts/vllm_prefix_miss_window.py:253`) — §6.1's chunked-prefill
  signature, and not the boot line that arm also excludes. `derive` publishes the count and the
  ruling, never which window, so this bullet names no timestamp and no throughput figure for it.
  The zero is therefore a ruling on a line that reached the bar, which is the difference between
  this day's (d) and 2026-11-18's — on that day nothing computed under the bar (its slowest
  two-request window was 38.0 tok/s of 145 windows) and the bullet could only record that the bar
  had not been arrived at. Here the bar was
  arrived at once and excluded once, at the same shape 2026-11-26's nine and 2026-12-08's five
  had, over a thinner population.
  `two_request_under_stall_not_cold` is the one arm that rules a window in. The day's shape from
  the same bytes: 337 turns, 337 measured, 19 turns carrying the 31 misses,
  `median_turn_misses` 1, worst turn 501,135 re-prefilled tokens — the §5/§6.1 reading, not §8's.
  **And this day's volume makes no volume claim for this day**: the sweep over the fifteen committed
  clearing days puts 337 turns 8th of the fifteen on total turns, behind 2026-10-23's 496 turns,
  2026-09-25's 443 turns, 2026-12-08's 421 turns, 2026-10-09's 406 turns, 2026-12-17's 384
  turns and 2026-11-26's 374 turns, and ahead of 2026-12-05's 367 turns; and 2 chat turns joint
  12th of the fifteen on chat turns with 2026-12-16's 2, behind 2026-12-08's 13 chat turns. The gap is the figure that makes the ranking carry something
  other than a count: 159 fewer total turns than 2026-12-05's 367 turns, and 11 fewer chat
  turns than 2026-12-08's 13 chat turns. Both ranks are the same arithmetic over the same
  committed family, not a claim about load, and the turn-count extremes this page spells out —
  2026-10-23's 496 turns and 2026-11-18's 31 — are other days' and are not claimed here.
  Clearing the bar on a tracked day **settles nothing** about the threshold or the flip: this
  entry is a reading of one day's bytes, **not a ruling**, and the filing-condition evidence set is
  unmoved — the paragraphs above still count four days, because `derive` gives 0 of this day's 2
  chat turns with a miss and the §6.1 triggers below are inside their budgets. **2026-09-25 stays the counted reading
  the four marks are made against** — 443 turns, 23 chat turns and 4 misses over 869,609 tokens. **No
  escalation is triggered on the day's own evidence**: trigger (i) (a chat turn carrying a miss)
  did not fire — 0 of the day's 2 chat turns has one, and the 2 gap-joined misses at or over the
  gate are not chat turns, so trigger (i) is not called; trigger (ii) did not fire (the §6.1 daily budget
  breached) — 31 misses and 3,714,804 tokens sit inside §6.1's per-day 97 and 10.3M; and trigger (iii)
  (KV p50 at or over the gate) did not fire — 0.143 against 0.60. So the filing conditions for a
  §10 entry — a tracked day that clears every one of the acceptance-bar criteria — are met, and this bullet is that
  entry. **What this entry does NOT claim, stated because the extract cannot carry it: this day
  has no measured pool, and the bullet states no pool, free-block or churn figure at all.**
  `pool_tokens` is empty — no engine boot line inside
  [2026-12-11T00:00Z, 2026-12-12T00:00Z) or in its 3,600 s lookback — so no pool, free-block or
  churn figure is speakable for it, and the counting bound and the page's headline moved here
  together — until #5257 moved both of them up to 2026-12-15, which is the history this bullet is
  left holding.

- **2026-12-15 cleared all four acceptance-bar criteria as counted through 2026-12-15 on 5 chat turns, and it held the page's headline until #5305 displaced it with 2026-12-17.**

  Derived by `scripts.vllm_prefix_miss_window.derive` over
  `tests/fixtures/vllm_prefix_miss_2026-12-15.json`, the committed copy of the extract the standing
  daily job wrote at 2026-12-16T13:30Z and that job's own file byte for byte: this commit puts
  `sha256sum`'s 64 hex digits and `wc -c`'s 117,500 bytes beside those two commands' own output on
  the job's copy, and `derive` re-reads these same bytes here rather than trusting this note's
  arithmetic. #5257's route, and the ruling #4686 records from #4955's owed entry: tape state
  decides only whether a day's re-derive arm passes or skips through `_rederive_covers_committed`,
  never whether the day lands, because a re-scan can reproduce a reading and still differ in sample
  rows (#4616 measured exactly that, with rc 0).
  **(a): 0 of the day's 5 chat turns carry a prefix miss** - `chat_turns_with_misses` 0 against
  `chat_turns` 5, so for the first time in a while the criterion is counted over a population a
  person can point at rather than the zero-of-zero the bar refuses to test. That is also the whole
  of the gap in this section's day list: #3693's published floor makes a day with no chat turns
  uncountable rather than clear, 2026-12-12, 2026-12-13 and 2026-12-14 each hold 0 chat turns, and
  so 2026-12-15 was the first countable day since 2026-12-11 and §10 had no bullet for the three in
  between. #3693's displacement ground is a non-zero chat population, and this day cleared it on 5
  chat turns against the 2 the day it displaced cleared on, so the editorial hesitation #5155 raised
  - that a day clearing the bar on a chat sample thinner than the one its predecessor cleared on is
  the call owed-check reviews - did not arise in that direction. It arises for the day that took
  this headline off this one: 2026-12-17 headlines on 3 chat turns against these 5, #3693's
  published floor is a non-zero population, and the page headlines it and leaves the
  thin-population ruling to owed-check rather than withholding the headline for it. The hold was
  empty when this day took the headline: `_UNRULED_CLEARING_DAYS` named no day.
  And this bullet made no volume claim for this day: the sweep over the fifteen committed
  clearing days puts 314 turns 10th of the fifteen on total turns, behind 2026-10-23's 496 turns,
  2026-09-25's 443, 2026-12-08's 421, 2026-10-09's 406, 2026-12-17's 384, 2026-11-26's 374,
  2026-12-05's 367, 2026-12-11's 337 and 2026-12-16's 318, level with 2026-11-11's 314; and 5
  chat turns 7th of the fifteen on chat turns, behind 2026-09-25's 23, 2026-11-11's 20,
  2026-12-08's 13, 2026-11-10's 10, 2026-10-09's 9 and 2026-11-26's 7, and ahead of the 4, the
  three days at 3 and the two days at 2 and 1 that sit below it. The gap is the
  figure that makes the ranking carry something other than a count: 182 fewer total turns than
  2026-10-23's 496 turns, and 18 fewer chat turns than 2026-09-25's 23 chat turns. Both ranks are
  the same arithmetic over the same committed family, not a claim about load.
  **(b): 20 misses and 2,313,966 re-prefilled tokens, against §6.1's per-day 97 and 10.3M - 20.6%
  of the misses and 22.5% of the tokens**, so **77.5% of the token budget is unspent**, a wider
  margin than any day §10 has headlined recently quotes - 2026-12-11's 63.9%, 2026-12-08's 61.3%,
  2026-12-07's 64.3%, 2026-12-05's 63.2%. `by_kind` puts 18 of the 20 misses and 2,072,849 of the
  2,313,966 tokens in `autocode` and 2 with 241,117 in `archreview`, and ships no `chat` key at all,
  which is (a) from the re-prefill side: none of the tokens this day re-prefilled belonged to the
  population (a) marks. The day's shape from the same bytes: 314 turns, 314 measured, 16 turns
  carrying the 20 misses - none of them a chat turn, which is (a) once more from the turn side - and
  `median_turn_misses` 1, **worst turn 283,806 re-prefilled tokens** - the §5/§6.1 reading, not §8's.
  **(c): KV p50 0.135 < the 0.60 gate, p90 0.301 and max 0.833 over 4,105 in-window engine status
  lines**, which is `derive`'s own recount and not the 4,217 rows the extract stores - that window
  opens with 3,600 s of lookback before it and closes with one trailing interval, so the two counts
  answer different questions and are never subtracted from each other: the pair #3691, #3692 and
  #3694 name is exactly this, and all three were filed false by that subtraction. p90 sits under the
  gate, so §7's queueing verdict is unremarkable on this population: 68 turns at 2 or more
  concurrent requests, max 3, and no turn at all at 4 or more.
  **(d) was exercised on this day rather than merely unarrived-at: 6 of 986 two-request windows are
  under the bar's 15 tok/s, and `derive` excludes every one of them - 0 excluded as a cold engine
  still loading the model in flight, and 6 as a cold chunked prefill climbing across the line, that
  second arm being `two_request_under_stall_cold_prefill`, which derive publishes and stdout does not
  print - so `two_request_under_stall_not_cold` reports 0 counted against and criterion (d) holds.**
  The distinction that matters here is the one #4256 drew for 2026-11-18, whose 0 counted against
  meant no window had reached the bar at all: on this day the bar was reached six times and each
  arrival was excluded, so (d) reads as at least it was exercised rather than as a threshold no
  window came near. The other arm this year's days have needed, `_not_cold_gap_veto`, is 0: this day
  has no contiguity-gap adjudication to re-read, which is why #5155's pair of veto-flagged lines on
  2026-12-10 has no counterpart here. Median combined throughput across the two-request population
  is 1,271.8 tok/s and `two_request_tok_s_min` is 0.0, so a window did reach zero - the shape
  2026-12-11 (1 of 1,111) and 2026-11-26 (9 of 1,647) had.
  **`derive` returns no `pool_tokens` for this window, so this bullet states no pool, free-block or
  churn figure at all and names no vLLM build** - a fact about where the engine's boot line sits
  relative to the window, not a missing number to be filled in from a neighbouring day. `derive`
  reports no measured pool for this window at all, and the sentence has to be read as a silence
  rather than as a measurement, because §10 has been wrong about which of the two it is before: see
  the 2026-12-08 and 2026-12-11 bullets for the same shape and the two commands that check it. What
  makes 2026-12-15 a new shape rather than a repeat is that the reason is different in kind. This
  day's window and its lookback straddle a log rotation at 2026-12-15 05:48:57/05:49:07 local, and
  the rotation that covers the lookback does print a boot line - but stamped 2026-12-14 09:12:16
  local, 5 h 48 min before the lookback opens, so it is out of range rather than absent; the log
  carrying this window's tail prints no boot line at all, and the engine whose pid first appears in
  it is the one that boot line belongs to. So no engine started inside the counted span,
  `misses_gap_churned_free_pool` reports null for want of a denominator, and the pool's absence here
  is stated as a silence rather than borrowed from a boot line this section has not pinned.

  What this bullet's headline claim no longer is: **2026-12-17 cleared on 3 chat turns and took the
  page's headline and the counting bound in #5305**, so everything above is re-bound history and
  keeps its own bound — these readings are counted through 2026-12-15, and the 2026-12-17 extract
  extends the committed family to 26 extracts over 15 clearing days. The thinner chat sample is
  the case this bullet's paragraph above named as owed-check's rather than the landing round's, and
  #5305 moved the headline anyway because the floor #3693 published in this section is a non-zero
  chat population and three is non-zero; the ruling is recorded as owed in the 2026-12-17 bullet.
  2026-12-16 lands in the same commit as a counted clearing day that takes no headline.
  What the day does not settle: it is not a ruling, and clearing the bar settles nothing. 2026-09-25 stays the counted reading, and these four marks are made against it. On the re-open triggers, two of them stay silent for opposite reasons and the bullet has to say which is which: trigger (ii) did not fire, because 20 misses and 2,313,966 tokens sit inside §6.1's per-day 97 and 10,300,000 that (b) just compared against, and trigger (i) is not called at all, because (i) is called on a chat turn carrying a miss and (a) counts 0 of them - so `misses_gap_over_gate` 1 is not a trigger claim either, and 1 gap-joined miss at or over the gate is not a chat turn, while `misses_gap_over_90` is 0. Trigger (iii) did not fire: p50 0.135 sits under the 0.60 gate the job runs at. Trigger (iv)'s criterion (d) moved nowhere, 0 lines counted against, as on the day this headline takes. And because `derive` finds no chat turn carrying a miss, the filing-condition evidence set is unmoved: the paragraphs above still count four days.

- **2026-12-17 is the newest day, as counted through 2026-12-18, on which all four
  acceptance-bar criteria hold.** The extract is
  `tests/fixtures/vllm_prefix_miss_2026-12-17.json`, the committed copy of the extract the
  standing daily job wrote at 2026-12-18 13:38 local for the window [2026-12-17T00:00Z,
  2026-12-18T00:00Z) — the stamp is this box's local wall clock, not a UTC reading, and every
  figure below is re-derived from those committed bytes at `workers.kv_gate.max_kv_usage`, so
  the page's newest claim reads the tape rather than restating a stdout line. **2026-12-17
  clears the acceptance bar.** The population is 384 turns, 384 measured, 24 turns carrying the
  37 misses and 3 chat turns, none of them carrying a miss, so the count is a measurement over
  turns a person can point at and not the vacuous no-chat-turn case that makes a day uncountable
  rather than clear (the published standing is #3693's ruling above, and this population is the
  thinner-than-the-incumbent case that bullet names as owed-check's: 2026-12-15 cleared on 5
  chat turns and this day on 3, and 2026-12-11 headlined this page on 2). It clears (a): 0 of
  the day's 3 chat turns carries a prefix miss — 0 chat turns with a miss out of a population of
  3, so this is a count over turns a person can point at and not a zero-of-zero day. The day's
  37 misses and 4,233,359 re-prefilled tokens are spread over those 24 turns, worst turn
  521,690 re-prefilled tokens. `by_kind` puts 31 of the 37 misses and 3,653,624 of the 4,233,359
  tokens in `autocode` and the other 6 misses and 579,735 tokens in `review`, and the day's
  `by_kind` ships no `chat` key at all — which is (a) from the other side: none of the day's 8
  gap-joined misses at or over the gate belongs to a chat turn. **This day makes no volume claim
  for this day and is not a volume note**; the September reading's shape is the volume reference
  and 2026-09-25 stays the counted reading: the sweep over the fifteen committed clearing days
  puts 384 turns 5th of the fifteen on total turns, behind 2026-10-23's 496 turns, 2026-09-25's
  443 turns, 2026-12-08's 421 turns and 2026-10-09's 406 turns, and ahead of 2026-11-26's 374
  turns; and 3 chat turns 11th of the fifteen on chat turns, behind 2026-09-25's 23 chat turns,
  2026-11-11's 20, 2026-12-08's 13, 2026-11-10's 10, 2026-10-09's 9, 2026-11-26's 7,
  2026-12-15's 5, 2026-12-02's 4 and the 3s that 2026-10-23 and 2026-11-18 each carry, and ahead
  of 2026-12-16's 2 and 2026-12-11's 2. Both ranks
  are the same arithmetic over the same committed extracts, and the days that sit outside it are
  other days' and are not claimed here. It clears (b): **37 misses and 4,233,359 tokens sit
  inside §6.1's per-day 97 and 10.3M - 38.1% of the misses and 41.1% of the tokens, 58.9% of the
  token budget unspent**, and that is trigger (ii)'s own bound: the bound is the day's own miss
  and token totals against the per-day budget, this day spends neither 97 misses nor 10.3M
  tokens, so trigger (ii) did not fire. It clears (c): **KV p50 0.149 against the 0.60 admission
  gate**, read over 4,622 in-window engine status lines and not the 4,801 rows the extract
  stores — the extract's `kv_samples` spans the extra 3,600 s lookback plus one trailing
  interval, so the two counts measure different things and subtracting them measures a third. It
  clears (d), and (d) was exercised on this day: **5 of 1,448 two-request windows arrive under
  the bar's 15 tok/s** (the population's median is 1,303.3 tok/s), and `derive` rules out every
  one of them as a cold engine admission — 0 excluded as a cold engine still loading the model
  in flight, 5 as a cold chunked prefill climbing across the line, 5 as cold admissions, 0 left
  as genuine stalls and 0 vetoed back by the contiguity guard — so
  `two_request_under_stall_not_cold` reports 0 counted against and criterion (d) holds. That is the distinction
  #4256 drew for 2026-11-18, whose 0 counted against meant the bar was never reached: here the
  bar was reached five times and every arrival was excluded, so (d) reads as exercised rather
  than as a threshold no window came near. The 5 cold admissions are what carry the 5 to 0
  counted against, and no arm is carried across days: the 12-15 bullet's 2 and 1,652 are that
  day's, and this day's 1,448 and 5 are the ones being described. **`derive` returns no
  `pool_tokens` for this window, so this bullet states no pool, free-block or churn figure at
  all and names no vLLM build.** `derive` reports no measured pool for this window, and the
  sentence has to be read as a silence rather than as a measurement, because §10 has been wrong
  about which of the two it is before: see the 2026-12-08, 2026-12-11 and 2026-12-15 bullets for
  the same shape and the commands that check it. The reason here has its own shape, and it is
  the one #5307 named. The rotation that covers this window and its 3,600 s lookback is the
  frozen `agent-llm-primary.log.1`, which runs from 2026-12-15 05:49:07 to 2026-12-17 02:01:25
  local over 10,485,845 bytes and prints no `GPU KV cache size` line anywhere in it; the
  window's tail after 02:01:35 falls in `agent-llm-primary.log`, which is the file supervisord
  is still appending to and which prints no boot line either — and a denominator read off a file
  that grows between two runs is not a measurement, which is exactly the obstacle #5307 names.
  The one boot line the retained tape holds for the engine that served this day sits in the
  PREDECESSOR, `agent-llm-primary.log.2`, 5,635,078 bytes into its 10,485,800 bytes, stamped
  2026-12-14 09:12:16 local: 53 h 48 m before this day's lookback opens, so it is out of range
  rather than lost, and `EngineCore pid=6469` is both the first and the last EngineCore line of
  the covering file, so no engine started inside the counted span.
  `misses_gap_churned_free_pool` reports null for want of a denominator, and the pool's absence
  is stated as a silence rather than borrowed from a boot line this section has not pinned. On
  the re-open triggers, two of them stay silent for opposite reasons and the bullet has to say
  which is which: trigger (ii) did not fire, as (b) above measures, and trigger (i) is not
  called at all, because (i) is called on a chat turn carrying a miss and (a) counts 0 of them —
  so `misses_gap_over_gate` 8 is not a trigger claim either, and 8 gap-joined misses at or over
  the gate are not chat turns, while `misses_gap_over_90` is 0. Trigger (iii) did not fire: p50
  0.149 sits under the 0.60 gate the job runs at. Trigger (iv)'s criterion (d) moved nowhere, 0
  lines counted against, as on the day this headline takes. And because `derive` finds no chat
  turn carrying a miss, the filing-condition evidence set is unmoved: the paragraphs above still
  count four days. 2026-12-16 lands in the same commit as a counted clearing day and takes no
  headline, so this bullet carries its reading too rather than leaving the fixture committed and
  the page silent: 318 turns, 318 measured, 2 chat turns and **0 of them carrying a prefix
  miss**, 19 turns carrying the 30 misses and 3,526,445 re-prefilled tokens, KV p50 0.143 over
  4,608 in-window engine status lines, and 2 of its 1,154 windows under the 15 tok/s bar with
  both excluded as cold admissions — `two_request_under_stall_not_cold` 0 counted against, so
  all four criteria hold for it as well. It cannot displace anything: it is earlier than the
  newest extract, so the counting bound and the headline stay where this bullet puts them. Like
  this day it ships no `pool_tokens`, the same frozen rotation covers its lookback too, and its
  extract carries no boot line either. What the day does not settle: it is not a ruling, and
  clearing the bar settles nothing. 2026-09-25 stays the counted reading, and these four marks
  are made against it. The one thing this landing does put in play is the headline itself, and
  it is a call rather than a measurement: the page moves on a 3-chat-turn population where its
  predecessor moved on 5, which is the case #5155's ruling and the 2026-12-15 bullet above both
  name as owed-check's to review, and #3693's published floor — a non-zero chat population, and
  three is non-zero — is the whole machine predicate the round lands under. If owed-check
  overturns the call, the correction is naming 2026-12-17 in `_UNRULED_CLEARING_DAYS`, which no
  round landing a fixture can decide in advance.
- **2026-12-10 is counted here as a day that does NOT clear the acceptance bar, and criterion (d)
  fails it alone.** Derived by `scripts.vllm_prefix_miss_window.derive` over the extract committed
  as `tests/fixtures/vllm_prefix_miss_2026-12-10.json`, byte-identical to the standing daily job's
  copy, at the gate `config.yaml` carries (0.60): **0 of the day's 9 chat turns carries a prefix
  miss**, which passes (a); **30 prefix misses and 3,273,691 re-prefilled tokens** against §6.1's
  per-day figures, 30.9% and 31.8% of the per-day 97 and 10,300,000, which passes (b); KV p50 0.152
  under the 0.60 gate, which passes (c). (d) is the criterion that fails. Of the day's **1,710
  two-request windows, 4 ran under the 15 tok/s bar**, and `derive` rules **2 of them cold
  admissions** — `two_request_under_stall_cold_in_flight` 0 and `two_request_under_stall_cold_prefill`
  2 — which leaves `two_request_under_stall_not_cold` at **2**, and those two lines are adjudicated
  here rather than published as an undifferentiated count. **`2026-12-10T21:50:06Z` is the one line
  counted against (d)**: 4.8 tok/s combined over 2 requests resident, contiguous with the previous
  status line, with KV *falling* 18.1% → 17.8%, so the chunked-prefill climb that would exclude it is
  absent and no cold signature applies. **`2026-12-10T19:29:36Z`, 8.0 tok/s over 2 requests resident
  with KV rising 0.0% → 18.1%, is excluded with reason and is not counted against (d)** — its not-cold
  ruling comes from the contiguity arm: `contiguous` is computed at
  `scripts/vllm_prefix_miss_window.py:252` and gates the climb test at `:253`, and it is False across
  the gap in the status tape there (the previous sample sits more
  than 1.5 × 10 s earlier), so the rising KV on that line is never read; its shape is the same
  climb-off-zero the same instrument itself excludes at 02:33:31Z and 03:51:52Z. The day therefore
  fails (d) on one line, and `derive`'s own count stays 2 — this page re-adjudicates in prose only and
  does not move the instrument. The ruling is worth stating at that length because (d) is counted per
  engine status line over combined prompt-and-generation tokens, which is a stricter population than
  the decode speed a person would have felt: the 21:50:06Z line is a criterion reading, not a report
  that anyone waited on the engine, and it is not written here as one. No engine start/stop marker
  exists on 2026-12-10 near either line, so neither is a restart artifact, and the window does carry a
  pool — a single boot line at 840,330 tokens, so `misses_gap_churned_free_pool` is 10 of the 30
  misses rather than the null 2026-12-08 had to report. The trigger that filed this day is (iv): 0 of 9
  chat turns missed, so (i) was never called; 30 of 97 and 3,273,691 of 10,300,000 sit inside §6.1's
  per-day budget, so (ii) did not fire; KV p50 0.152 is under the gate, so (iii) did not fire; and
  criterion (d) itself moved from 0 lines counted against on 2026-12-08 to 1 here. What the day did not do when it was counted was take the page's headline: 2026-12-08 keeps it, as counted through 2026-12-10, and it was 2026-12-11 that displaced it in the next round's commit. It is, however,
  the second tracked day whose only failing criterion
  is (d), which is why the 2026-12-01 bullet above is re-worded to the past tense; that ranking is
  re-derived from the committed bytes, not asserted from this prose, by
  `test_only_2026_12_01_and_2026_12_10_and_2026_12_18_fail_criterion_d_alone_across_the_committed_family`.

- **2026-12-18 is counted here as a day that does NOT clear the acceptance bar, and criterion (d)
  fails it alone — the third day in the family in that shape, after 2026-12-01 and 2026-12-10.**
  Derived by `scripts.vllm_prefix_miss_window.derive` over the extract committed as
  `tests/fixtures/vllm_prefix_miss_2026-12-18.json`, byte-identical to the standing daily job's
  copy at `~/lloyd-data/vllm-prefix-miss/vllm_prefix_miss_2026-12-18.json` (106,603 bytes, sha256
  87b572d2c97d9b9f2ef855bad3239c56b09584ee63a4669dd02305c8a86362ac), at the gate `config.yaml`
  carries — `workers.kv_gate.max_kv_usage`, read rather than hard-coded, 0.60. **(a) holds**: 0 of
  the day's 1 chat turn carries a prefix miss, and `by_kind` ships no `chat` key at all —
  `autocode`'s 13 misses and 1,780,116 tokens, `review` 2 and 195,308, `autonomy` 2 and 174,947,
  `owedcheck` 1 and 55,950 — so none of the re-prefill this day spent belonged to the population
  (a) is marked on. One chat turn is a non-zero population, which is all #3693's published floor
  asks, and it is thinner than any incumbent day's: (a) is countable here but weak, and the page
  says so rather than letting a 0-of-1 read as corroboration. **(b) holds**: 18 misses and
  2,206,321 re-prefilled tokens, carried by 13 of the day's 264 turns with a worst turn of 698,388,
  against §6.1's per-day 97 and 10,300,000 is 18.6% of the misses and 21.4% of the tokens, so (b)
  holds with 78.6% of the token budget left. **(c) holds**: KV p50 0.137 against the 0.60 admission
  gate, over 3,710 in-window engine status lines — `derive`'s own recount, not the 3,837 rows the
  extract stores, which carry the 3,600 s lookback before the window opens plus one trailing
  interval; p90 0.289 and max 0.784, so the day sat far under the gate and touched it once.
  **(d) FAILS on one line**: 3 of the day's 833 two-request windows ran under the bar's 15 tok/s
  and `derive` rules 2 of them cold admissions — 0 as a cold engine still loading the model in
  flight, 2 as a cold chunked prefill climbing across the line — which leaves
  `two_request_under_stall_not_cold` at **1** counted against. That single number is the whole
  failure, and it is the reason this bullet exists: the three newest committed extracts each report
  0 counted against (2026-12-15: 6 lines under the bar, 6 cold, 0 counted; 2026-12-16: 2, 2, 0;
  2026-12-17: 5, 5, 0), so criterion (d) itself moved from 0 lines counted against on those days to
  1 here — re-open trigger (iv) on its own terms, the same trigger that put 2026-12-10 on this page.
  The line counted against is **`2026-12-18T04:12:29Z`**: 10.1 tok/s combined (101 tokens computed
  in the 10-second status interval) over 2 resident requests, contiguous with the previous status
  line at exactly 10 s, and KV **falling** from 19.6% to 19.3% across it. Both cold arms are
  therefore silent and the day has no third: the climb test that excludes a chunked prefill needs KV
  to rise, and the in-flight arm needs a cold re-admission. Its neighbours bracket it as a
  single-interval dip — the line before is 826.0 tok/s at 1 request, the line after is 8,691.2
  tok/s at 1 request (86,912 tokens in its interval), and `Running:` goes 1 → 2 → 1, so the second
  request was resident for that one interval only. The shape is an admission transient: a request
  arrives, the interval is spent admitting it rather than generating, and the next interval
  generates at ten times the bar. The arms stay exactly as #5113 left them — the owed ruling on
  that item is a ruling about the arm's shape, and this line does not answer it — so this page
  adjudicates the line in prose and changes no predicate, exactly as the `2026-12-10T21:50:06Z`
  line above is adjudicated. It is not a restart artifact either, and the fixture itself is the
  evidence: `pool_tokens` is empty for this window, which is the sweep reporting that no
  `GPU KV cache size` boot line appears anywhere in the day or the 3,600 s lookback the extract
  opens with, so no engine came up around 04:12. The other two under-bar lines are excluded as cold
  chunked prefill and are NOT counted against (d), both of them contiguous with the previous line
  and both with KV climbing from an empty cache: `2026-12-18T10:00:10Z`, 0.0 tok/s over 2 requests
  with KV rising 0.0% → 16.1%, and `2026-12-18T21:15:02Z`, 0.0 tok/s over 3 requests with KV rising
  0.0% → 21.6%. Three lines under the bar, two of them cold, one counted — and `3 − 2 = 1` is the
  arithmetic the bullet's own re-walk reproduces.
  This day ships no measured pool, and the bullet therefore states no pool size, no free-block
  count and no churn attribution: `pool_tokens` is the empty list, so `derive` returns
  `misses_gap_churned_free_pool` as null for want of a denominator. That is a silence, not a
  missing measurement — see the 2026-12-08, 2026-12-11, 2026-12-15 and 2026-12-17 bullets for the
  same shape. Completeness is proved rather than assumed: the daily job's own re-derive-vs-saved
  comparison over this window printed `True` on 2026-12-19, so no status line has rotated out and
  nothing here may be called lossy. Both of the family's colliding names show up here and neither
  is ever subtracted — the extract stores 3,837 `kv_samples` rows against stdout's 3,710 in-window
  samples (the lookback and one trailing interval), and the extract stores 21 miss event rows
  against stdout's 18, which is the `usage.db` per-turn sum and which stdout prints as
  `miss_events` 21. #3691, #3692 and #3694 were each filed false by subtracting one of those pairs.
  On the re-open triggers: (i) is not called at all, because it is called on a chat turn carrying a
  miss and (a) counts 0 of them, so `misses_gap_over_gate` 1 is not a trigger claim and
  `misses_gap_over_90` is 0; (ii) did not fire, as (b) above measures; (iii) did not fire, as (c)
  measures. **(iv) fired.** And because `derive` finds no chat turn carrying a miss, the
  filing-condition evidence set is unmoved: the paragraphs above still count four days. What the day
  does not settle is the rest of it: 2026-09-25 stays the counted reading and the marks made against
  it are unmoved, 2026-12-17 keeps the page's headline as counted through 2026-12-18 because a day
  that fails a criterion takes no headline, the filing-condition chat-miss evidence set does not grow either — this day's one
  chat turn is miss-free, so 2026-12-18 joins none of the filing days and §7.1's ruled sentence about
  their count is untouched — and one non-cold line on a day with no chat-turn miss settles nothing
  about whether the admission arm is the right predicate — that is still #5113's owed ruling. `tests/test_vllm_doc_claims.py` re-derives every figure above from the committed
  bytes at the same config gate, byte-compares the fixture to the standing daily extract, and puts
  the three-day (d)-alone ranking on the same `_failing_criteria` instrument that clears the other
  twenty-four days:
  `test_the_2026_12_18_bullet_counts_one_line_against_d_and_the_other_two_are_cold_prefill`,
  `test_the_2026_12_18_fixture_is_committed_byte_identical_to_the_daily_jobs_copy`, and
  `test_only_2026_12_01_and_2026_12_10_and_2026_12_18_fail_criterion_d_alone_across_the_committed_family`.

## 11. Found on the way

- **Direct worker turns ignore every `harness.*` key.**
  `workers/sources/_common._worker_run_options` builds `RunOptions` without
  `_get_harness_kwargs()`, whose docstring claims every construction site
  splats it. So `run_prompt_on_primary` jobs run with no stream-stall bound
  (0 against config's 60), no preserved thinking (0 against 6), and
  `tool_search` **on** where config and the override file both say off. Only
  the compaction fractions are passed now; the rest is left for a decision.
- **Tests wrote rows into the live `usage.db`.** `usage_store.DB_PATH`
  resolved from `__file__` and nothing isolated it. `tests/conftest.py`
  redirects it now, and `_conn` reopens when the path moves.
- **A launcher `DRY_RUN` consumed a staged arm.** The one-shot arm env is
  sourced and deleted before the `DRY_RUN` exit, so a test or a human checking
  the command line during a sweep would have eaten the arm. `ARM_ENV`
  overrides the path.

## 12. NemoChonk Nano on the primary slot (2026-12-21)

Since 2026-12-21 `agent-llm-primary` serves NemoChonk Nano (Mistral 5 Nano,
`NemoChonk-Nano-95B-A7B-Preview`, the sojufx NVFP4 repack) instead of
Qwen3.8-Flash-Next. Everything above this section describes the Qwen engine, which
stays on the box as the revert target. This section is what runs now, what was
measured before the switch, and what does not carry over.

### 12.1 What runs

One supervisord program, two processes, started by
`agent-services/bin/start-nemochonk-primary.sh`:

| Port | Process | Launched by |
|---|---|---|
| 8096 | `agent-services/bin/nemochonk-compat-proxy.py` — what every caller talks to | the pair launcher, with the main venv's python |
| 8098 | the vLLM engine (Mistral's fork plus the recipe's patches, venv `.venvs/vllm-nemochonk-1219`) | `agent-services/bin/start-nemochonk.sh` |

The engine's serving shape is the launcher's own defaults, each one measured on this
card (the launcher's header has the arms): FP8 trunk with all ten experts, the FP8
head with its 2-bit screen, MTP depth 2 with the 32K drafter vocabulary, eight
sequences, a 262,144-token window, 0.90 of GPU 1, priority scheduling, and the model
card's sampling (temperature 1.0, top_p 1.0, min_p 0.005) as the server default.
The Mistral tokenizer path serves it: `--tokenizer-mode mistral`, the `mistral`
reasoning and tool-call parsers.

The proxy exists because Lloyd's callers were written against Qwen-on-vLLM. Through
the Mistral path the engine answers 400 to `chat_template_kwargs`, accepts
`reasoning_effort` only as low, high or max, renders replayed reasoning back into the
prompt, and wants nine-character tool-call ids. The proxy rewrites those on
`POST /v1/chat/completions` and passes every other path through, so `/health`,
`/v1/models` and `/metrics` on port 8096 are the engine's own. Its header lists every
rewrite and the incident each one came from; `tests/test_nemochonk_primary.py` drives
it against a fake engine.

Why the pair is one program and not two is in the launcher's header and in
[[infrastructure]] § "The primary is a pair".

### 12.2 What was measured before the switch

Speed, on this card with Lloyd stopped (2026-12-19):

| Measure | Qwen3.8-Flash-Next | NemoChonk Nano |
|---|---|---|
| Decode, one stream | 224 tok/s | 247 tok/s |
| Decode, four streams (aggregate) | 623 tok/s | 601 tok/s |
| Cold prefill, 37k and 110k tokens | about 9.5k tok/s | 21.1k and 18.3k tok/s |
| KV pool at a 262,144 window | 840,330 tokens | 3,758,610 tokens |
| Host RAM held beside the weights | a 95.37 GiB n-gram table | none |
| Warm boot | 240–265 s | 55–65 s |

Behaviour, through the proxy, two passes per arm of the five engine benches
(2026-12-20): tool choice 0.825 for Qwen against 0.875; injection canary 0 for both;
errand 0.679 against 0.821; memory 0.700 against 0.663 under the strict rules and
0.978 against 0.966 when the runner's own judge re-reads the answers. None of those
differences except memory's strict score is outside the measured noise.

Coding, on a paired bench built from 54 changes the automod loop had landed
(2026-12-21): each task is a landed commit's parent with its tests in place, solved
when those tests pass and none that passed breaks.

| Measure | Qwen3.8-Flash-Next | NemoChonk Nano |
|---|---|---|
| Standard set, 36 tasks of 11–391 source lines | 34 solved | 35 solved |
| Hard set, 18 tasks of 251–1,010 source lines | 16 solved | 16 solved |
| Median wall time, standard and hard | 639 s and 1,219 s | 213 s and 647 s |
| Median lines added, standard and hard | 82 and 541 | 38 and 365 |
| Solved tasks that broke a test outside their own files | 0 of 43 | 1 of 45 |

The solve rates are the same within noise. NemoChonk finishes in a third to a half of
the time, mostly because it runs fewer shell commands and test runs, and that lighter
testing is also where its one regression came from.

### 12.3 What does not carry over from §3–§6

- **The FP8 KV pin as a launcher setting.** Nothing passes a KV dtype; the engine
  picks `fp8_ds_mla` itself. The identity check still pins it by prefix
  (`expect_kv_cache_dtype: fp8`) with the pool (`expect_kv_pool_tokens_min: 3000000`).
- **The chunk budget and the long-prefill threshold.** Neither is passed; the engine
  runs its defaults. Its cold prefill is about twice as fast, so the cost a spoken
  turn pays behind one is smaller, but it has not been measured on this engine.
- **Turning reasoning off.** The model cannot. A caller's `enable_thinking: false`
  becomes low effort, and a spoken turn pays 25–140 tokens of reasoning before its
  first word. `thinking_token_budget` is accepted and ignored by this build.
- **The restart leg's host-RAM floor and the 900 s `startsecs`.** Both are sized for
  Qwen's table and boot; they are safe here and larger than needed.
- **The A/B and boot-fact tooling** (`flash-next-run-arm.sh`, `flash-next-bootfacts.sh`).
  It boots and reads the Qwen launcher only.

### 12.4 Rolling back

Put the `command=` and `environment=` lines kept at the end of
`agent-services/supervisor/conf.d/agent-llm-primary.conf` back in place of the live
ones, restore `models.primary` in `config.yaml` (`expect_model: Qwen3.8-Flash-Next`,
`expect_kv_cache_dtype: fp8`, `expect_kv_pool_tokens_min: 600000`), then
`round restart --only agent-llm-primary` and a backend restart. The Qwen launcher's
tests read those kept lines, so the rollback configuration stays graded while it is
not serving.

### 12.5 Still open

- Spoken-turn latency is measured only at the engine: six short no-think turns
  through the proxy reached their first content token in 158–287 ms (2026-12-21,
  right after the switch, pool paused). The voice path end to end is not measured.
- The model is a preview released 2026-12-17, served by a fork plus third-party
  patches, all pinned by commit in `agent-services/setup/setup-vllm-nemochonk.sh`.
- One turn on 2026-12-20 streamed 191,052 tokens into a single tool call. It was not
  reproduced in about 170 further episodes; the proxy's loop guard and default
  `max_tokens` are the backstops.

## Review log

- 2026-09-21 — **stale.** §3's cache table, §2.3's clamp values (275/450/275), §2.4's index table, §2.5's persistence-mode claim, §5's knob defaults, §3.1's three asserts and the `workers.slots`-adjacent KV gate all verified against the live engine (`vllm:cache_config_info`: fp8, 844,969 tokens, block 3200) and the tree. Corrected: §1's verbatim command line was missing `--kv-cache-dtype fp8` and `--engram-config`; §6.3's "`workers.slots` stays 2" (now 6, `config.yaml`); §6.4's observer priority (one step lower on unattended platforms since `97a86cc0`); §7's "priority-0 requests" (the bench runs at 1); §8's OOM account (four kills, not two — and `Slice=lloyd.slice`, not the RAM wait, is what keeps oomd off the unit, plus the FlashInfer JIT rebuild since `0150e88b`) and its restart route; §10's venv line numbers, which had drifted onto the `-0910` revert target. Filed #1337 #1338 #1339 #1340 #1341.
- 2026-09-27 — **§10's counted reading re-pointed (#1627).** Replaced by one full UTC day of real chat (2026-09-25), now naming chat turns as part of the shape and marking (a)-(d) pass/fail; criterion (d) became a derivation (`two_request_throughput`: a per-status-line combined tok/s reading, and a cold-admission exclusion that separates a re-admission in flight from a chunked prefill climbing across the line), so the page can be wrong about throughput without anyone deciding it was a stall. Corrected: the eviction bullet's shape (this day is gate-level KV in 26 of 46 gaps and free-pool churn in 3, not the reverse), (b)'s verdict against §6.1's per-day budget, the draft-group partial count, §6.3's cross-reference, and rotation's true horizon (about five days of engine status lines, not "two"). `tests/test_vllm_doc_claims.py` now derives every counted figure, both history paragraphs labelled, plus a round-trip against `usage.db`.
- 2026-09-30 — **§10 counts 2026-09-29 (#1921).** The day the accepted-loss ruling's own filing condition was first met is now a derived reading of its own: `tests/fixtures/vllm_prefix_miss_2026-09-29.json` is committed as a THIRD extract (09-25 stays the counted reading, 09-28 the first re-open), and `tests/test_vllm_doc_claims.py` recomputes every figure in the new §10 paragraph from it at the `workers.kv_gate.max_kv_usage` gate — trigger figures, the (b) ratio against §6.1's budget, the load-mix caveat, (c)/(d), the churn split, and the one chat miss's attribution down to its gap's KV peak against the gate and its tokens against the free pool. The paragraph carries no pass/fail mark and no second population query, so `_verdict`'s one-mark rule and the one-query rule are pinned against it rather than merely left unbroken. Change 5 (whether 2026-09-27 replicates the condition, which decides if the upstream report follows) and Change 6 (a scheduled job, so a day stops needing a human `git add`) stay owed.
- 2026-10-01 — **§10 counts 2026-09-27 (#2005).** The earlier day the 09-29 paragraph left uncounted is committed as `tests/fixtures/vllm_prefix_miss_2026-09-27.json`, a fifth extract, while its engine status lines were still in the rotation (7,039 of them in `.log.4`/`.log.5`). `tests/test_vllm_doc_claims.py` recomputes every figure in the new paragraph and walks the day's 17 chat miss events one by one: 6 churned, 7 sat at or over the gate, 4 had neither, 3 of them clear of the gate by a wide margin. The filing condition is therefore met on two independent counted days, and the accepted-loss paragraph and the 09-29 paragraph now say so and name both extracts. The upstream report itself, a write to a third-party repository, was at this date Alan's to make: **2026-10-20 — superseded on the escalation by Alan's hand ruling of 2026-10-12 on #2250**, posting the vLLM#57032 comment being **DROPPED, not owed**.
- 2026-10-05 — **§10 counts 2026-10-01 (#2248).** The day the standing daily job caught while its status lines were still in the rotation is committed as `tests/fixtures/vllm_prefix_miss_2026-10-01.json`, a sixth extract, re-derived from the rotation at the config gate and byte-identical to the daily job's copy at `~/lloyd-data/vllm-prefix-miss/` — which `test_the_sixth_day_round_trips_and_the_fixture_outlives_the_lines` compares the two files for, rather than leaving the identity as intent. `tests/test_vllm_doc_claims.py` recomputes every figure in the new §10 paragraph from it and attributes the day's one chat miss (iteration 20, 159,350 tokens cold, a 0.1 s gap, gap KV peak 0.453 against the 0.60 gate, 15,363 tokens computed against 462,198 free blocks), so the condition is met on a third counted day. What the third day settles is the gap shape, and the node now derives it across all three fixtures rather than asserting it: the six qualifying events then on the record are 4 + 1 + 1 at 0.1–0.7 s, every one of those six spanned by a single status line — the seventh, 2026-10-15's, added below by #2852, is not (126.5 s over 14 lines) — while a day's own gap p50 — 100.1 s on 2026-09-29 — is a median over all its miss events and is not the qualifying events' gap. The accepted-loss ruling and its consequence are unchanged: owed-check ruled on 2026-10-06 (#2248's owed entry 3, recorded here by #2268) that a third qualifying day adds evidence, not stance, so the ruling's published consequence did not move and its evidence set was then the three extracts 2026-09-27, 2026-09-29 and 2026-10-01; the comment body itself, a write to a third-party repository, then belonged to #2250 (Alan), which is the ask the 2026-10-20 note at the end of this entry records as dropped. **2026-10-16: superseded on the evidence set by #2852** — 2026-10-15 is the **fourth counted day on which the condition is met**, so the set is now **the four extracts 2026-09-27, 2026-09-29, 2026-10-01 and 2026-10-15**, and the stance moved no further than it moved for the third: the evidence set grew and no comment had been written. **2026-11-01: superseded on the evidence set by #3692** — 2026-10-25 is the **fifth counted day on which the condition is met**, so the set is now **the five extracts 2026-09-27, 2026-09-29, 2026-10-01, 2026-10-15 and 2026-10-25**, and the stance moved no further than it moved for the third and the fourth: the evidence set grew, the day that grew it had both triggers firing, and no comment had been written. **2026-10-20: superseded on the escalation by Alan's hand ruling of 2026-10-12 on #2250** — posting the vLLM#57032 comment is **DROPPED, not owed**, so the four-extract evidence set this entry grew carries no upstream ask and no counted day re-opens one.
- 2026-10-16 — **§10 counts 2026-10-15 (#2852).** The fourth counted day on which the accepted-loss filing condition is met, committed as `tests/fixtures/vllm_prefix_miss_2026-10-15.json` byte-identical to the daily job's copy (`test_the_seventh_extract_is_committed_and_matches_the_daily_job_byte_for_byte` compares the two files, because the 10-15 status lines leave the rotation with the same turn the 10-01 ones did). `test_the_seventh_day_figures_are_the_derivation` recomputes every figure in the new §10 paragraph from the fixture at the config gate, and `test_the_seventh_day_chat_miss_qualifies_on_the_measured_pool` attributes its one chat miss (`2026-10-15T15:54:11`, iteration 17, 112,821 tokens cold, 126.5 s over 14 status lines, gap KV peak 0.511 against the 0.60 gate, 408,165 tokens computed against 413,190 free blocks). Two things this day cost the page, both paid here rather than carried. **One:** it is the first counted day whose window contains no engine boot, so #2665's windowing leaves `pool_tokens` empty and the churn join unmeasured; the free-block figure is computed on 844,969 tokens read from the rotation's last boot before the window (`INFO 10-12 16:21:06`), the paragraph says so, and `_with_pool` pins it so `_gap_events` can walk a day `derive` cannot — at that pool the day's churn split is 44 of 109. The margin is thin and the entry says so: not-churned holds only above an 834,693-token pool (98.8% of the walk's need), so this is the weakest of the four qualifying days. **Two:** the gap-shape generalisation the 2026-10-05 entry above records as settled — every qualifying gap sub-second and spanned by a single status line — is true of the six events then on the record and false of this seventh, and no rail would have caught it, because the two asserts that held it walked only the three older fixtures. They now scan all four, the sub-second claim is scoped to the six it covers, and the derived negative half fails any future re-widening. Stance unchanged: a fourth qualifying day adds evidence, not stance, and no comment had been written. **2026-10-20: superseded on the escalation by Alan's hand ruling of 2026-10-12 on #2250** — posting the vLLM#57032 comment is **DROPPED, not owed**; this day's event stands in the four-extract evidence set as the weakest of the four and answers to no upstream ask.
- 2026-10-21 — **stale, corrected.** §1's verbatim command line still carried `--language-model-only` and no `--limit-mm-per-prompt`, a month after `7c7d6d69` (2026-09-23) loaded the vision tower: the live argv now runs `--limit-mm-per-prompt {"image": 20, "video": 0, "audio": 0} --mm-processor-kwargs {"max_pixels": 2119936}`, because `agent-llm-primary.conf` sets `LANGUAGE_MODEL_ONLY=0` over the launcher's `1` — a knob §5's table did not list, and the only conf-set value that fails *silently* (a text-only engine that still passes the model-identity check), which is what §3.1's #1420 assert exists for. The §1 paragraph telling a human which `VLLM_VENV` to switch for a rollback named `.venvs/vllm-flash-next-main-0910`, and the launcher's fallback default names `.venvs/vllm-qwen38-flash-next`; both directories are gone (`ls -d ~/lloyd/.venvs/*vllm*` → `-djev`, `-flash-next-main`, `-flash-next-main-1012`, `-omni`), so the fallback this page relied on to turn a lost conf line into a quietly-wrong boot is now a dead venv check — #3136. §2.4's index map was still a three-card table from before `2e08e6d3`: index 2 given as `61:00.0` (it is `42:00.0`, and djev runs on it) serving "the llama.cpp secondary", off since 2026-09-20, no rows for indices 3 and 4, and both `/dev/nvidiaN` minors wrong — the one §2 table `tests/test_infrastructure_gpu_inventory.py` deliberately excludes from its harvester, hence #3137. Two §10 line citations are stale — `scripts/vllm_prefix_miss_window.py` for `derive`'s `by_kind` loop (really 287-291) and `:61-66` for `session_kind` (really 84-89) — and are **left as they stand**: both sit inside the 2026-09-25 counted reading, which `test_the_ninth_extract_moves_no_graded_reading` pins by sha256 pending a round that re-derives every figure in it, and `test_criterion_a_names_the_population_it_counted` requires the classifier be cited **by line**, so the symbol-for-number substitution this page's §8 lesson would otherwise recommend fails both rails. #3139 carries the corrected numbers and the two rails a fix has to satisfy; the test file's copy of the same range is in the same item, and the `nvidia-power-limit.service` `Documentation=` path that has never resolved is #3138. What held, re-measured rather than assumed: the five clamp values and their ranges against the unit's environment, the 844,969-token fp8 pool and 4096 batched tokens, `DEFAULT_MM_MAX_POS: 262144`, YaRN off with `context_length` absent, the `:8096` boot-probe route (`/v1/tokenize` 404 on the live engine), `PREFIX_CACHE_TOK_S = 6000.0`, the ram-gate floors and their clone in `round restart --only`, `app/prefix_miss.py`'s six trigger constants, `app/engine_pressure.py`'s 300 s ring, the `app/routers/sessions.py` / `app/routers/messages.py` / `app/sessions_io.py` cites, `app/engine_pressure.py` in §6.2's writer list, and the argv's `--scheduling-policy priority --async-scheduling --enable-prefix-caching`. Filed #3136 #3137 #3138 #3139.
- 2026-11-21 — **stale, corrected; the KV account held.** Re-measured against the live `-1110` engine and the tree. §1's verbatim command line was missing `--long-prefill-token-threshold 2048` — the third review in a row to find a flag absent from a hand-copied block (#4448 files the rail: the launcher's `DRY_RUN` argv is already captured by `tests/test_flash_next_launcher.py` and nothing compares it to §1). §1 also told a rollback reader the 09-17 build is the **only** revert target; the conf names `-main-1012` **first** (needs `KV_CACHE_MEMORY_BYTES` back to 15032385536) with `-main` second, and since #3136 (`d2847a34`) the launcher's own `VLLM_VENV` fallback is `-main`, not the deleted BF16 worker build — §1.1 and §5's `VLLM_VENV` row both still said the fallback names a deleted venv. The conf's second arm is priced for nothing, which #4449 files: reverting to `-main` at today's 14.5 GiB has never been measured, and the fallback lands there. Line cites re-pointed: bench `wait_idle` :128→:136, `PRIORITY` :61→:69, `_observer_priority` :252→call 432 / def 259. §10's draft-group note moved with the build — in `-1110` `_warn_if_unannotated_eagle_mamba` is in `v1/core/kv_cache_planning.py` (def 1068, warning 1091), not `kv_cache_utils.py`. What held, re-measured not assumed: `cache_config_info` fp8, `block_size`/`mamba_block_size` 3200, `num_gpu_blocks` 343, `kv_cache_max_concurrency` 3.2056, `kv_cache_memory_bytes` 15,569,256,448 = 14.5 GiB and `kv_cache_size_tokens` **840,330** — already carried in §3's table and §10's three-sizes paragraph, so every 844,969 on the page is dated to a build that measured it and none reads as current; `workers.slots` 6, `workers.kv_gate.max_kv_usage` 0.60, `expect_kv_pool_tokens_min` 600000, `expect_kv_cache_dtype` fp8, `context_length` 262144 with YaRN off, the 275 W / 450 W clamps, the five `LONG_LIVED = True` sources §6.3 lists (arch_review, autocode, autotriage, deep_research, owed_check), `engine_pressure`'s 300 s ring, the `LONG_PREFILL_TOKEN_THRESHOLD`/`MAX_NUM_BATCHED_TOKENS` conf pair against the live argv, and §11's worker-kwargs finding — `workers/sources/_common.py:784` still cites this page's "Found on the way" for the reason it passes only the compaction fractions. Filed #4448 #4449.
- 2026-12-21 — **stale, corrected.** §1.1 and §2.4 still named the secondary's occupant as Qwen4-35B-A3B "since 2026-12-08", which §1.2 had already superseded on 2026-12-20: the live `agent-llm-secondary` argv (`MODEL=glimmer`, `--served-model-name Muse-Glimmer-1.5-30B-NVFP4 secondary`, `.venvs/vllm-glimmer-1220`, `GPU=4`) and `models.secondary.expect_model: Muse-Glimmer-1.5-30B` both say Glimmer, so the two tables now agree with §1.2. Every §10 cite into `scripts/vllm_prefix_miss_window.py` had rotted since the 11-21 pass except `session_kind`'s `:84` — #5139's gap-veto arm moved the contiguity test, so `:229` (three places, the KV-rise arm) re-points to `:253`, the `contiguous` pair `:244`/`:245` to `:252`/`:253`, and the by-kind grouping `:287` to `:305`; nothing in the tree graded those numbers (the span rule only checks the file and range), which #5352 files as a rail. Re-measured and holding: §1's verbatim argv byte-for-byte against `/proc`, the conf's eight `environment=` values, `0.35.0rc1.dev42+g44693d511` in the `-1202` dist-info, the launcher's seven §5 defaults, `EXPECT_KV_POOL_MIN=600000` and the `lm_head_fp8` assert in `flash-next-bootfacts.sh`, the five power clamps against the unit's `Environment=` lines and live `nvidia-smi`, `secondary_standby`/`secondary_enabled` read by `app/llm_slots.py`, and `backlog/data/agent-llm-primary.log`'s 844,969-token boot witness. Filed #5352.
