#!/usr/bin/env bash
# Secondary LLM slot — port 8091, on one of the idle RTX 3090s.
#
# Why this exists: the box has three GPUs. The RTX PRO 6000 (GPU 1) runs the
# primary and is the contended resource; both 3090s sat at 0-2% utilisation
# while cheap autonomy tasks queued behind the primary's two worker slots.
# config.yaml already defines `models.secondary` at :8091 and autonomy.run_task
# already routes a task there via `model: secondary` in its frontmatter — only
# the server was missing.
#
# Two runtimes live here, because the model decides the runtime:
#
#   * glimmer        -> vLLM. Muse Glimmer 1.5 30B NVFP4 (Marlin W4A16 on SM86) +
#                       its DFlash-2 drafter, on GPU 4: the slot's occupant since
#                       2026-12-20 (agent-llm-secondary.conf sets MODEL, GPU and
#                       VLLM_VENV). Its own branch below.
#   * qwen4          -> vLLM. Qwen4-35B-A3B W4A16 on GPU 4, the occupant
#                       2026-12-08 .. 12-20. Its own branch below.
#   * qwen35 / lfm2  -> vLLM. Small dense models with NVFP4/BF16 weights.
#   * qwen36         -> llama.cpp. Qwen3.6-35B-A3B only exists at a size that
#                       fits a 24 GB card as a GGUF Q3, and vLLM cannot serve
#                       it: unsloth's NVFP4 builds need SM100+ (the 3090 is
#                       SM86) and vLLM's GGUF path does not cover this hybrid
#                       linear-attention MoE. So the 35B is llama-server.
#
# Usage:
#   MODEL=glimmer GPU=4 VLLM_VENV=~/lloyd/.venvs/vllm-glimmer-1220 ./start-secondary.sh
#   MODEL=glimmer SPEC_TOKENS=0 ...      # same, without the DFlash-2 drafter
#   MODEL=qwen4 GPU=4 VLLM_VENV=~/lloyd/.venvs/vllm-qwen4-moe-1208 ./start-secondary.sh
#   ./start-secondary.sh                 # default model, GPU 2, port 8091
#   MODEL=qwen36 ./start-secondary.sh    # Qwen3.6-35B-A3B UD-Q3_K_XL (default)
#   MODEL=qwen35 ./start-secondary.sh    # Qwen3.5-4B  (vLLM)
#   MODEL=lfm2 ./start-secondary.sh      # LFM2.5-2.6B (vLLM)
#   GPU=0 PORT=8092 ./start-secondary.sh
#
# Both branches ask the card how much is free before they exec anything (#1316),
# through agent-services/bin/gpu-mem.sh — the same helper start-djev.sh reads, so
# the two guards cannot disagree about one card. GPU 2 is single-tenant, which is
# the whole reason the check exists: without it, "both engines wanted the card"
# arrives as five `alloc_tensor_range: failed to allocate CUDA0 buffer of size
# 16294177280` in agent-llm-secondary.err (that is what it looked like on
# 2026-09-20) instead of one line saying which flag to flip.
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# Every path and figure a start depends on is overridable, the two engine
# binaries included. They were not before #1316, and that is what made the VRAM
# guard below untestable: proving "the guard refused without booting anything"
# needs a fake engine whose launch a test can watch for, and with `LLAMA_SERVER`
# hardcoded the only way to reach the guard at all was to build the real llama.cpp
# and let it try. `VLLM_VENV` names `.venvs/vllm-qwen38-flash-next` — not installed
# on this box as of 2026-09-23 and still not installed on 2026-11-15 — so the vLLM
# branch could not reach its exec either way without the override. The default stays
# put rather than naming an installed build of another model family: an unqualified
# venv that boots is a worse incident than a refusal that says what to build, and the
# qwen35/lfm2 weights those arms would need are off-box too.
VLLM_VENV="${VLLM_VENV:-$HOME/lloyd/.venvs/vllm-qwen38-flash-next}"
LLAMA_SERVER="${LLAMA_SERVER:-$PROJECT_DIR/llm/llama.cpp/build/bin/llama-server}"
MODEL="${MODEL:-qwen36}"
PORT="${PORT:-8091}"
# PCI_BUS_ID order: 0 and 2 are the RTX 3090s, 1 is the RTX PRO 6000 (primary).
GPU="${GPU:-2}"
# What the vLLM branch hands --gpu-memory-utilization, and therefore what the
# preflight budgets for that branch. One variable feeding both, because the defect
# that made start-djev.sh approve nine OOM boots (#1355) was a preflight costing
# 2.6 GiB less than the GPU_UTIL it handed the engine.
GPU_UTIL="${GPU_UTIL:-0.90}"
# Compute buffers, CUDA graphs and the driver context — the `~1.0 GiB` line of the
# budget table in the qwen36 branch. Added to the llama.cpp need only: the vLLM
# need is a fraction of the whole card, and the tenth of the card that fraction
# leaves unreserved is what covers these there.
OVERHEAD_MIB="${OVERHEAD_MIB:-1024}"

