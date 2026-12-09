#!/usr/bin/env bash
set -euo pipefail
# vLLM main venv for the SECONDARY slot: Qwen4-35B-A3B (W4A16) on GPU 4, an RTX 3090.
#
#   venv:  ~/lloyd/.venvs/vllm-qwen4-moe-1208 (dated: a rebuild goes to a new path
#          and the previous build stays as the revert target, as with the primary)
#   start: bin/start-secondary.sh, MODEL=qwen4 (agent-llm-secondary.conf sets it)
#   model: ultimaterex/Qwen4-35B-A3B-W4A16-AutoRound @ 996e6ed2 (hf download, see
#          architecture/vllm.md "The secondary on GPU 4")
#
# WHY A MAIN WHEEL AND NOT v0.35.0
#   Qwen4-35B-A3B is `Qwen4MoeForConditionalGeneration`. Upstream support is PR
#   #71659, merged to main 2026-12-04; the v0.35.0 release (2026-12-08) was cut
#   from a branch that diverged before it and does not register the class. The
#   primary's -1202 venv (main@44693d5111df) predates it too.
#
# WHY f3f8f016d7b1 (main, 2026-12-08)
#   The last commit touching vllm/models/qwen4_exp on the NVIDIA side when this
#   was pinned. On the way it carries, for an SM86 card:
#     #71659  Qwen4 MoE (the model)
#     #71748  BUGFIX reject the FP8 QSA indexer cache below SM89 (a 3090 is SM86)
#     #72080  split-K Triton HC down+SiLU for decode batches on SM8x
#     #71846  transformers floor 5.18.0
#   Per-commit wheels are published for cu132 only.
#
# NO PATCHES. The checkpoint's README mounts a patched mtp.py over vLLM's so the
# MTP drafter fits on 24 GB; this venv does not carry it, and the launcher runs
# without speculative decode (~129 tok/s single stream upstream, against ~180 with
# MTP). Adopting MTP is a measured follow-up, not a default.
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VLLM_VENV="${VLLM_VENV:-$HOME/lloyd/.venvs/vllm-qwen4-moe-1208}"

BASE_SHA="f3f8f016d7b1830127b03bf77dcc6294577a914a"
VLLM_PIN="0.35.0rc1.dev487+gf3f8f016d"
WHEEL_CUDA="${WHEEL_CUDA:-cu132}"
# FlashInfer's JIT-cache index has no cu132 directory (setup-vllm-flash-next-main.sh).
FI_CUDA="${FI_CUDA:-cu130}"

echo "=== vLLM main venv for Qwen4-35B-A3B (secondary, SM86, disk-offloaded n-gram table) ==="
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
echo "=== 1/2 Installing vLLM $VLLM_PIN (per-commit wheel) ==="
"$PY" -m pip install "vllm==$VLLM_PIN" --pre \
    --index-url "https://wheels.vllm.ai/$BASE_SHA/$WHEEL_CUDA" \
    --extra-index-url "https://download.pytorch.org/whl/$WHEEL_CUDA" \
    --extra-index-url https://pypi.org/simple
"$PY" -m pip install -q ninja

# Prebuilt FlashInfer kernels: without them a fresh venv JIT-compiles on first boot
# (the ~45 GiB `cicc` storm behind the 2026-09-17 oomd kill, architecture/vllm.md §8).
FI_VER="$("$PY" -c 'import importlib.metadata as m; print(m.version("flashinfer-python"))')"
echo "=== 1b/2 FlashInfer prebuilt cubins + JIT cache ($FI_VER, $FI_CUDA) ==="
"$PY" -m pip install -q "flashinfer-cubin==$FI_VER" --index-url https://flashinfer.ai/whl/ \
    || echo "  WARN: no flashinfer-cubin $FI_VER on flashinfer.ai — JIT at first boot instead"
"$PY" -m pip install -q "flashinfer-jit-cache==$FI_VER+$FI_CUDA" --index-url "https://flashinfer.ai/whl/$FI_CUDA" \
    || echo "  WARN: no flashinfer-jit-cache $FI_VER+$FI_CUDA — JIT at first boot instead"

echo ""
echo "=== 2/2 Verifying ==="
"$PY" - <<'PYEOF'
import dataclasses, sys
import importlib.metadata as md
fail = []
import torch
print(f"PyTorch:      {torch.__version__}  (cuda {torch.version.cuda})")
if not any(a.startswith("sm_86") or a.startswith("sm_80") for a in torch.cuda.get_arch_list()):
    fail.append(f"no sm_80/sm_86 in torch arch list {torch.cuda.get_arch_list()} — cannot drive a 3090")
import vllm
print(f"vLLM:         {vllm.__version__}")
from vllm.model_executor.models.registry import ModelRegistry
if "Qwen4MoeForConditionalGeneration" not in ModelRegistry.get_supported_archs():
    fail.append("Qwen4MoeForConditionalGeneration not registered — the pin predates #71659")
else:
    print("Qwen4 MoE:    registered (#71659)")
try:
    from vllm.config import EngramConfig
    fields = {f.name for f in dataclasses.fields(EngramConfig)}
    if "disk_offload" not in fields:
        fail.append(f"EngramConfig has no disk_offload: {sorted(fields)}")
    else:
        print("n-gram table: EngramConfig.disk_offload present (#59958)")
except Exception as e:
    fail.append(f"EngramConfig missing: {e}")
for p in ("transformers", "flashinfer-python", "triton", "compressed-tensors"):
    try: print(f"  {p}: {md.version(p)}")
    except md.PackageNotFoundError: print(f"  {p}: MISSING")
if fail:
    print("\nFAILED:")
    for f in fail: print(f"  - {f}")
    sys.exit(1)
print("\nOK — venv ready.")
PYEOF

MANIFEST="$PROJECT_DIR/setup/$(basename "$VLLM_VENV").versions.txt"
{
    echo "# $(basename "$VLLM_VENV") venv — resolved $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "# rebuild: bash setup/setup-vllm-qwen4-moe.sh"
    echo "# base wheel: vllm==$VLLM_PIN (per-commit, main@${BASE_SHA:0:12}, $WHEEL_CUDA)"
    echo "# patches: none"
    "$PY" -m pip freeze
} > "$MANIFEST"
echo "Wrote $MANIFEST"
