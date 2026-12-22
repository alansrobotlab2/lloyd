#!/usr/bin/env bash
set -euo pipefail
# vLLM venv for Mistral 5 Nano (NemoChonk-Nano-95B-A7B-Preview) from the
# sojufx NVFP4-expert repack, on the RTX PRO 6000 (sm_120, x86_64).
#
#   venv:   ~/lloyd/.venvs/vllm-nemochonk-1219 (dated; a rebuild goes to a new path)
#   model:  agent-services/llm/models/sojufx-NemoChonk-Nano-95B-A7B-Preview-NVFP4
#           (hf download sojufx/NemoChonk-Nano-95B-A7B-Preview-NVFP4, 62 GiB,
#           Mistral consolidated format: params.json + tekken.json, no config.json)
#   start:  bin/start-nemochonk.sh
#
# WHERE THIS COMES FROM
#   A port of github.com/sojufx/Mistral5-NemoChonk-Nano-NVFP4-DGX-Spark (a Docker
#   recipe for one DGX Spark, GB10 sm_121, aarch64) to a plain venv on this box.
#   Same layers, same pins:
#     torch 2.14.0+cu132
#     Mistral's precompiled vLLM wheel at 5443de9e (the commit Mistral's model card
#       pins; x86_64 build of the same wheel the recipe uses on aarch64)
#     Mistral's fork (github.com/mistral/Mistral5-NemoChonk-Preview) at 16916ca8,
#       Python sources only, laid over the wheel, with the recipe's two diffs:
#       nemochonk-sm121.diff (NVFP4 expert loader, FP8/NVFP4 trunk at load, FP8
#       head, b12x decode MoE, 32K drafter vocab, q2 head hook) and
#       florian-ports.diff (fused GDP kernels, MTP prefill row skip, adaptive top-k)
#     FlashInfer 0.7.6.post1 with Mistral's clamped squared ReLU added to the SM12x
#       CUTLASS NVFP4 fused MoE and to the b12x static kernel
#     the recipe's 2-bit head screen (q2head/), compiled for sm_120a
#
# WHAT IS DIFFERENT FROM THE RECIPE (sm_120 vs sm_121, venv vs image)
#   1. Arch: FLASHINFER_CUDA_ARCH_LIST=12.0a and nvcc -arch=sm_120a (recipe: 12.1a).
#   2. florian-ports gates two Triton prefill fusions (GDP conv-pack, Q/K pack) on
#      is_device_capability(121) exactly; on this card they would silently fall
#      back to the fork's slower path. Widened here to is_device_capability_family(120)
#      — they are plain Triton kernels, and the fallback is what the gate returns
#      anyway. The third 121 gate (an autotune prune in chunk_o.py, a GB10
#      register-spill workaround) is left alone so Triton autotunes on this card.
#      Set NEMO_KEEP_SM121_GATES=1 to skip the widening.
#   3. The patches read tuning files from an absolute /tuning/ (the image's mount).
#      Rewritten to $VLLM_VENV/nemochonk-tuning/, which this script fills; the
#      2-bit head screen (q2-head-g64-v1.pt, ~250 MB) is built there by the start
#      script on first boot.
#   4. CUDA toolkit: /opt/cuda (13.5; the driver is 620 / CUDA 13.5, so the
#      wheel's CUDA 13.2 PTX that GB10's driver 580 refused loads fine here).
#
# Re-runnable: each step skips when its result is already in place.
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VLLM_VENV="${VLLM_VENV:-$HOME/lloyd/.venvs/vllm-nemochonk-1219}"
MODEL_REPO="sojufx/NemoChonk-Nano-95B-A7B-Preview-NVFP4"
MODEL_DIR="${MODEL_DIR:-$PROJECT_DIR/llm/models/sojufx-NemoChonk-Nano-95B-A7B-Preview-NVFP4}"
RECIPE_URL="https://github.com/sojufx/Mistral5-NemoChonk-Nano-NVFP4-DGX-Spark.git"
RECIPE_COMMIT="a91c084f1bbd0d0007f84b5f60ca763584f6fea2"
FORK_URL="https://github.com/mistral/Mistral5-NemoChonk-Preview"
FORK_COMMIT="16916ca8d880553d3fa46e40715654c1b6d2f2c3"
WHEEL_COMMIT="5443de9e975463966b139b7d0432f074b3f0cfc2"
WHEEL_URL="https://wheels.vllm.ai/${WHEEL_COMMIT}/vllm-0.35.0rc1.dev1031%2Bg5443de9e9-cp311-abi3-manylinux_2_28_x86_64.whl"
export CUDA_HOME="${CUDA_HOME:-/opt/cuda}"
export PATH="$CUDA_HOME/bin:$PATH"
# FlashInfer's CUTLASS MoE TUs take several GiB each; the box runs the stack
# beside this build, so keep the parallelism modest.
export MAX_JOBS="${MAX_JOBS:-6}"