export PATH="$VLLM_VENV/bin:/opt/cuda/bin:$PATH"
export LD_LIBRARY_PATH="/usr/lib:/opt/cuda/targets/x86_64-linux/lib:/opt/cuda/lib64${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export CUDA_HOME="/opt/cuda"
export CUDA_DEVICE_ORDER=PCI_BUS_ID
export CUDA_VISIBLE_DEVICES="$GPU"
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True

# Per-model defaults, resolved up here rather than inside the branches below,
# because the VRAM preflight has to cost the boot before it decides whether to
# let it through — and it cannot cost a model it has not named yet.
if [[ "$MODEL" == "qwen36" ]]; then
  MODEL_FILE="${MODEL_FILE:-$PROJECT_DIR/llm/models/unsloth-Qwen3.6-35B-A3B-GGUF/Qwen3.6-35B-A3B-UD-Q3_K_XL.gguf}"
  MAX_LEN="${MAX_LEN:-262144}"
elif [[ "$MODEL" == "qwen4" ]]; then
  # ultimaterex/Qwen4-35B-A3B-W4A16-AutoRound, pinned to the revision this branch
  # was measured on. The HF cache snapshot, not a copy: the n-gram shards are read
  # from here at serving time (disk offload), so the files must stay where they are.
  QWEN4_REV="${QWEN4_REV:-996e6ed28691114272ff0939a3dd09e59d9e2841}"
  MODEL_DIR="${MODEL_DIR:-$HOME/.cache/huggingface/hub/models--ultimaterex--Qwen4-35B-A3B-W4A16-AutoRound/snapshots/$QWEN4_REV}"
  MAX_LEN="${MAX_LEN:-131072}"
  # KV budget in bytes (--kv-cache-memory). The checkpoint's README measured 2.67e9
  # as the most a headless 3090 holds (~120 MiB left free, a 172K-token FP8 pool);
  # 2.4e9 keeps ~380 MiB of that as margin and still pools ~155K FP8 tokens, more
  # than MAX_LEN. GPU 4 drives no display.
  KV_BYTES="${KV_BYTES:-2400000000}"
  # 19.7 GiB of weights on the card text-only (the README's figure; the vision tower
  # stays off with --limit-mm-per-prompt below).
  QWEN4_WEIGHTS_MIB="${QWEN4_WEIGHTS_MIB:-20173}"
