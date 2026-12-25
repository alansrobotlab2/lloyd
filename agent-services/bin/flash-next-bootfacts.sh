#!/usr/bin/env bash
# Pull the facts that decide an A/B arm out of one engine boot's log.
#
# These are the lines that say what the engine ACTUALLY did, as opposed to what
# the command line asked for: which NVFP4 MoE kernel the oracle picked, which
# GDN prefill kernel resolved, how much KV the profiler ended up with, and what
# the memory profiler says is still on the table. A config change that silently
# fell back to the previous kernel looks identical in the throughput numbers to
# one that did nothing, so read this before believing an arm.
set -uo pipefail
LOG="${1:-${LLOYD_DATA:-$HOME/lloyd-data}/logs/services/agent-llm-primary.log}"

echo "=== boot facts: $LOG ==="
grep -a -E \
  "non-default args|NvFp4 MoE backend|GDN prefill kernel|GDN decode kernel|\
Using .*attention backend|GPU KV cache size|Maximum concurrency|Available KV cache memory|\
Free memory on device|Model loading took|init engine|autotune|top-p & top-k|\
Chunked prefill is enabled|speculator|Fused multi-step|kv_cache_memory" "$LOG" \
  | grep -a -v -E "PleOffloadWorker|Received request|Avg prompt" \
  | tail -20 \
  | sed -E 's/^\(([A-Za-z]+) pid=[0-9]+\) //' \
  | cut -c1-400

echo
echo "=== errors/warnings this boot ==="
grep -a -E "ERROR|Traceback|does not support|Falling back|falling back|not supported|CUDA out of memory" "$LOG" \
  | grep -a -v -E "Received request" | tail -12 | cut -c1-300

# === regression asserts, THIS boot only ===
# Everything above is for reading; this is for failing. The 2026-09-10 cutover
# to FP8 KV (a 692,263-token pool where BF16 held 398,175, and 3200-token
# pages) is what fixed the 09-09 stall, so a boot that quietly lands back on
# BF16 — a reverted conf, a dropped KV_CACHE_DTYPE, the old venv — serves
# perfectly well while undoing it. 2026-09-06 is the precedent: an automod
# rollback reverted the secondary's launcher under the same alias and port.
#
# Scoped to the last boot, and every assert is read from that boot's slice
# only. A boot is one engine init. The Qwen launcher prints "A/B config:" once
# per invocation, right before exec (the rule flash-next-run-arm.sh slices
# on); the NemoChonk launcher prints no such line, so its boots are delimited
# by the engine's own lines. A boot's slice runs from its start marker to the
# next boot's start marker, and no assert re-greps the whole file — so values
# from an earlier engine's boot can never answer for this one (#5404: a
# NemoChonk boot after a Qwen boot used to read the Qwen boot's
# limit_mm_per_prompt and lm_head rows and pass on another engine's values).
#
# Boot start markers, one awk pass:
#   - every "A/B config:" line starts a boot (Qwen launcher);
#   - a "non-default args" line starts a boot once the current boot has
#     progressed past its args line (it has logged its engine init or its KV
#     pool) — within one boot the args line precedes the init line, so an
#     args line arriving after that progress belongs to a later boot whose
#     own A/B config: marker was cut by logrotate;
#   - an "Initializing a V1 LLM engine" line starts a boot once the current
#     boot already logged an init line — one engine init per boot, so a
#     second init line is a later boot even when its args line and A/B config:
#     marker were both rotated away.
# A file with no markers at all is one boot starting at line 1.
#
# For a deliberate arm: EXPECT_KV_DTYPE= (empty) skips the dtype check and
# EXPECT_KV_POOL_MIN=0 skips the size check.
#
# Image input (#1420, Qwen-launcher boots): the boot's own `non-default args`
# must carry a non-zero `limit_mm_per_prompt` image count. A deliberate
# text-only arm (LANGUAGE_MODEL_ONLY=1) passes with EXPECT_IMAGE_INPUT= (empty).
# When the boot has no "A/B config:" marker of its own AND its own args carry
# no limit_mm_per_prompt — the NemoChonk launcher sets no marker and its args
# carry none even though the engine serves images — the image and lm_head
# asserts are not verifiable from this boot's log: the script says so and
# names GET /api/models/identity image_status (the identity sweep) as the live
# image-input guard instead of failing or borrowing an earlier boot's args
# (#5404). A boot with no marker but with its own limit_mm_per_prompt still
# asserts image input from those own args.
# FP8 lm_head (2026-12-02): when the launcher says lm_head_fp8=1, the loader's
# backend table must put the target head on an FP8 kernel. A build without
# vLLM #70214 accepts the --quantization-config target and leaves the head on
# BF16 — the speed is gone and nothing else in the log says so. Without an
# A/B config: marker there is no lm_head_fp8 flag to assert on.
# Exit status: 0 ok, 1 regression, 2 the boot has not logged its KV pool yet.
EXPECT_KV_DTYPE="${EXPECT_KV_DTYPE-fp8}"
EXPECT_KV_POOL_MIN="${EXPECT_KV_POOL_MIN-600000}"
EXPECT_IMAGE_INPUT="${EXPECT_IMAGE_INPUT-1}"