SRC="$VLLM_VENV/src"
TUNING_DIR="$VLLM_VENV/nemochonk-tuning"
PY="$VLLM_VENV/bin/python"

echo "=== NemoChonk (Mistral 5 Nano) NVFP4 venv ==="
echo "venv:  $VLLM_VENV"
echo "model: $MODEL_DIR"

# --- 1. venv + torch -----------------------------------------------------------
if [[ ! -x "$PY" ]]; then
    uv venv "$VLLM_VENV" --python 3.12
fi
uv pip install pip ninja --python "$PY" >/dev/null
# FlashInfer's JIT shells out to `ninja` by name; the venv is never activated.
export PATH="$VLLM_VENV/bin:$PATH"
if ! "$PY" -c 'import torch,sys; sys.exit(0 if torch.__version__.startswith("2.14.0") else 1)' 2>/dev/null; then
    uv pip install --python "$PY" \
        --index https://download.pytorch.org/whl/cu132 --index-strategy unsafe-best-match \
        'torch==2.14.0+cu132' 'torchvision==0.29.2' 'torchaudio==2.11.1'
fi

# --- 2. sources: the recipe and Mistral's fork, pinned, patched -------------------
mkdir -p "$SRC"
if [[ ! -d "$SRC/recipe/.git" ]]; then
    git clone -q "$RECIPE_URL" "$SRC/recipe"
fi
git -C "$SRC/recipe" checkout -q --detach "$RECIPE_COMMIT"

if [[ ! -d "$SRC/engine/.git" ]]; then
    mkdir -p "$SRC/engine"
    git -C "$SRC/engine" init -q
    git -C "$SRC/engine" remote add origin "$FORK_URL"
fi
# Shallow: the fork carries vLLM's full history and a plain clone crawls.
git -C "$SRC/engine" fetch -q --depth 1 origin "$FORK_COMMIT"
git -C "$SRC/engine" checkout -q --detach "$FORK_COMMIT"
git -C "$SRC/engine" reset -q --hard "$FORK_COMMIT"
git -C "$SRC/engine" clean -qfd
git -C "$SRC/engine" apply "$SRC/recipe/patches/nemochonk-sm121.diff"
git -C "$SRC/engine" apply "$SRC/recipe/patches/florian-ports.diff"

if [[ "${NEMO_KEEP_SM121_GATES:-0}" != "1" ]]; then
    for f in gdp_prefill_conv_pack.py gdp_prefill_prep.py; do
        p="$SRC/engine/vllm/models/mistral/mistral_large5/nvidia/$f"
        n=$(grep -c 'current_platform.is_device_capability(121)' "$p" || true)
        [[ "$n" == "1" ]] || { echo "ERROR: expected one sm_121 gate in $f, found $n"; exit 1; }
        sed -i 's/current_platform\.is_device_capability(121)/current_platform.is_device_capability_family(120)/' "$p"
        echo "widened sm_121 gate -> sm_12x family: $f"
    done
fi

# /tuning/ -> $TUNING_DIR in every patched source that names it.
mkdir -p "$TUNING_DIR"
mapfile -t tuning_refs < <(grep -rl '/tuning/' "$SRC/engine/vllm" "$SRC/recipe/q2head" || true)
for f in "${tuning_refs[@]}"; do
    sed -i "s#\([\"']\)/tuning/#\1$TUNING_DIR/#g" "$f"