elif [[ "$MODEL" == "glimmer" ]]; then
  # meta-models/Muse-Glimmer-1.5-30B-NVFP4 and its DFlash-2 drafter, pinned to the
  # revisions this branch was measured on, read from the HF cache snapshots.
  GLIMMER_REV="${GLIMMER_REV:-10be8b0abc62ea899ac715f7d9ad29517b203604}"
  GLIMMER_DRAFT_REV="${GLIMMER_DRAFT_REV:-29586efd3008f8df8f0c6fd573ec283e3cd85e43}"
  MODEL_DIR="${MODEL_DIR:-$HOME/.cache/huggingface/hub/models--meta-models--Muse-Glimmer-1.5-30B-NVFP4/snapshots/$GLIMMER_REV}"
  DRAFT_DIR="${DRAFT_DIR:-$HOME/.cache/huggingface/hub/models--meta-models--Muse-Glimmer-1.5-30B-NVFP4-assistant/snapshots/$GLIMMER_DRAFT_REV}"
  # Draft tokens per step; 0 turns the drafter off. Meta's recipe says 15 (block
  # 16); 7 measured best overall on this card (2026-12-20, decode tok/s, 1 stream /
  # 4-stream aggregate):
  #             prose 1   code 1   prose 4   code 4   tokens/step prose, code
  #   none        45        45       177       176
  #   15          81       129       149       217      2.27, 3.43
  #   7           84       112       215       284      2.28, 3.02
  #   3           78        98       246       311      2.08, 2.62
  # Verifying 4 x 16 tokens a step is compute-bound on a 3090, so 15 loses to no
  # drafter on 4-stream prose; 7 keeps single-stream prose at its best and wins
  # under concurrency. Acceptance runs well under Inco's DFlash-2 figures (4.4-5.7).
  SPEC_TOKENS="${SPEC_TOKENS:-7}"
  MAX_LEN="${MAX_LEN:-262144}"
  # 5.2e9 bytes leaves ~1.5 GiB of the card for prefill activations with the
  # drafter loaded. 6.2e9 booted (381,777 tokens, 23.6 GiB used) and then OOMed on
  # the first 50K-token prompt: 312 MiB asked with 325 MiB free (2026-12-20).
  KV_BYTES="${KV_BYTES:-5200000000}"
  # FP8 KV only without the drafter. DFlash's context-KV precompute
  # (qwen3_dflash.py precompute_and_store_context_kv) writes the cache from a Triton
  # kernel typed fp8e4nv, which Triton refuses below SM89 ("supported fp8 dtypes
  # are fp8e4b15, fp8e5"): the first request kills the engine. Measured 2026-12-20:
  # 4e9 bytes pools 486K FP8 tokens without the drafter, 208K BF16 tokens with it.
  if (( SPEC_TOKENS > 0 )); then
    KV_DTYPE="${KV_DTYPE:-auto}"
  else
    KV_DTYPE="${KV_DTYPE:-fp8}"
  fi
  # Text-only weights on the card (--language-model-only: the vision tower is not
  # loaded), and the drafter's: "Model loading took 14.85 GiB" alone, 16.59 GiB
  # with the drafter (2026-12-20).
  GLIMMER_WEIGHTS_MIB="${GLIMMER_WEIGHTS_MIB:-15207}"
  GLIMMER_DRAFT_MIB="${GLIMMER_DRAFT_MIB:-1782}"
else
  MAX_LEN="${MAX_LEN:-65536}"
fi

# ------------------------------------------------ GPU 2 VRAM preflight (#1316) --
# The reciprocal of the guard start-djev.sh has had since 2026-09-20. GPU 2 holds
# one engine at a time — config.yaml's `djev:` comment calls it "an either/or, not
# a pair of flags" — and until now only the djev side asked the card first. The
# secondary exec'd llama-server and let the allocation fail inside
# llama_model_load, which is how agent-llm-secondary.err came to hold five
# `alloc_tensor_range: failed to allocate CUDA0 buffer of size 16294177280` lines
# on 2026-09-20, each followed by `exiting due to model loading error`, with
# supervisord's autorestart queueing the next identical crash. A crash loop leaves
# an .err file and hopes someone reads it; a refusal leaves a sentence naming the
# flag to flip.
#
# It sits above the -x/-f checks further down on purpose. A start that is both
# mispathed and over-budgeted should read as the GPU problem, because the GPU
# problem is the one the .err never mentioned.
#
# shellcheck source=./gpu-mem.sh
source "$PROJECT_DIR/bin/gpu-mem.sh"

FREE_MIB="" TOTAL_MIB="" GPU_NAME=""
if ! gpu_mem_read FREE_MIB TOTAL_MIB GPU_NAME "$GPU"; then
  # The asymmetry with start-djev.sh, which refuses on the same failure, is
  # deliberate and is #1316 clause 5: this slot is optional, so a dead driver or
  # an nvidia-smi that answers `N/A` must not become an engine outage. Booting
  # blind is what this script did before any guard existed — the fallback is the
  # old behaviour, not a new risk.
  echo "start-secondary: WARNING: cannot read free VRAM on GPU $GPU (nvidia-smi missing, failing, or non-numeric) — starting WITHOUT the preflight." >&2
