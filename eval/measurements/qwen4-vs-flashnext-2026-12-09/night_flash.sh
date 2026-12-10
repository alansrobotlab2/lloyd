#!/usr/bin/env bash
# Flash-Next on GPU 1, private port 8196, production launch settings. usage: night_flash.sh <arm>...
cd "$(dirname "$0")"
if ! curl -sf -m 3 localhost:8196/health >/dev/null; then
  ( cd ~/lloyd/agent-services && PORT=8196 VLLM_VENV=/home/alansrobotlab/lloyd/.venvs/vllm-flash-next-main-1202 LM_HEAD_FP8=1 KV_CACHE_DTYPE=fp8 \
    MAX_NUM_BATCHED_TOKENS=4096 LONG_PREFILL_TOKEN_THRESHOLD=2048 KV_CACHE_MEMORY_BYTES=15569256448 LANGUAGE_MODEL_ONLY=0 MM_IMAGES_PER_PROMPT=20 \
    setsid nohup bash bin/start-qwen38-flash-next.sh > "$OLDPWD/night-flash-engine.log" 2>&1 & )
  for i in $(seq 1 180); do curl -sf -m 3 localhost:8196/health >/dev/null && break; sleep 5; done
  curl -sf -m 3 localhost:8196/health >/dev/null || { echo "FLASH-NEXT DID NOT BOOT"; tail -30 night-flash-engine.log; exit 1; }
  echo "flash-next up: $(curl -s localhost:8196/v1/models | head -c 200)"
fi
export LCB_MAXTOK=200000 LCB_LABEL=flashnext
for arm in "$@"; do
  ~/lloyd/.venvs/lloyd/bin/python lcb_gen.py 8196 primary 8 $arm
  python3 lcb_eval.py lcb-gen-flashnext-$arm.jsonl
done
