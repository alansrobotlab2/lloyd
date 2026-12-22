#!/usr/bin/env bash
# Mistral 5 Nano (NemoChonk-Nano-95B-A7B-Preview) on GPU 1 (RTX PRO 6000, sm_120),
# from the sojufx NVFP4-expert repack, through Mistral's vLLM fork + the recipe's
# patches. Venv: setup/setup-vllm-nemochonk.sh. The primary slot's engine since
# 2026-12-21: agent-llm-primary.conf runs start-nemochonk-primary.sh, which
# starts this script on :8098 behind the compat proxy on :8096 (see
# "LLOYD COMPATIBILITY" below). Run by hand it serves :8098 with no proxy.
#
# Defaults differ from the recipe's GB10 production setup in three knobs, on
# measurement (2026-12-19, this card, Lloyd stopped, bench-flash-next.py with
# reasoning_effort=low in place of chat_template_kwargs; recipe eval/checks.py
# bench for code/prose):
#
#   arm (all: FP8 head + q2 screen, b12x, 32K drafter vocab, GDP_FAST)
#                              decode c1  conc4  conc8  prefill 37k/110k  MTP len
#   nvfp4 trunk, adaptive, MTP=0   176    469    778    24.7k / 21.5k      -
#   nvfp4 trunk, adaptive, MTP=1   227    606    852    24.5k / 20.8k     1.64
#   nvfp4 trunk, adaptive, MTP=2   250    643   1067    24.2k / 20.6k     2.01
#   nvfp4 trunk, adaptive, MTP=3   260    654   1045    23.9k / 20.5k     2.18
#   fp8 trunk, full top-10, MTP=1  228    581    955    21.3k / 18.4k     1.64
#   fp8 trunk, full top-10, MTP=2  247    601   1020    21.1k / 18.3k     2.01  <- default
#   (Qwen3.8-Flash-Next primary, -1202 + FP8 head: 224 / 623 / - , ~9.5k prefill)
#
#   TRUNK=fp8 TOPK=full: the recipe's mixed NVFP4 trunk costs +2.5% perplexity
#     and 2.3x the KL of FP8 (its Quality table) and adaptive top-k changes the
#     routing; on GB10 they bought ~35%, on this card ~1-4% decode, ~12% prefill.
#   MTP=2: GB10 is bandwidth-bound and depth 1 won there; this card has the
#     headroom to verify a second draft (position-2 acceptance ~0.32-0.38).
#     Depth 3 adds ~4% at one stream and loses at 8; position 3 accepts ~0.15-0.19.
#   KV pool at GPU_MEMORY_UTILIZATION=0.90: 4.0M tokens (weights 58.5 GiB).
#   Needles 5/5 at 65k, 131k, 261k, 544k, 981k (MAX_MODEL_LEN=1048576; the
#   981k prompt took 145 s). First boot after a venv build: 971 s (JIT); warm: 55-65 s.
#
# Every knob is the recipe's, same name:
#   TRUNK=nvfp4|fp8  FP8_HEAD=1|0  Q2_HEAD=1|0  B12X=1|0  MTP=0..3
#   DRAFT_VOCAB=1|0  GDP_FAST=1|0  TOPK=adaptive|full
# plus PORT (8098), MAX_MODEL_LEN (262144), MAX_NUM_SEQS (8),
# GPU_MEMORY_UTILIZATION (0.90), DRY_RUN=1. Extra args pass through to vllm serve.
# SAMPLING (the model card's recommendation, applied as the server default; a
# request that names its own temperature/top_p/min_p keeps it — Lloyd's harness
# names none): '{"temperature":1.0,"top_p":1.0,"min_p":0.005}'. SAMPLING= off.
#
# LLOYD COMPATIBILITY (why the slot runs nemochonk-compat-proxy.py in front)
#   Through the Mistral tokenizer path the server rejects `chat_template_kwargs`
#   with HTTP 400 (Lloyd sends `enable_thinking` from several callers), accepts
#   `reasoning_effort` only as low|high|max, and renders replayed
#   `reasoning`/`reasoning_content` back into the prompt (the harness carries
#   reasoning back under both keys by design). Reasoning cannot be switched off.
#   The proxy rewrites each of these per request; its header lists them.
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VLLM_VENV="${VLLM_VENV:-$HOME/lloyd/.venvs/vllm-nemochonk-1219}"
MODEL_DIR="${MODEL_DIR:-$PROJECT_DIR/llm/models/sojufx-NemoChonk-Nano-95B-A7B-Preview-NVFP4}"
TUNING_DIR="$VLLM_VENV/nemochonk-tuning"
PY="$VLLM_VENV/bin/python"

TRUNK="${TRUNK:-fp8}"
FP8_HEAD="${FP8_HEAD:-1}"
Q2_HEAD="${Q2_HEAD:-1}"
B12X="${B12X:-1}"
MTP="${MTP:-2}"
DRAFT_VOCAB="${DRAFT_VOCAB:-1}"
GDP_FAST="${GDP_FAST:-1}"
TOPK="${TOPK:-full}"
PORT="${PORT:-8098}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-262144}"
MAX_NUM_SEQS="${MAX_NUM_SEQS:-8}"
GPU_MEMORY_UTILIZATION="${GPU_MEMORY_UTILIZATION:-0.90}"
SAMPLING="${SAMPLING-{\"temperature\":1.0,\"top_p\":1.0,\"min_p\":0.005\}}"