else
  # What this boot will ask the card for, measured rather than asserted.
  #
  #   llama.cpp (MODEL=qwen36): the GGUF's own bytes + the KV the budget table in
  #     the branch below computes (20 KiB/token x MAX_LEN) + OVERHEAD_MIB. NOT the
  #     16294177280 B llama.cpp failed on: that is one CUDA0 tensor range, not the
  #     boot's demand. An unstat-able GGUF counts as zero here and is reported by
  #     the -f check below — blaming the card for a missing file would be the same
  #     misreading this guard exists to end.
  #   vLLM (MODEL=qwen35 | lfm2): what the exec at the bottom will be told to
  #     reserve, GPU_UTIL x the whole card, read from the same variable that feeds
  #     --gpu-memory-utilization. Budgeting less than the flag hands the engine is
  #     #1355 on this very card, where start-djev.sh's preflight cost 2.6 GiB
  #     under its own GPU_UTIL and approved nine OOM boots.
  if [[ "$MODEL" == "qwen4" ]]; then
    # --kv-cache-memory, not a utilization fraction, sizes this boot: the card's
    # demand is the weights + exactly that KV + OVERHEAD_MIB for activations,
    # CUDA graphs and the context. The n-gram table is on disk, not the card.
    KV_MIB=$(( (KV_BYTES + 1048575) / 1048576 ))
    NEED_MIB=$(( QWEN4_WEIGHTS_MIB + KV_MIB + OVERHEAD_MIB ))
    NEED_WHY="weights ${QWEN4_WEIGHTS_MIB} + KV ${KV_MIB} + overhead ${OVERHEAD_MIB}"
  elif [[ "$MODEL" == "glimmer" ]]; then
    # Same shape as qwen4: --kv-cache-memory sizes the boot, plus the drafter's
    # weights when SPEC_TOKENS > 0.
    KV_MIB=$(( (KV_BYTES + 1048575) / 1048576 ))
    DRAFT_NEED_MIB=0
    (( SPEC_TOKENS > 0 )) && DRAFT_NEED_MIB=$GLIMMER_DRAFT_MIB
    NEED_MIB=$(( GLIMMER_WEIGHTS_MIB + DRAFT_NEED_MIB + KV_MIB + OVERHEAD_MIB ))
    NEED_WHY="weights ${GLIMMER_WEIGHTS_MIB} + drafter ${DRAFT_NEED_MIB} + KV ${KV_MIB} + overhead ${OVERHEAD_MIB}"
  elif [[ "$MODEL" == "qwen36" ]]; then
    WEIGHTS_MIB=0
    if MODEL_BYTES=$(stat -c '%s' "$MODEL_FILE" 2>/dev/null); then
      WEIGHTS_MIB=$(( (MODEL_BYTES + 1048575) / 1048576 ))
    fi
    KV_MIB=$(( 20 * MAX_LEN / 1024 ))
    NEED_MIB=$(( WEIGHTS_MIB + KV_MIB + OVERHEAD_MIB ))
    NEED_WHY="weights ${WEIGHTS_MIB} + KV ${KV_MIB} + overhead ${OVERHEAD_MIB}"
  else
    # Ceiling of GPU_UTIL x the whole card, and nothing more: `--gpu-memory-utilization u`
    # targets u x total as the engine's footprint, so a free reading of exactly that is a
    # boot that fits, and the comparison below is strict. Rounding up by a flat +1 (the
    # first cut here) is a whole MiB of conservatism on an exact product and makes
    # GPU_UTIL=1.0 impossible on an empty card, which is a false refusal wearing a guard's
    # clothes. A non-dyadic util like 0.90 lands a hair above its true product in IEEE
    # doubles and so ceils one higher than exact arithmetic would — conservative, and the
    # direction a guard is allowed to err.
    NEED_MIB=$(awk -v u="$GPU_UTIL" -v t="$TOTAL_MIB" \
      'BEGIN { v = u * t; c = int(v); if (c < v) c++; printf "%d", c }')
    NEED_WHY="vLLM --gpu-memory-utilization $GPU_UTIL of ${TOTAL_MIB}"
  fi

  echo "    card           $GPU  ${GPU_NAME}  (${TOTAL_MIB} MiB total, ${FREE_MIB} MiB free)"
  echo "    needs          ${NEED_MIB} MiB (${NEED_WHY})"

  if (( FREE_MIB < NEED_MIB )); then
    echo >&2
    echo "start-secondary: refusing to start: GPU $GPU has ${FREE_MIB} MiB free, this needs ${NEED_MIB}." >&2
    if GPU_HOLDERS=$(gpu_mem_holders "$GPU") && [[ -n "$GPU_HOLDERS" ]]; then
      echo "what is on the card:" >&2
      printf '%s\n' "$GPU_HOLDERS" | sed 's/^/  /' >&2
      echo >&2
    fi
    # Named even when the listing above came back empty: the operator needs the
    # fix, not the symptom, and a card this full has a tenant whether nvidia-smi
    # can name it or not.
    if [[ "$GPU" != "2" ]]; then
      echo "GPU $GPU is this slot's own card (agent-llm-secondary.conf pins it); whatever" >&2
      echo "holds it above is not supervised onto it. Free the card, or point GPU= at" >&2
      echo "one with room in agent-services/supervisor/conf.d/agent-llm-secondary.conf." >&2
      exit 2
    fi
    echo "GPU $GPU is an either/or: this slot (agent-llm-secondary) and agent-djev" >&2
    echo "share one 24 GiB card and only one of them fits. The only vLLM program" >&2
    echo "supervised onto this card is djev, so a holder reading VLLM::EngineCore is" >&2
    echo "almost certainly it." >&2
    echo "To run the secondary instead, set secondary_enabled: true and djev.enabled: false" >&2
    echo "in config.yaml and restart the backend — server.py's _sync_llm_slots is what starts" >&2
    echo "and stops the two — and stop the other tenant first:" >&2
    echo "  supervisorctl -c $PROJECT_DIR/supervisor/supervisord.conf stop agent-djev" >&2
    exit 2
  fi
