#!/usr/bin/env bash
# The primary slot's launcher while NemoChonk Nano serves it (since 2026-12-21):
# the engine on :8098 and the compat proxy on :8096, as ONE supervisord program,
# `agent-llm-primary`.
#
#   Lloyd -> :8096  nemochonk-compat-proxy.py  ->  :8098  start-nemochonk.sh (vLLM)
#
# Lloyd's callers were written against Qwen-on-vLLM and send things the Mistral
# tokenizer path refuses (`chat_template_kwargs`, replayed reasoning, long tool
# ids — the proxy's header lists every rewrite). The proxy passes `/health`,
# `/v1/models` and `/metrics` through untouched, so the round CLI's health wait,
# the identity check and the KV gate all read the real engine on :8096.
#
# WHY ONE PROGRAM AND NOT TWO
#   Everything that manages the primary knows one name and one port:
#   `round restart --only agent-llm-primary` stops the program, rereads its conf,
#   starts it and waits on :8096/health; Mission Control's GPU power does the
#   same. A proxy that was its own program would keep :8096 across that stop —
#   and a rollback to Qwen, which binds :8096 itself, would load 170 GiB and then
#   die on the bind. That is not hypothetical: on 2026-12-20 a hand-launched
#   proxy outlived its teardown and the Qwen boot behind it ended in a spawn
#   error. Here both children live in the program's process group, the conf's
#   `stopasgroup`/`killasgroup` take both down, and this script exits as soon as
#   EITHER child does, so supervisord restarts the pair and never watches half
#   of it. The price is that a proxy crash also restarts the engine (~60 s warm).
#
# ROLLBACK to Qwen3.8-Flash-Next: restore `command=` and `environment=` in
# agent-services/supervisor/conf.d/agent-llm-primary.conf from the block that
# file keeps under "Previous occupant", restore `models.primary` in config.yaml
# (expect_model, expect_kv_cache_dtype, expect_kv_pool_tokens_min), then
# `round restart --only agent-llm-primary` and a backend restart.
#
# Env: ENGINE_PORT (8098), PROXY_PORT (8096), PROXY_PY (the main venv's python),
# DRY_RUN=1 (print both command lines and exit). Every other variable is
# start-nemochonk.sh's or the proxy's own and passes straight through; extra
# arguments go to the engine.
set -uo pipefail
BIN="$(cd "$(dirname "$0")" && pwd)"
ENGINE_PORT="${ENGINE_PORT:-8098}"
PROXY_PORT="${PROXY_PORT:-8096}"
PROXY_PY="${PROXY_PY:-$HOME/lloyd/.venvs/lloyd/bin/python}"
# GPU 1 by PCI order, stated here as well as in the engine launcher: this is the
# script the conf execs, so it is where a reader (and the card map's own check)
# looks for the slot's pin. The proxy touches no GPU.
export CUDA_DEVICE_ORDER=PCI_BUS_ID
export CUDA_VISIBLE_DEVICES=1
ENGINE=(bash "$BIN/start-nemochonk.sh" "$@")
PROXY=("$PROXY_PY" "$BIN/nemochonk-compat-proxy.py")

if [[ "${DRY_RUN:-0}" == "1" ]]; then
  printf 'engine: PORT=%s ' "$ENGINE_PORT"; printf '%q ' "${ENGINE[@]}"; echo
  printf 'proxy:  NEMO_PROXY_PORT=%s NEMO_UPSTREAM=http://127.0.0.1:%s ' "$PROXY_PORT" "$ENGINE_PORT"
  printf '%q ' "${PROXY[@]}"; echo
  exit 0
fi

[[ -x "$PROXY_PY" ]] || { echo "start-nemochonk-primary: no python at $PROXY_PY for the proxy"; exit 1; }

# A listener already on either port is a previous engine or proxy that outlived
# its stop. Booting over it costs a full model load before the bind fails, so
# refuse here, in under a second, and say which port.
for port in "$ENGINE_PORT" "$PROXY_PORT"; do
  if ss -ltnH "sport = :$port" 2>/dev/null | grep -q .; then
    echo "start-nemochonk-primary: port $port is already in use — stop what holds it" \
         "(ss -ltnp 'sport = :$port') before starting the primary"
    exit 1
  fi
done

PORT="$ENGINE_PORT" "${ENGINE[@]}" &
engine=$!
NEMO_PROXY_PORT="$PROXY_PORT" NEMO_UPSTREAM="http://127.0.0.1:$ENGINE_PORT" "${PROXY[@]}" &
proxy=$!
echo "start-nemochonk-primary: engine pid $engine on :$ENGINE_PORT, proxy pid $proxy on :$PROXY_PORT"

stop_children() {
  trap - TERM INT
  kill -TERM "$engine" "$proxy" 2>/dev/null
  wait "$engine" "$proxy" 2>/dev/null
}
# supervisord's stop reaches the whole group; this makes a plain `kill` of the
# script itself do the same, and holds the script open until both are gone so
# `stopwaitsecs` covers the engine's teardown.
trap 'stop_children; exit 143' TERM INT

wait -n "$engine" "$proxy"
rc=$?
echo "start-nemochonk-primary: a child exited (status $rc); stopping the other so the pair restarts together"
stop_children
(( rc == 0 )) && rc=1
exit "$rc"