[[ -x "$PY" ]] || { echo "venv missing: run setup/setup-vllm-nemochonk.sh"; exit 1; }
[[ -f "$MODEL_DIR/params.json" ]] || { echo "model missing at $MODEL_DIR"; exit 1; }

# GPU 1 by PCI order — without CUDA_DEVICE_ORDER the runtime reorders by
# capability and "1" is a 3090 (see start-qwen38-flash-next.sh). Never inherit
# CUDA_VISIBLE_DEVICES: the desktop session exports 0 (the hyprland hl.env pin),
# and a launcher run from a terminal landed on the display 3090.
export CUDA_DEVICE_ORDER=PCI_BUS_ID
export CUDA_VISIBLE_DEVICES=1
export CUDA_HOME="${CUDA_HOME:-/opt/cuda}"
export PATH="$VLLM_VENV/bin:$CUDA_HOME/bin:$PATH"
export FLASHINFER_WORKSPACE_BASE="$VLLM_VENV"   # JIT cache embeds this path
export MAX_JOBS="${MAX_JOBS:-8}"
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
export NEMO_TRUNK="$TRUNK" NEMO_FP8_HEAD="$FP8_HEAD" NEMO_CALIBRATE=0 NEMO_B12X_DECODE="$B12X"

if [[ "$Q2_HEAD" == 1 && "$FP8_HEAD" == 1 ]]; then
  q2_file="$TUNING_DIR/q2-head-g64-v1.pt"
  if [[ ! -s "$q2_file" ]]; then
    echo "building the 2-bit head screen in $TUNING_DIR (one time, ~1 minute)"
    q2_pkg="$("$PY" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')/nemo_q2_head"
    (cd "$q2_pkg" && "$PY" make_q2_head.py "$MODEL_DIR" "$q2_file")
  fi
  export NEMO_Q2_HEAD=1 NEMO_Q2_MARGIN=10
fi
if [[ "$GDP_FAST" == 1 ]]; then
  export VLLM_ML5_FAST_GDP_DECODE=1 VLLM_ML5_GDP_DECODE_FUSE_GATES=1 VLLM_ML5_GDP_PREFILL_PACK_QK=1 \
         VLLM_ML5_GDP_FLA_PREFILL_CHECKPOINT=1 VLLM_ML5_GDP_PREFILL_FUSE=1 VLLM_ML5_GDP_PREFILL_ZERO_COPY=1 \
         VLLM_ML5_GDP_PREFILL_CONV_PACK=1 VLLM_PARSER_DROP_INFO_CACHE=1 VLLM_ML5_MTP_SLICE_ROWS=1
fi
if [[ "$TOPK" == adaptive ]]; then
  export VLLM_ML5_MOE_ADAPTIVE_TOPK=1 VLLM_ML5_MOE_TOPK_MIN=6 VLLM_ML5_MOE_TOPK_CUM_MASS=0.90 \
         VLLM_ML5_MOE_ADAPTIVE_EXCLUDE_LAYERS=0,1,27
fi
GEN_ARGS=()
[[ -n "$SAMPLING" ]] && GEN_ARGS=(--override-generation-config "$SAMPLING")
SPEC_ARGS=()
if [[ "$MTP" != 0 ]]; then
  SPEC_ARGS=(--speculative-config "{\"method\":\"mtp\",\"num_speculative_tokens\":$MTP}")
  if [[ "$DRAFT_VOCAB" == 1 ]]; then export NEMO_DRAFT_VOCAB="$TUNING_DIR/draft-vocab-32768.json"; fi
fi

echo "nemochonk: trunk=$TRUNK fp8_head=$FP8_HEAD q2=$Q2_HEAD b12x=$B12X mtp=$MTP draft_vocab=$DRAFT_VOCAB" \
     "gdp_fast=$GDP_FAST topk=$TOPK max_len=$MAX_MODEL_LEN seqs=$MAX_NUM_SEQS mem=$GPU_MEMORY_UTILIZATION port=$PORT"

CMD=("$PY" -m vllm.entrypoints.cli.main serve "$MODEL_DIR"
  --served-model-name NemoChonk-Nano-95B-A7B-nvfp4 primary nemochonk
  --host 127.0.0.1 --port "$PORT"
  --scheduling-policy priority
  --tokenizer-mode mistral --config-format mistral --load-format mistral
  --reasoning-parser mistral --tool-call-parser mistral --enable-auto-tool-choice
  --moe-backend flashinfer_cutlass --dtype bfloat16
  --max-num-seqs "$MAX_NUM_SEQS" --max-model-len "$MAX_MODEL_LEN"
  --gpu-memory-utilization "$GPU_MEMORY_UTILIZATION"
  --enable-prompt-tokens-details --no-enable-log-requests
  --mm-encoder-attn-backend TORCH_SDPA
  "${GEN_ARGS[@]}" "${SPEC_ARGS[@]}" "$@")

if [[ "${DRY_RUN:-0}" == "1" ]]; then printf '%q ' "${CMD[@]}"; echo; exit 0; fi
exec "${CMD[@]}"