fi

# ---------------------------------------------------------------- llama.cpp --
if [[ "$MODEL" == "qwen36" ]]; then
  # Why Q3 and why the whole window fits in 24 GB:
  #
  # Qwen3.6-35B-A3B is a hybrid — `full_attention_interval: 4`, so only 10 of
  # its 40 layers carry a KV cache and the other 30 are linear-attention with
  # constant-size state. At head_dim 256 x 2 KV heads x 2 (K+V) x 10 layers
  # that is 20 KiB/token, so the full 262144 window costs 5.0 GiB at f16. The
  # same window on a dense 40-layer model would want 20 GiB.
  #
  #   UD-Q3_K_XL weights (16.85 GB)          15.7 GiB
  #   KV @ f16, full 262144                   5.0 GiB
  #   compute + graph buffers                ~1.0 GiB
  #                                          --------
  #                                          ~21.7 GiB of 24
  #
  # That headroom is why lloyd-agent-worker moved off GPU 2 to GPU 0 on
  # 2026-09-06 — its 3.3 GiB would not fit alongside. GPU 2 is single-tenant
  # now; putting anything back on it will OOM this.
  #
  # Q4 does not fit: UD-Q4_K_S is 19.5 GiB of weights, so 25.5 GiB total.
  # Dropping to q8_0 KV would buy back 2.4 GiB and still leave Q4 short, so
  # there is no reason to quantize the cache — f16 it is.
  #
  # NOTE: UD-IQ4_NL of this model is *incoherent* — HTML/XML/tool_call
  # fragments instead of prose, on both SM89 and SM120, llama.cpp b8668+ and
  # b8808. See ggml-org/llama.cpp#21495. UD-Q3_K_XL is not affected.
  #
  # --parallel 1 is deliberate: llama.cpp divides --ctx-size across slots, so
  # any n>1 would cut the per-request window to 262144/n. The full window was
  # the point, so the secondary serializes requests. The old vLLM secondary
  # ran --max-num-seqs 4; if concurrency matters more than window, drop
  # MAX_LEN and raise PARALLEL together.
  PARALLEL="${PARALLEL:-1}"

  # Qwen3.6 thinking-mode-general sampling, per the Qwen3.6 model card. Their
  # own agentic evals (SWE-Bench, Terminal-Bench 2.0) ran temp=1.0/top_p=0.95,
  # which is what the secondary does all day, so this is the profile to match.
  # presence_penalty 1.5 is the card's recommendation against repetition loops
  # in quantized builds; it applies to structural tokens too, so if tool calls
  # start coming back malformed, set PRESENCE_PENALTY=0.0 (the card's own
  # "precise coding" setting) before touching anything else.
  PRESENCE_PENALTY="${PRESENCE_PENALTY:-1.5}"

  if [[ ! -x "$LLAMA_SERVER" ]]; then
    echo "llama-server not found at $LLAMA_SERVER" >&2
    echo "Build it first:  bash $PROJECT_DIR/setup/setup-llm.sh" >&2
    exit 1
  fi
  if [[ ! -f "$MODEL_FILE" ]]; then
    echo "Model not found at $MODEL_FILE" >&2
    echo "Download it first:" >&2
    echo "  hf download unsloth/Qwen3.6-35B-A3B-GGUF Qwen3.6-35B-A3B-UD-Q3_K_XL.gguf \\" >&2
    echo "     --local-dir $PROJECT_DIR/llm/models/unsloth-Qwen3.6-35B-A3B-GGUF" >&2
    exit 1
  fi

  echo "==> secondary: Qwen3.6-35B-A3B UD-Q3_K_XL on GPU $GPU, port $PORT, ctx $MAX_LEN"
  exec "$LLAMA_SERVER" \
    --model "$MODEL_FILE" \
    --alias secondary \
    --port "$PORT" \
    --host 127.0.0.1 \
    --n-gpu-layers 999 \
    --ctx-size "$MAX_LEN" \
    --parallel "$PARALLEL" \
    --flash-attn on \
    --cache-type-k f16 \
    --cache-type-v f16 \
    --jinja \
    --reasoning on \
    --reasoning-format deepseek \
    --metrics \
    --temp 1.0 \
    --top-p 0.95 \
    --top-k 20 \
    --min-p 0.0 \
    --presence-penalty "$PRESENCE_PENALTY" \
    --repeat-penalty 1.0
