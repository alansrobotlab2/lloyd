#!/usr/bin/env bash
set -euo pipefail
# vLLM main venv for the SECONDARY slot: Muse Glimmer 1.5 30B (NVFP4, served W4A16
# through Marlin) with its DFlash-2 drafter, on GPU 4, an RTX 3090.
#
#   venv:  ~/lloyd/.venvs/vllm-glimmer-1220 (dated: a rebuild goes to a new path and
#          the previous build stays as the revert target, as with the primary)
#   start: bin/start-secondary.sh, MODEL=glimmer (agent-llm-secondary.conf sets it)
#   model: meta-models/Muse-Glimmer-1.5-30B-NVFP4           @ 10be8b0a
#          meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant @ 29586efd (the drafter)
#          (hf download, see architecture/vllm.md "The secondary on GPU 4")
#
# WHY NVFP4 ON A 3090 (SM86, no FP4 tensor cores)
#   Meta ships two QAD-trained 4-bit schemes. NVFP4 is the one vLLM loads (ModelOpt);
#   the INT4 repo is a packed format "not loaded directly by standard engines". On
#   SM86, modelopt.py serves W4A16_NVFP4 / NVFP4 linears as FP4-weight Marlin with
#   bf16 activations, and the vision encoder's MXFP8 half as MXFP8 Marlin (SM80+). The
#   trained FP4 codes are used as-is; only the FFN activations run at higher precision
#   than trained. Meta measures NVFP4 closer to BF16 than INT4 (1.3% vs 2.0% loss).
#   Not unsloth's UD-Q4_K_XL GGUF: a PTQ re-round of the trained grid (Meta's
#   GETTING_STARTED: ~3% perplexity), and llama.cpp rather than vLLM.
#
# WHY main@0baddc705 + ONE PATCH
#   `MuseGlimmerForConditionalGeneration` is in main (the 1.0 text architecture,
#   which 1.5 shares). Loading the 1.5 NVFP4 checkpoint also needs its quantized
#   `embed_tokens` and quantized vision encoder threaded through `quant_config`, plus
#   the 1.5 `use_ij_pos_encoding` vision change: draft PR vllm-project/vllm#75696
#   (head 6194ca62), one file, vllm/model_executor/models/muse_glimmer.py. 0baddc705
#   (2026-12-17) is that PR's merge base, so the patch applies byte-exact; main has
#   not touched the file since 2026-12-14. Per-commit wheels are cu132 only.
#
#   patches/vllm-pr75696-muse-glimmer-1.5.patch — `diff -u` of the file at the merge
#   base against the PR head. Retire it (and this pin) once #75696 lands.
#
# DFlash-2: `DFlash2DraftModel` is registered in main (qwen3_dflash2), no patch.
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VLLM_VENV="${VLLM_VENV:-$HOME/lloyd/.venvs/vllm-glimmer-1220}"

BASE_SHA="0baddc70506291acb8871dd02b444fe83e13fa4f"
VLLM_PIN="0.36.0rc1.dev259+g0baddc705"
WHEEL_CUDA="${WHEEL_CUDA:-cu132}"
# FlashInfer's JIT-cache index has no cu132 directory (setup-vllm-flash-next-main.sh).
FI_CUDA="${FI_CUDA:-cu130}"
PATCH_FILE="$PROJECT_DIR/setup/patches/vllm-pr75696-muse-glimmer-1.5.patch"

echo "=== vLLM main venv for Muse Glimmer 1.5 (secondary, SM86, NVFP4 via Marlin + DFlash-2) ==="
if [[ -d "$VLLM_VENV" && "${RECREATE:-}" == "1" ]]; then
    echo "RECREATE=1 — removing $VLLM_VENV"; rm -rf "$VLLM_VENV"
fi
if [[ ! -d "$VLLM_VENV" ]]; then
    echo "Creating venv at $VLLM_VENV (Python 3.12)..."
    uv venv "$VLLM_VENV" --python 3.12
fi
PY="$VLLM_VENV/bin/python"
uv pip install pip --python "$PY" >/dev/null

echo ""
echo "=== 1/3 Installing vLLM $VLLM_PIN (per-commit wheel) ==="
"$PY" -m pip install "vllm==$VLLM_PIN" --pre \
    --index-url "https://wheels.vllm.ai/$BASE_SHA/$WHEEL_CUDA" \
    --extra-index-url "https://download.pytorch.org/whl/$WHEEL_CUDA" \
    --extra-index-url https://pypi.org/simple