# Boot segmentation, one awk pass over the log.
mapfile -t _starts < <(awk '
  BEGIN { n=0; prog=0; has_init=0 }
  /^A\/B config:/ { starts[n++]=NR; prog=0; has_init=0; next }
  /non-default args:/ {
    if (prog) { starts[n++]=NR; prog=0; has_init=0 }
    next
  }
  /Initializing a V1 LLM engine/ {
    if (has_init) { starts[n++]=NR; prog=0; has_init=0 }
    has_init=1; prog=1
    next
  }
  /GPU KV cache size/ { prog=1 }
  END { for (i=0; i<n; i++) print starts[i] }
' "$LOG")
if [[ ${#_starts[@]} -eq 0 ]]; then
  _starts=(1)
fi
start=${_starts[$(( ${#_starts[@]} - 1 ))]}
next_start=""
for s in "${_starts[@]}"; do
  if [[ "$s" -gt "$start" ]]; then next_start="$s"; break; fi
done
if [[ -n "$next_start" ]]; then
  boot=$(sed -n "${start},$((next_start - 1))p" "$LOG")
else
  boot=$(tail -n "+$start" "$LOG")
fi
args_line=$(printf '%s\n' "$boot" | grep -a -m1 'non-default args')
images=$(printf '%s\n' "$args_line" | grep -o -E "'limit_mm_per_prompt': \{[^}]*'image': [0-9]+" \
  | grep -o -E '[0-9]+$')
has_marker=$(printf '%s\n' "$boot" | grep -ac '^A/B config:')
# The Qwen-only image and lm_head asserts are scoped off when the boot has no
# A/B config: marker of its own and no limit_mm_per_prompt in its own args:
# there is nothing in this boot's log to verify them from, and the identity
# sweep's image_status is the live image-input guard (#5404). grep -c, not -q:
# -q exits on the first match and printf then dies with SIGPIPE, which
# pipefail turns into a failed condition even though grep matched.
scoped_off=0
if [[ "$has_marker" -eq 0 && -z "$images" ]]; then
  scoped_off=1
fi
dtype=$(printf '%s\n' "$boot" | grep -a -m1 'Initializing a V1 LLM engine' \
  | grep -o -E 'kv_cache_dtype=[A-Za-z0-9_]+' | head -1 | cut -d= -f2)
pool=$(printf '%s\n' "$boot" | grep -a -o -E 'GPU KV cache size: [0-9,]+ tokens' \
  | tail -1 | grep -o -E '[0-9,]+' | tr -d ,)
lm_only=$(printf '%s\n' "$boot" | grep -a -m1 '^A/B config:' \
  | grep -o -E 'lm_only=[0-9]+' | cut -d= -f2)
head_fp8=$(printf '%s\n' "$boot" | grep -a -m1 '^A/B config:' \
  | grep -o -E 'lm_head_fp8=[0-9]+' | cut -d= -f2)
# vLLM's backend table rows end in a carriage return, so the anchor allows any
# trailing whitespace, \r included.
head_kernel=$(printf '%s\n' "$boot" | grep -a -E '\| *language_model\.lm_head[[:space:]]*$' \
  | head -1 | awk -F'|' '{gsub(/^[ \r]+|[ \r]+$/, "", $3); print $3}')

echo
echo "=== regression asserts (boot from log line $start) ==="
if [[ -z "$pool" ]]; then
  echo "INCOMPLETE: this boot has not logged 'GPU KV cache size' yet"
  exit 2
fi
rc=0
if [[ -n "$EXPECT_KV_DTYPE" ]]; then
  if [[ "$dtype" == "$EXPECT_KV_DTYPE"* ]]; then
    echo "ok    kv_cache_dtype=$dtype"
  else
    echo "FAIL  kv_cache_dtype=${dtype:-<not logged>}, expected $EXPECT_KV_DTYPE" \
         "— check KV_CACHE_DTYPE/VLLM_VENV in supervisor/conf.d/agent-llm-primary.conf"
    rc=1
  fi
fi
if [[ "$EXPECT_KV_POOL_MIN" -gt 0 ]]; then
  if [[ "$pool" -ge "$EXPECT_KV_POOL_MIN" ]]; then
    echo "ok    GPU KV cache size $pool tokens (>= $EXPECT_KV_POOL_MIN)"
  else
    echo "FAIL  GPU KV cache size $pool tokens, expected >= $EXPECT_KV_POOL_MIN" \
         "(FP8 production: 692263; BF16: 398175)"
    rc=1
  fi
fi
if [[ "$scoped_off" -eq 1 ]]; then
  note_boot="boot"
  if printf '%s\n' "$args_line" | grep -aq 'NemoChonk'; then
    note_boot="NemoChonk boot"
  fi
  echo "note  $note_boot: no A/B config: marker and no limit_mm_per_prompt in its own args —" \
       "the image-input and lm_head asserts are not verifiable from this boot's log;" \
       "the live image-input guard is GET /api/models/identity image_status (the identity sweep)"
else
  if [[ -n "$EXPECT_IMAGE_INPUT" ]]; then
    if [[ "${images:-0}" -gt 0 ]]; then
      echo "ok    image input: limit_mm_per_prompt image=$images"
    else
      echo "FAIL  no image input this boot (limit_mm_per_prompt image=${images:-<not set>}," \
           "lm_only=${lm_only:-?}) but models.primary.supports_vision is true — check" \
           "LANGUAGE_MODEL_ONLY=0/MM_IMAGES_PER_PROMPT in supervisor/conf.d/agent-llm-primary.conf"
      rc=1
    fi
  fi
  if [[ "$head_fp8" == "1" ]]; then
    if [[ "$head_kernel" == *FP8* || "$head_kernel" == *Fp8* ]]; then
      echo "ok    lm_head on $head_kernel (LM_HEAD_FP8=1)"
    else
      echo "FAIL  LM_HEAD_FP8=1 but lm_head runs on ${head_kernel:-<not logged>} —" \
           "the build lacks vLLM #70214 or the target did not match"
      rc=1
    fi
  fi
fi
exit $rc