fi

# --------------------------------------------------------------------- vLLM --
# MAX_LEN already resolved above, with the preflight's copy of the default.
MAX_SEQS="${MAX_SEQS:-4}"

# ------------------------------------------------------ vLLM: Qwen4-35B-A3B --
if [[ "$MODEL" == "qwen4" ]]; then
  # Qwen4-35B-A3B, W4A16 AutoRound (compressed-tensors, Marlin int4 on SM86), one
  # RTX 3090. architecture/vllm.md "The secondary on GPU 4" is the long version.
  #
  #   * The n-gram (Engram/PLE) table, 19.1 GiB of FP8, stays on NVMe:
  #     --engram-config disk_offload. Host RAM is the scarce thing on this box
  #     (the primary pins a 95 GiB BF16 table), and a page-cache read is
  #     reclaimable where a pinned copy is not.
  #   * No speculative decode: the checkpoint's MTP needs a patched mtp.py to fit
  #     24 GB (its README), and this venv carries no patches.
  #   * --trust-remote-code is required: vLLM's Qwen4 renderer (#71659,
  #     vllm/renderers/qwen4.py) renders through the checkpoint's own
  #     Qwen4Tokenizer.apply_chat_template, loaded via auto_map. The five .py
  #     files and tiktoken.model in the snapshot are byte-identical to
  #     Qwen/Qwen4-35B-A3B's (sha256 compared 2026-12-08); re-compare on any
  #     QWEN4_REV move.
  #   * Thinking controls are the encoder's: `chat_template_kwargs.enable_thinking`,
  #     `reasoning_effort` in xhigh|high|low|off ("none" -> off in vLLM), and
  #     `preserve_thinking` (default on; history reasoning is read from
  #     `reasoning_content` or `reasoning`). Any other OpenAI effort makes the
  #     encoder raise, so --reasoning-effort-map folds minimal/medium/max onto the
  #     nearest level the model has.
  #   * VLLM_SPARSE_INDEXER_MAX_LOGITS_MB=128: the QSA indexer's prefill scratch
  #     (512 MiB by default) is not counted at startup and OOMs the first long
  #     prompt on a full 24 GB card (the checkpoint README).
  if [[ ! -x "$VLLM_VENV/bin/python" ]]; then
    echo "vLLM venv not found at $VLLM_VENV" >&2
    echo "Build it: bash $PROJECT_DIR/setup/setup-vllm-qwen4-moe.sh" >&2
    exit 1
  fi
  if [[ ! -f "$MODEL_DIR/config.json" ]]; then
    echo "Model not found at $MODEL_DIR" >&2
    echo "Download it first:" >&2
    echo "  hf download ultimaterex/Qwen4-35B-A3B-W4A16-AutoRound --revision $QWEN4_REV" >&2
    exit 1
  fi
  export VLLM_SPARSE_INDEXER_MAX_LOGITS_MB="${VLLM_SPARSE_INDEXER_MAX_LOGITS_MB:-128}"
  # FlashInfer JIT: one kernel cache per venv and a cap on parallel compiles —
  # uncapped, ninja ran 32 `cicc` at once and took 83 GiB of host RAM on
  # 2026-09-18 (start-qwen38-flash-next.sh), next to the primary's pinned table.
  export FLASHINFER_WORKSPACE_BASE="${FLASHINFER_WORKSPACE_BASE:-$VLLM_VENV}"
  export MAX_JOBS="${MAX_JOBS:-4}"

  echo "==> secondary: Qwen4-35B-A3B W4A16 on GPU $GPU, port $PORT, ctx $MAX_LEN, kv ${KV_BYTES} B fp8, n-gram table on disk"
  exec "$VLLM_VENV/bin/vllm" serve "$MODEL_DIR" \
    --served-model-name Qwen4-35B-A3B-W4A16 secondary \
    --port "$PORT" \
    --host 127.0.0.1 \
    --trust-remote-code \
    --tensor-parallel-size 1 \
    --max-model-len "$MAX_LEN" \
    --max-num-seqs "$MAX_SEQS" \
    --max-num-batched-tokens 4096 \
    --kv-cache-dtype fp8 \
    --kv-cache-memory "$KV_BYTES" \
    --engram-config '{"disk_offload": true}' \
    --limit-mm-per-prompt '{"image": 0, "video": 0}' \
    --enable-prefix-caching \
    --enable-prompt-tokens-details \
    --no-enable-log-requests \
    --scheduling-policy priority \
    --enable-auto-tool-choice \
    --tool-call-parser qwen4 \
    --reasoning-parser qwen4 \
    --reasoning-effort-map '{"minimal": "low", "medium": "high", "max": "xhigh"}' \
    ${EXTRA_ARGS:-}