"$PY" -m pip install -q ninja

# Prebuilt FlashInfer kernels: without them a fresh venv JIT-compiles on first boot
# (the ~45 GiB `cicc` storm behind the 2026-09-17 oomd kill, architecture/vllm.md §8).
FI_VER="$("$PY" -c 'import importlib.metadata as m; print(m.version("flashinfer-python"))')"
echo "=== 1b/3 FlashInfer prebuilt cubins + JIT cache ($FI_VER, $FI_CUDA) ==="
"$PY" -m pip install -q "flashinfer-cubin==$FI_VER" --index-url https://flashinfer.ai/whl/ \
    || echo "  WARN: no flashinfer-cubin $FI_VER on flashinfer.ai — JIT at first boot instead"
"$PY" -m pip install -q "flashinfer-jit-cache==$FI_VER+$FI_CUDA" --index-url "https://flashinfer.ai/whl/$FI_CUDA" \
    || echo "  WARN: no flashinfer-jit-cache $FI_VER+$FI_CUDA — JIT at first boot instead"

echo ""
echo "=== 2/3 Applying $(basename "$PATCH_FILE") ==="
# Refuse rather than skip: without it the 1.5 NVFP4 checkpoint does not load, and a
# venv that installs cleanly but cannot serve its one model is the worse failure.
VLLM_SITE="$("$PY" -c 'import vllm, os; print(os.path.dirname(vllm.__file__))')"
if patch -p1 --forward --dry-run -d "$VLLM_SITE/.." < "$PATCH_FILE" >/dev/null; then
    patch -p1 --forward -d "$VLLM_SITE/.." < "$PATCH_FILE"
    echo "  Applied."
elif patch -p1 --reverse --dry-run -d "$VLLM_SITE/.." < "$PATCH_FILE" >/dev/null; then
    echo "  Already applied."
else
    echo "ERROR: $(basename "$PATCH_FILE") does not apply to vllm $VLLM_PIN" >&2
    exit 1
fi
find "$VLLM_SITE/model_executor/models" -name 'muse_glimmer*.pyc' -delete

echo ""
echo "=== 3/3 Verifying ==="
"$PY" - <<'PYEOF'
import sys
import importlib.metadata as md
fail = []
import torch
print(f"PyTorch:      {torch.__version__}  (cuda {torch.version.cuda})")
if not any(a.startswith("sm_86") or a.startswith("sm_80") for a in torch.cuda.get_arch_list()):
    fail.append(f"no sm_80/sm_86 in torch arch list {torch.cuda.get_arch_list()} — cannot drive a 3090")
import vllm
print(f"vLLM:         {vllm.__version__}")
from vllm.model_executor.models.registry import ModelRegistry
archs = ModelRegistry.get_supported_archs()
for a in ("MuseGlimmerForConditionalGeneration", "DFlash2DraftModel"):
    if a not in archs:
        fail.append(f"{a} not registered")
    else:
        print(f"registered:   {a}")
import vllm.model_executor.models.muse_glimmer as mg
src = open(mg.__file__).read()
if "use_ij_pos_encoding" not in src:
    fail.append("muse_glimmer.py lacks use_ij_pos_encoding — the #75696 patch is not in effect")
else:
    print("patch:        #75696 in effect (use_ij_pos_encoding present)")
for p in ("transformers", "flashinfer-python", "triton", "nvidia-modelopt"):
    try: print(f"  {p}: {md.version(p)}")
    except md.PackageNotFoundError: print(f"  {p}: not installed")
if fail:
    print("\nFAILED:")
    for f in fail: print(f"  - {f}")
    sys.exit(1)
print("\nOK — venv ready.")
PYEOF

MANIFEST="$PROJECT_DIR/setup/$(basename "$VLLM_VENV").versions.txt"
{
    echo "# $(basename "$VLLM_VENV") venv — resolved $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "# rebuild: bash setup/setup-vllm-glimmer.sh"
    echo "# base wheel: vllm==$VLLM_PIN (per-commit, main@${BASE_SHA:0:12}, $WHEEL_CUDA)"
    echo "# patches: $(basename "$PATCH_FILE") (vllm-project/vllm#75696 @ 6194ca62)"
    "$PY" -m pip freeze
} > "$MANIFEST"
echo "Wrote $MANIFEST"
