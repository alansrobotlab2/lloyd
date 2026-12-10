#!/usr/bin/env bash
# Qwen4-35B-A3B official FP8 on GPU 1 (RTX PRO 6000), private port 8196. usage: night_qwen4fp8.sh <arm>...
cd "$(dirname "$0")"
V=/home/alansrobotlab/lloyd/.venvs/vllm-qwen4-moe-1208
M=$(ls -d ~/.cache/huggingface/hub/models--Qwen--Qwen4-35B-A3B-FP8/snapshots/* | head -1)
if ! curl -s -m 3 localhost:8196/v1/models | grep -q Qwen4-35B-A3B-FP8; then
  P=$(ss -ltnpH 'sport = :8196' | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2)
  if [ -n "$P" ]; then kill -TERM "$P"; for i in $(seq 1 90); do kill -0 "$P" 2>/dev/null || break; sleep 2; done; fi
  ss -ltnH 'sport = :8196' | grep -q . && { echo "PORT 8196 STILL HELD"; exit 1; }
  for i in $(seq 1 60); do [ "$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -i 1)" -lt 2000 ] && break; sleep 5; done
  [ "$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -i 1)" -lt 2000 ] || { echo "GPU 1 NOT FREE"; exit 1; }
  export PATH="$V/bin:/opt/cuda/bin:$PATH" LD_LIBRARY_PATH="/usr/lib:/opt/cuda/targets/x86_64-linux/lib:/opt/cuda/lib64" CUDA_HOME=/opt/cuda
  export CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES=1 PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
  export FLASHINFER_WORKSPACE_BASE=$V MAX_JOBS=4 VLLM_ENGINE_READY_TIMEOUT_S=3600
  setsid nohup "$V/bin/vllm" serve "$M" --served-model-name Qwen4-35B-A3B-FP8 primary --port 8196 --host 127.0.0.1 \
    --trust-remote-code --tensor-parallel-size 1 --max-model-len 262144 --max-num-seqs 8 \
    --kv-cache-dtype fp8 --gpu-memory-utilization 0.90 --limit-mm-per-prompt '{"image": 0, "video": 0}' \
    --enable-prefix-caching --enable-prompt-tokens-details --no-enable-log-requests --scheduling-policy priority \
    --enable-auto-tool-choice --tool-call-parser qwen4 --reasoning-parser qwen4 \
    --reasoning-effort-map '{"minimal": "low", "medium": "high", "max": "xhigh"}' \
    --speculative-config "${SPEC:-{\"method\":\"mtp\",\"num_speculative_tokens\":3,\"index_share_for_mtp_iteration\":true}}" \
    > night-qwen4fp8-engine.log 2>&1 &
  for i in $(seq 1 360); do curl -sf -m 3 localhost:8196/health >/dev/null && break; pgrep -f "vllm serve.*--port 8196" >/dev/null || break; sleep 5; done
  curl -sf -m 3 localhost:8196/health >/dev/null || { echo "QWEN4 FP8 DID NOT BOOT"; grep -iE "error|Traceback|OOM|out of memory" night-qwen4fp8-engine.log | tail -15; tail -15 night-qwen4fp8-engine.log; exit 1; }
  curl -s localhost:8196/v1/models | grep -q Qwen4-35B-A3B-FP8 || { echo "WRONG ENGINE ON 8196"; exit 1; }
  echo "qwen4 fp8 up"; grep -E "GPU KV cache size|Model loading took" night-qwen4fp8-engine.log | cut -c1-200
  nvidia-smi --query-gpu=memory.used --format=csv,noheader -i 1
  PROBE_MODEL=primary ~/lloyd/.venvs/lloyd/bin/python probe_thinking.py http://127.0.0.1:8196 2>&1 | cut -c1-100 > probe-qwen4fp8.txt; grep -c " ok " probe-qwen4fp8.txt
  ~/lloyd/.venvs/lloyd/bin/python sweep.py 8196 primary && cp sweep-primary.json sweep-qwen4-fp8.json
  BENCH_BASE=http://127.0.0.1:8196 BENCH_MODEL=primary ~/lloyd/.venvs/lloyd/bin/python compare.py qwen4-fp8 262144 | grep -E "prefill|maxctx|wrote" | cut -c1-220
fi
export LCB_MAXTOK=200000 LCB_LABEL=qwen4-fp8
for arm in "$@"; do
  ~/lloyd/.venvs/lloyd/bin/python lcb_gen.py 8196 primary 8 $arm
  python3 lcb_eval.py lcb-gen-qwen4-fp8-$arm.jsonl
done