done
if grep -rn "[\"']/tuning/" "$SRC/engine/vllm" "$SRC/recipe/q2head"; then
    echo "ERROR: a /tuning/ reference survived the rewrite"; exit 1
fi
cp "$SRC/recipe/tuning/fp4-modules.json" "$SRC/recipe/tuning/draft-vocab-32768.json" "$TUNING_DIR/"

# --- 3. the wheel + fork requirements, then the fork's sources over the wheel ------
if ! "$PY" -c 'import vllm,sys; sys.exit(0 if "5443de9e" in vllm.__version__ else 1)' 2>/dev/null; then
    uv pip install --python "$PY" \
        --index https://download.pytorch.org/whl/cu132 --extra-index-url https://pypi.org/simple \
        --index-strategy unsafe-best-match \
        -r "$SRC/engine/requirements/cuda.txt" "$WHEEL_URL"
fi
PURELIB="$("$PY" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
cp -a "$SRC/engine/vllm/." "$PURELIB/vllm/"
echo "fork sources laid over $PURELIB/vllm"

# --- 4. FlashInfer: clamped squared ReLU for SM12x NVFP4, then prebuild the MoE ----
export FLASHINFER_WORKSPACE_BASE="$VLLM_VENV"   # JIT cache embeds this path; never rename the venv
export TORCH_CUDA_ARCH_LIST=12.0 FLASHINFER_CUDA_ARCH_LIST=12.0a
FI_CORE="$("$PY" -c 'from importlib.metadata import distribution as d; print(d("flashinfer-python").locate_file("flashinfer/fused_moe/core.py"))')"
if ! grep -q is_sm12x_nvfp4 "$FI_CORE"; then
    "$PY" "$SRC/recipe/scripts/patch-flashinfer.py"
fi
"$PY" -c 'from flashinfer.jit.fused_moe import gen_cutlass_fused_moe_sm120_module; gen_cutlass_fused_moe_sm120_module().build(verbose=False)'
B12X="$("$PY" -c 'from importlib.metadata import distribution as d; print(d("flashinfer-python").locate_file("flashinfer/fused_moe/cute_dsl/blackwell_sm12x/moe_static_kernel.py"))')"
if ! grep -q 'cutlass.Float32(0.0625)' "$B12X"; then
    "$PY" "$SRC/recipe/scripts/patch-flashinfer-b12x.py"
fi

# --- 5. 2-bit head screen package ------------------------------------------------
Q2="$PURELIB/nemo_q2_head"
mkdir -p "$Q2"
cp "$SRC/recipe/q2head/"*.py "$Q2/"
nvcc -O3 -std=c++17 -arch=sm_120a -shared -Xcompiler -fPIC "$SRC/recipe/q2head/screen.cu" -o "$Q2/screen.so"

# --- 6. model -------------------------------------------------------------------
if [[ ! -f "$MODEL_DIR/params.json" ]]; then
    HF_HUB_ENABLE_HF_TRANSFER=1 "$VLLM_VENV/bin/hf" download "$MODEL_REPO" --local-dir "$MODEL_DIR"
fi

# --- 7. verify ------------------------------------------------------------------
"$PY" - "$MODEL_DIR" <<'PYEOF'
import json, sys, torch, vllm, flashinfer
from importlib.metadata import version
d = sys.argv[1]
p = json.load(open(f"{d}/params.json"))
print("torch", torch.__version__, "| vllm", vllm.__version__, "| flashinfer", version("flashinfer-python"))
print("cuda ok:", torch.cuda.is_available(), "| params: dim", p["dim"], "layers", p["n_layers"],
      "experts", p["moe"]["num_experts"], "mtp depth", p["mtp"]["depth"])
import vllm.models.mistral.mistral_large5.nvidia.gdp_decode_triton  # florian port present
import nemo_q2_head  # noqa
print("OK")
PYEOF
echo "done: VLLM_VENV=$VLLM_VENV bin/start-nemochonk.sh"