fi

# -------------------------------------------------- vLLM: Muse Glimmer 1.5 --
if [[ "$MODEL" == "glimmer" ]]; then
  # Muse Glimmer 1.5 30B, Meta's QAD-trained NVFP4 checkpoint, on one RTX 3090.
  # architecture/vllm.md "The secondary on GPU 4" is the long version; the venv
  # (setup/setup-vllm-glimmer.sh) is main@0baddc705 + draft PR #75696.
  #
  #   * NVFP4 on SM86 is served weight-only: FP4 Marlin with bf16 activations, no
  #     flag needed (vLLM's recipe for the RTX 4090 runs it the same way).
  #   * --language-model-only: the 1.8B perception encoder is not loaded, which
  #     leaves its ~1.3 GiB to the KV cache. Lloyd sends this slot no images.
  #   * DFlash-2 drafter (meta-models/...-NVFP4-assistant, ~2.8B, W4A16 NVFP4):
  #     drafts a 16-token block in one pass from 5 of the target's hidden layers;
  #     rejection sampling keeps the target's distribution. SPEC_TOKENS=0 turns it
  #     off. vLLM refuses min_p / logit_bias under speculative decoding.
  #   * KV: vLLM's hybrid allocator gives the 39 sliding-window layers the same
  #     share of the pool as the 13 global ones, so the token capacity is about a
  #     quarter of what the global layers alone would hold. FP8 doubles it; the
  #     checkpoint's trained NVFP4 KV (nvfp4_swa_fp8) is Blackwell-only.
  #   * Reasoning cannot be turned off: the template knows low | medium | high |
  #     xhigh (default xhigh) and raises on anything else, so --reasoning-effort-map
  #     folds Lloyd's "none" (finalizer.py) and the other OpenAI names onto the
  #     nearest level.
  #   * Sampling: generation_config.json (temp 1.0, top_p 0.95, top_k 64) is
  #     vLLM's default source, the model card's recommendation.
  if [[ ! -x "$VLLM_VENV/bin/python" ]]; then
    echo "vLLM venv not found at $VLLM_VENV" >&2
    echo "Build it: bash $PROJECT_DIR/setup/setup-vllm-glimmer.sh" >&2
    exit 1
  fi
  for d in "$MODEL_DIR" $( (( SPEC_TOKENS > 0 )) && echo "$DRAFT_DIR" ); do
    if [[ ! -f "$d/config.json" ]]; then
      echo "Model not found at $d" >&2
      echo "Download it first:" >&2
      echo "  hf download meta-models/Muse-Glimmer-1.5-30B-NVFP4 --revision $GLIMMER_REV" >&2
      echo "  hf download meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant --revision $GLIMMER_DRAFT_REV" >&2
      exit 1
    fi
  done
  SPEC_ARGS=()
  if (( SPEC_TOKENS > 0 )); then
    SPEC_ARGS=(--speculative-config "{\"method\": \"dflash\", \"model\": \"$DRAFT_DIR\", \"num_speculative_tokens\": $SPEC_TOKENS}")
  fi
  export FLASHINFER_WORKSPACE_BASE="${FLASHINFER_WORKSPACE_BASE:-$VLLM_VENV}"
  export MAX_JOBS="${MAX_JOBS:-4}"

  echo "==> secondary: Muse Glimmer 1.5 30B NVFP4 on GPU $GPU, port $PORT, ctx $MAX_LEN, kv ${KV_BYTES} B $KV_DTYPE, dflash $SPEC_TOKENS"
  exec "$VLLM_VENV/bin/vllm" serve "$MODEL_DIR" \
    --served-model-name Muse-Glimmer-1.5-30B-NVFP4 secondary \
    --port "$PORT" \
    --host 127.0.0.1 \
    --tensor-parallel-size 1 \
    --language-model-only \
    --max-model-len "$MAX_LEN" \
    --max-num-seqs "$MAX_SEQS" \
    --max-num-batched-tokens 4096 \
    --kv-cache-dtype "$KV_DTYPE" \
    --kv-cache-memory "$KV_BYTES" \
    --generation-config auto \
    --enable-prefix-caching \
    --enable-prompt-tokens-details \
    --no-enable-log-requests \
    --scheduling-policy priority \
    --enable-auto-tool-choice \
    --tool-call-parser muse_glimmer \
    --reasoning-parser muse_glimmer \
    --reasoning-effort-map '{"none": "low", "minimal": "low", "max": "xhigh"}' \
    "${SPEC_ARGS[@]}" \
    ${EXTRA_ARGS:-}
fi

case "$MODEL" in
  lfm2)
    MODEL_DIR="${MODEL_DIR:-$PROJECT_DIR/llm/models/LiquidAI-LFM2.5-2.6B}"
    SERVED="LFM2.5-2.6B"
    # LFM2.5 emits pythonic calls between <|tool_call_start|>/<|tool_call_end|>
    # and always opens with a <think> block. There is no `lfm2` REASONING
    # parser in vLLM 0.28 — deepseek_r1 is the generic <think>...</think>
    # parser and matches this chat template exactly.
    PARSER_ARGS=(--tool-call-parser lfm2 --reasoning-parser deepseek_r1)
    ;;
  qwen35)
    MODEL_DIR="${MODEL_DIR:-$PROJECT_DIR/llm/models/Qwen-Qwen3.5-4B}"
    SERVED="Qwen3.5-4B"
    # Same family conventions as the primary, so the harness needs no changes.
    PARSER_ARGS=(--tool-call-parser qwen3_xml --reasoning-parser qwen3)
    ;;
  *)
    echo "Unknown MODEL='$MODEL' (expected: glimmer | qwen4 | qwen36 | qwen35 | lfm2)" >&2
    exit 2
    ;;
esac

if [[ ! -x "$VLLM_VENV/bin/python" ]]; then
  # #3136's class, off the primary. A venv refusal is read mid-incident, so the
  # route has to be in the refusal: this used to end at "vLLM venv not found" with
  # nothing underneath, and the only "Build it first" line in the file belongs to
  # the LLAMA_SERVER check above, not to this venv. The default is the deleted
  # worker build, so the honest line is its rebuild script — same shape as
  # start-qwen38-flash-next.sh's guard.
  echo "vLLM venv not found at $VLLM_VENV" >&2
  echo "Build it: bash $PROJECT_DIR/setup/setup-vllm-qwen38-flash-next.sh" >&2
  echo "   or set: VLLM_VENV=/path/to/a/venv/qualified/for/$MODEL, then re-run $0" >&2
  exit 1
fi
if [[ ! -f "$MODEL_DIR/config.json" ]]; then
  echo "Model not found at $MODEL_DIR" >&2
  echo "Download it first, e.g.:" >&2
  echo "  hf download LiquidAI/LFM2.5-2.6B --local-dir $MODEL_DIR" >&2
  exit 1
fi

echo "==> secondary: $SERVED on GPU $GPU, port $PORT"
exec "$VLLM_VENV/bin/python" -m vllm.entrypoints.openai.api_server \
  --model "$MODEL_DIR" \
  --served-model-name "$SERVED" secondary \
  --port "$PORT" \
  --host 127.0.0.1 \
  --trust-remote-code \
  --tensor-parallel-size 1 \
  --max-model-len "$MAX_LEN" \
  --max-num-seqs "$MAX_SEQS" \
  --gpu-memory-utilization "$GPU_UTIL" \
  --enable-prefix-caching \
  --enable-prompt-tokens-details \
  --no-enable-log-requests \
  --scheduling-policy priority \
  --enable-auto-tool-choice \
  "${PARSER_ARGS[@]}"
