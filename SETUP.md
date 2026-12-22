# Lloyd — Bare-Metal Setup

Rebuild Lloyd on a freshly imaged host. Written against the live 2026-08-21
configuration: Arch Linux, three NVIDIA GPUs, everything running **directly on
the host** under supervisord. There is no container in the loop.

Read [Part 0](#part-0--before-you-wipe) before you reimage. Several things this
machine depends on exist **only on this disk** and are not in git.

**If the machine is fine and only `~/lloyd` is gone, you want
[Part 13](#part-13--recovering-a-destroyed-tree-machine-intact), not Part 0.**
That path is much shorter, and it has one rule that decides whether it is short
or catastrophic: the services are still running from deleted inodes, so do not
restart anything until the rebuild is done.

---

## Part 0 — Before you wipe

Every on-box copy — the vault's 15-minute git snapshots in
`~/.local/state/lloyd-vault-backup/vault.git` and the hourly btrfs snapshots of
`~/lloyd-data` — is **on the same disk you are about to erase**, and nothing
ships either off-box (#1142). The collector below copies the vault snapshot
repository with everything else and reads the data root from its newest
snapshot.

> **Check the vault snapshots are not stale.** `lloyd-vault-backup.timer` has to
> be enabled (Part 11) and refuses to record a tripped or shrunken vault, so a
> healthy-looking timer can still be sitting on an old commit. Verify before you
> trust it:
>
> ```bash
> systemctl --user list-timers lloyd-vault-backup.timer
> git --git-dir ~/.local/state/lloyd-vault-backup/vault.git log -1 --format=%ci
> ```
>
> If it is stale, run `bash scripts/backup/backup-vault.sh` once before collecting.

Run the collector, then move its output to external storage:

```bash
bash scripts/pre-reimage-backup.sh /run/media/<you>/<external>/lloyd-preimage
```

What it captures, and why each matters:

| Item | Size | Why it can't be re-fetched |
|---|---|---|
| `~/obsidian/` (whole vault, incl. `.git` and `.obsidian`) | 89 MB | The vault has **no git remote** — local history dies with the disk. Obsidian Sync restores notes but not git history or plugin state. |
| `~/lloyd/.env` | tiny | Gitignored. LiveKit key/secret. |
| `~/lloyd-data/data/tool_overrides.yaml` | tiny | Gitignored UI tool toggles, merged over config.yaml at boot. |
| `~/lloyd/agent-services/services/tts/qwen3-tts/voice_library/profiles/dave_cullen/` | 1.5 MB | The **`clone:dave_cullen` voice** referenced by `config.yaml` → `livekit.tts.voice`. Untracked and not reproducible. |
| `~/lloyd/agent-services/cert/` | 84 KB | mTLS CA + server cert + minted client bundles. Regenerating the CA invalidates every enrolled device. |
| `~/lloyd-data/_pipeline/vault-derived/kg.sqlite` | 76 MB | **The knowledge graph.** Edges, aliases, the entity registry and the fact index. Fact *content* can be re-extracted from the vault over a few GPU-nights; the edges, the merge history and the hand-review state cannot be reproduced at all. Copy it with `sqlite3 kg.sqlite ".backup out.sqlite"` or the daily tarball — a plain `cp` of a WAL database taken mid-write is not restorable. |
| `~/lloyd-data/_pipeline/vault-derived/facts/` | 282 MB | The fact layer, 61,392 markdown files. Re-extractable, but that is ~5 GPU-hours. |
| `~/lloyd-data/_pipeline/memory-graph/` | small | Merge plans, apply reports, semantic verdicts, `graph-baseline.json`. This is the evidence that makes a bad merge revertable. |
| `~/lloyd/qmd/` — branch `lloyd` | small (the branch; `node_modules` reinstalls) | **The qmd fork the daemon runs** ([Part 6](#part-6--qmd-vault-search)). The clone is gitignored by this repo and its `lloyd` branch exists only on this disk until pushed: `git -C ~/lloyd/qmd push -u origin lloyd` (origin = `alansrobotlab2/qmd`). Its `WORKLOG.md`/`GAMEPLAN.md` are force-added to that branch, so the push carries them. |
| `~/lloyd-data/_pipeline/research/` — `ledger.jsonl`, `rounds/`, `snapshots/` | ~19 MB | **Autoresearch history.** Gitignored and single-copy: the ledger and round reports are the only record of past promotions (the May 2026 threshold data is already gone, #430), and `snapshots/` is what a promotion is restored from. `variants/` regenerates and is skipped. |
| `~/lloyd-data/` (everything else in it) | varies | **All runtime data** since 2026-09-22 ([data-home](architecture/data-home.md)): `sessions/` (conversation history, not recoverable), `usage.db`, `workers.db`, `research.db`, `event_logs/`, `autonomy-runs/`, `eval/baselines/`, logs. Simplest: back up the whole directory. A btrfs snapshot (`~/.lloyd-data-snapshots/`) is a consistent copy of all of it, databases included. |
| `~/.local/state/lloyd-vault-backup/vault.git` | ~vault size | The vault's 15-minute git snapshots (Part 11), kept outside the vault so a wipe of `~/obsidian` cannot reach them. The vault's own `.git` travels with the vault row above; this is the second history. |

Six things that **used** to live only on this disk are now tracked in the repo,
so they arrive with a `git clone` and need no backup: the custom-trained
wake-word ONNX models, the openwakeword base models, the Silero VAD model
(`agent-services/models/silero-vad/`), the turn-1-mini end-of-turn detector
(`agent-services/models/turn-1-mini/onnx/turn-1-mini.step.onnx`, 21,825,125
bytes, with the model's Apache-2.0 `LICENSE` and `NOTICE`), the vendored TTS
repo's local patch (`qwen3-tts-local.patch`), and the qmd collection definitions
(`agent-services/conf/qmd-index.yml`). Keep them that way — if you retrain a wake
word or edit the vendored TTS code, re-sync into the repo rather than relying on
a backup.

The voice worker's larger models — Smart Turn, Parakeet ASR and the streaming
ASR, ~1.1 GB — are untracked and re-downloadable:
`bash agent-services/setup/fetch-voice-models.sh` (size-checked; `--check`
reports only). `setup-all.sh` runs it.

**The end-of-turn detector the config ships is not one of them, and that is
deliberate.** `livekit.turn_detection.backend: turn-1-mini` reads
`agent-services/models/turn-1-mini/onnx/turn-1-mini.step.onnx` — 21,825,125 bytes,
beside that model's `LICENSE` and `NOTICE` — which is **tracked in git** (force-added
past the unanchored `models/` ignore rule, the way the wake models are) rather than a
row in `fetch-voice-models.sh`, because the
upstream URL is unverified and a model the fetch script cannot download would make
`--check` report a pass on a tree that cannot boot. A clone that lacks it does not
start the worker: `Turn1Mini.load` raises `RuntimeError: turn-1-mini model not
found: …` out of `voice.turn.build_turn_detector`, and `WorkerManager.__init__`
lets it propagate, so `lloyd-agent-worker` dies rather than run the room with no
end-of-turn detector. That loud failure is the design, and
`tests/test_voice_wake_and_turn.py` pins it. `tests/test_voice_model_restore.py`
is the class guard: every `agent-services/models/…` path `config.yaml` names must
be tracked or be a size-checked row in `fetch-voice-models.sh`, so a future model
wired into config with no restore route breaks the tests instead of the worker.

**Models are the big one.** `agent-services/llm/models/` is **311 GB** and
`agent-services/services/tts/qwen3-tts/models/` is another 4.3 GB. All of it is
re-downloadable from HuggingFace, but that is a many-hour restore. If you have
the space, copy `agent-services/llm/models/` to external storage — or at minimum
the one model the primary actually serves:
`unsloth-Qwen3.8-27B-NVFP4` (22 GB).

Also worth noting before the wipe:

- **Obsidian Sync is one-client-per-device.** After reimaging you re-run
  `ob login` + `ob sync-setup`. Do not let the desktop app's Sync plugin come
  back on — see [Part 7](#part-7--obsidian-vault--headless-sync).
- The vault's `knowledge_graph.db` / `vault.db` are rebuildable but slow.

---

## Part 1 — OS and system packages

Arch Linux. Install the toolchain Lloyd's services shell out to:

```bash
sudo pacman -S --needed \
  base-devel git curl rsync jq \
  nodejs npm \
  inotify-tools gettext iproute2 openssl \
  ffmpeg bubblewrap \
  cuda gcc15
```

Why these specific ones:

- **`bubblewrap`** — bench and eval sessions run their Bash inside a read-only
  `bwrap` sandbox (`agent_mcp/_tool_sandbox.py`). Without it those sessions get
  **no** Bash, and the bench runner refuses to start: it fails closed, never
  open. See `architecture/vault-protection.md`.
- **`inotify-tools`** — `agent-services/scripts/qmd-watcher.sh` calls
  `inotifywait` to reindex the vault on `.md` changes.
- **`gettext`** — `start-livekit-server.sh` uses `envsubst` to render
  `livekit.yaml.runtime` from the committed template.
- **`iproute2`** — `cleanup-orphans.sh` and `start-qwen3-tts.sh` use `ss` to
  find and clear stale port holders.
- **`gcc15`** — nvcc 13.x **cannot** compile against the gcc-16 libstdc++.
  FlashInfer JIT fails without it; the vLLM start script exports
  `NVCC_CCBIN=/usr/bin/g++-15`.
- **`openssl`** — `gen-livekit-secrets.sh` and `gen-cert.sh`.

### NVIDIA driver and CUDA

Current known-good: **driver 610.57.04, CUDA 13.3** at `/opt/cuda`.

```bash
nvidia-smi --query-gpu=index,name,driver_version,memory.total --format=csv
/opt/cuda/bin/nvcc --version
```

Expected GPU layout — **PCI bus order matters** and every service pins it
explicitly with `CUDA_DEVICE_ORDER=PCI_BUS_ID`:

| Index | GPU | Arch | Used by |
|---|---|---|---|
| 0 | RTX 3090 (24 GB) | sm_86 | qmd daemon/watcher, Qwen3-TTS |
| 1 | RTX PRO 6000 Blackwell (96 GB) | sm_120a | vLLM primary |
| 2 | RTX 3090 (24 GB) | sm_86 | spare |

Without `CUDA_DEVICE_ORDER=PCI_BUS_ID` the runtime reorders by capability and
vLLM lands on a 3090, which cannot hold the model.

> Driver 610.x has a history of **Xid 79 "GPU fell off the bus"** on the RTX PRO
> 6000 on this box, requiring a reboot. If it recurs after reimaging, a downgrade
> to the 595 branch is the known mitigation.

---

## Part 2 — User-level toolchain

Lloyd deliberately keeps its runtimes out of `/usr`. Three separate package
roots are in play; getting these paths right matters because supervisord configs
hardcode them.

### uv (all Python venvs)

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Installs to `~/.local/bin/uv`. Every venv here is uv-created against a
**uv-managed CPython 3.12**, not the system python (which is 3.14 and too new
for the dependency set):

```bash
uv python install 3.12
```

### bun

```bash
curl -fsSL https://bun.sh/install | bash
```

Installs to `~/.bun`; `~/.bun/bin` holds only `bun` and its `bunx` symlink.
**No qmd build lives here** — the published `@tobilu/qmd` must not be installed
(Part 6); the `qmd` on PATH is the fork: `~/.local/bin/qmd` → `~/lloyd/qmd/bin/qmd`.

### npm global prefix

Node global installs go to `~/.npm-global`, not `/usr/lib/node_modules`:

```bash
npm config set prefix ~/.npm-global
```

Add to your shell rc:

```bash
export PATH="$HOME/.local/bin:$HOME/.npm-global/bin:$HOME/.bun/bin:$PATH"
```

### supervisord (as a uv tool)

supervisord is **not** a pacman package here — it is a uv tool, and the systemd
unit references the uv tool path directly:

```bash
uv tool install supervisor
```

Verify both paths the unit and CLAUDE.md depend on:

```bash
ls -l ~/.local/bin/supervisord
ls -l ~/.local/share/uv/tools/supervisor/bin/supervisorctl
```

---

## Part 3 — Clone the repo and restore secrets

```bash
git clone https://github.com/alansrobotlab2/lloyd.git ~/lloyd
cd ~/lloyd
```

### `.env`

Restore from backup, or create it from the template:

```bash
cp .env.example .env
chmod 600 .env
bash scripts/gen-livekit-secrets.sh     # fills LIVEKIT_API_KEY / LIVEKIT_API_SECRET
```

`config.yaml` references these as `${LIVEKIT_API_KEY}` / `${LIVEKIT_API_SECRET}`
— `app/config.py` loads `.env` into the environment and expands `${VAR}`
placeholders throughout the config tree at boot. Never put a literal secret in
`config.yaml`; it is tracked in git.

The `ANTHROPIC_*` entries in `.env` point Claude Code at the local vLLM server
and need no secrets (`ANTHROPIC_API_KEY=no-key-required`).

### Runtime directories

Runtime data lives outside the tree, in `~/lloyd-data`
([architecture/data-home.md](architecture/data-home.md)). It is a btrfs
subvolume so it can be snapshotted, and it must carry `.lloyd-data-root`: the
production checkout refuses to start without it rather than fall back to
writing into the tree.

```bash
btrfs subvolume create ~/lloyd-data      # or restore it from backup
touch ~/lloyd-data/.lloyd-data-root
mkdir -p ~/lloyd-data/{logs/services,sessions,event_logs,data,voice_profiles} \
         ~/lloyd-data/_pipeline/{vault-derived/facts,research}
```

`setup-all.sh` does the same. Restore `~/lloyd-data/data/tool_overrides.yaml` from backup if you have it. Without it, the
tool enable/disable state falls back to the `config.yaml` defaults, which is a
valid (if slightly different) starting point.

### mTLS certs

Restore `agent-services/cert/` from backup to keep enrolled devices working.
Only if you are starting fresh:

```bash
bash scripts/gen-cert.sh
# then re-enroll each device:
bash scripts/mint-client-cert.sh <device-name>
```

`gen-cert.sh --force` regenerates the CA and **invalidates every existing client
cert**. Don't use it on a restore.

---

## Part 4 — Python virtual environments

Six venvs under `~/lloyd/.venvs/`. All are Python 3.12 from uv.

### `lloyd` — backend, MCP aggregator, LiveKit voice worker

This is the one CLAUDE.md refers to as "the venv".

```bash
cd ~/lloyd
uv venv .venvs/lloyd --python 3.12
.venvs/lloyd/bin/python -m ensurepip
.venvs/lloyd/bin/python -m pip install -r requirements.lock
.venvs/lloyd/bin/playwright install chromium
```

> **`ensurepip` no longer creates a `bin/pip` shim** (uv 0.12.x / CPython 3.12.14)
> — only `pip3`. Invoke pip as `python -m pip`, or `ln -sf pip3 .venvs/lloyd/bin/pip`
> once if you want the bare `pip` path this document used to assume.

Install from **`requirements.lock`**, not `requirements.txt`. The lock is the
frozen 179-package snapshot; `requirements.txt` holds loose human-edited intent
and resolving it fresh will pull an incompatible `mcp` major. It carries the
voice stack too — `sherpa-onnx` (Parakeet ASR), `faster-whisper`, `ctranslate2`,
`openwakeword`, `onnxruntime`, `Resemblyzer`, `livekit`, and `torch` 2.13 (the
CUDA 13 build, with its `nvidia-*` cu13 wheels).

**Do not `pip install silero-vad` into this venv.** It requires `torchaudio`,
which pins torch: on 2026-09-17 it moved the venv to torch 2.9.1 with a second
set of CUDA 12 wheels, and uninstalling those afterwards deleted shared
`nvidia/` files the CUDA 13 wheels own (`libcudnn.so.9` — torch would not
import) until they were force-reinstalled from the lock. The VAD uses Silero's
ONNX model through `onnxruntime` directly (`agent-services/voice/vad.py`). Diff
`pip freeze` against the lock after any install here.

**Upgrading the main venv to a moved lock.** A commit that changes
`requirements.lock` changes nothing that runs: the venv is untracked, the gate
builds its own clone, and the advisory scan reads the lock file, so
`advisory_count: 0` in `eval/supply-chain/baseline.yaml` is a statement about
the file, never about what is installed. Installing is a hand action, done
once the lock is on `main`:

```bash
cd ~/lloyd
.venvs/lloyd/bin/python -m pip freeze > ~/lloyd-data/supply-chain/prod-freeze-before-$(date +%Y%m%d).txt
uv pip install --python .venvs/lloyd/bin/python -r requirements.lock
uv pip check   --python .venvs/lloyd/bin/python
.venvs/lloyd/bin/python -c "import torch, importlib.metadata as m; print(torch.__version__, torch.version.cuda, m.version('setuptools'))"
.venvs/lloyd/bin/python -m pytest tests/test_supply_chain_lock_pins.py tests/test_speaker_id_backend.py -q
.venvs/lloyd/bin/python -m scripts.automod.round restart --reason "venv moved to requirements.lock"
supervisorctl -c agent-services/supervisor/supervisord.conf restart lloyd-agent-worker
```

The install replaces files under three running services (`lloyd-backend`,
`lloyd-mcp`, `lloyd-agent-worker` — the only supervisord programs on this venv),
so restart them straight after it rather than leaving a process to lazily import
half of a new torch. `uv pip install -r` adds and replaces, it never removes, so
the dev-only packages survive. To go back, install the saved freeze the same way
(`uv pip install --python .venvs/lloyd/bin/python -r <the freeze>`) and restart
the same three. `tests/test_supply_chain_lock_pins.py` accepts the pre-upgrade
pair and the lock's pair and fails on a mix. The torch 2.13 / setuptools 83
move (#1914) was rehearsed this way in a reflink clone of the venv on
2026-10-01: eight packages change (`torch`, `setuptools`, `triton`,
`cuda-toolkit`, `nvidia-cublas`, and the `cudnn` / `cusparselt` / `nccl` cu13
wheels), `uv pip check` stays clean, and setuptools 83 has no `pkg_resources` —
the Resemblyzer backend loads `webrtcvad` through `speaker_id.import_webrtcvad()`
for that reason (#1926).

`trafilatura` (with `lxml`, `courlan`, `htmldate`, `justext`) is what `http_fetch`
extracts pages with — pure Python over the system `libxml2` that `lxml` already
needs, no extra system package and no network access at import time. Without it
`http_fetch` silently degrades to a whitespace-joined text dump with every link
URL discarded.

**Development-only packages go in `requirements-dev.txt`** — today the
`z3-solver` constraint solver (#1073). Install them by hand when you need them:

```bash
.venvs/lloyd/bin/python -m pip install -r requirements-dev.txt
```

That file is never an install target anywhere else: the automod gate's candidate
venv installs only from `requirements.lock`, else `requirements.txt`, and the
refreeze below excludes it, so a dev package never becomes a container-rebuild
dependency. Code using one imports it lazily.

Only reach for `requirements.txt` when intentionally upgrading, then refreeze —
**excluding every package `requirements-dev.txt` names** (the `sed` turns each
of its package lines into a `--exclude`):

```bash
.venvs/lloyd/bin/python -m pip freeze $(sed -nE 's/^([A-Za-z0-9._-]+).*/--exclude \1/p' requirements-dev.txt) > requirements.lock   # keep the header
```

### `vllm-qwen3.8` — the primary inference server

```bash
bash agent-services/setup/setup-vllm-qwen3.8.sh
```

Builds a dedicated bleeding-edge vLLM venv, pinned by
`agent-services/setup/vllm-qwen3.8.versions.txt`. The script pins vLLM and lets
vLLM drag in its own torch/flashinfer/transformers — do **not** pre-pin torch.
It verifies the result is a working CUDA 13 / SM120 stack rather than assuming it.

Not every model-specific venv is on this box; `vllm-omni` is installed and has its
own section below rather than a row here. In this table a row marked **not
installed** is a venv you would have to build, and names what would build it; a row
with no such mark is on the box. The distinction exists because a path in a table is
read as a path to point `VLLM_VENV` at mid-incident, and a deleted one is a dead
engine at the end of the instructions (#3136):

| Venv | vLLM | Serves |
|---|---|---|
| `vllm-experimental` | 0.23.1rc1.dev1218 | Qwen3.5/3.6 family, 35B, 122B — **not installed**: nothing on either slot serves them today; `setup-vllm-experimental.sh` would rebuild it |
| `vllm-laguna` | 0.25.1 | Laguna S 2.1 + DFlash draft — **not installed**, and no `setup/` script builds it: `bin/start-laguna-s-2.1-nvfp4-dflash.sh` prints the bare `uv venv … vllm==0.25.1` command that would |
| `vllm-qwen3.8` | nightly | Qwen3.8-27B-NVFP4 — **not installed**: still the default in `bin/start-qwen3.8-27b-nvfp4.sh` (`setup-vllm-qwen3.8.sh` rebuilds it) and the 27B weights are off-box too, so that arm needs a build *and* a download; the live primary is `vllm-nemochonk-1219` (Part 12b) |
| `vllm-qwen38-flash-next` | 0.28.1rc1.dev188 + patches | Qwen3.8-Flash-Next-NVFP4 (125B MoE, PLE offload worker) — **not installed**: deleted, and still the default `VLLM_VENV` in `flash-next-gdn-sm12x-patch.py` and in `start-secondary.sh`; rebuild with `setup-vllm-qwen38-flash-next.sh` before pointing anything at it |
| `vllm-flash-next-main-1202` | main @ `44693d5111df` + PDL patch | served 2026-12-02 → 12-21 and **the primary's revert target** (the live primary since 2026-12-21 is `vllm-nemochonk-1219`, NemoChonk Nano, Part 12b): the same checkpoint on vLLM main, UVA PLE offload, FP8 KV cache, FP8 lm_head (`LM_HEAD_FP8=1`), torch 2.14 cu132, FlashInfer 0.7.6 with prebuilt cubins + the cu130 JIT cache |
| `vllm-flash-next-main-1110` | main @ `8f2ba935a5cb` + PDL patch | served 2026-11-10 → 12-02; **first revert target** (drop `LM_HEAD_FP8` with it) |
| `vllm-flash-next-main-1012` | main @ `a98247ab4db6` + PDL patch | served 2026-10-12 → 11-10; older revert target |
| `vllm-flash-next-main` | main @ `dff1bde84dd6` + PDL patch | the 09-17 build, served 2026-09-17 → 10-12; older revert target, the launcher's fallback default |
| `vllm-djev` | `0.29.1rc1.dev347+gdee37d891` + a 9-file overlay | **djev** since 2026-09-20: DiffusionGemma 26B-A4B NVFP4 structured reads on GPU 2 |
| `vllm-glimmer-1220` | main @ `0baddc705` + `patches/vllm-pr75696-muse-glimmer-1.5.patch` (draft PR #75696) | **secondary** since 2026-12-20: Muse Glimmer 1.5 30B NVFP4 (`meta-models/Muse-Glimmer-1.5-30B-NVFP4` @ `10be8b0a`) + its DFlash-2 drafter (`-NVFP4-assistant` @ `29586efd`), both `hf download` into the HF cache, on GPU 4; `setup-vllm-glimmer.sh` builds it. On standby: `secondary_standby: true`, `secondary_enabled: false` |
| `vllm-qwen4-moe-1208` | main @ `f3f8f016d7b1`, no patches | served the **secondary** 2026-12-08 → 12-20, the revert target: Qwen4-35B-A3B W4A16 (`ultimaterex/Qwen4-35B-A3B-W4A16-AutoRound` @ `996e6ed2`, `hf download` into the HF cache) on GPU 4, n-gram table on NVMe; `setup-vllm-qwen4-moe.sh` builds it |

### `vllm-djev` — DiffusionGemma structured decisions (GPU 2)

```bash
bash agent-services/setup/setup-djev.sh          # venv + overlay + 17.6 GiB checkpoint
bash agent-services/setup/setup-djev.sh --check  # report without changing anything
```

Built from a stock vLLM nightly wheel plus nine python files copied over
site-packages from `mmastrac/vllm` — the structured-reads branch behind
[djev-spark](https://github.com/mmastrac/djev-spark). Nothing compiles. The
script pins the wheel, the fork ref and the base commit **together** and
refuses to overlay onto a vLLM that is not that base; bump the three as a set.

It replaces the Qwen3.6 secondary on GPU 2 rather than joining it — a 24 GiB
card holds one of them. `secondary_enabled` and `djev.enabled` in config.yaml
are an either/or that `server.py::_sync_llm_slots` enforces.

Serving it is `agent-services/bin/start-djev.sh`, run by the `agent-djev`
supervisord program, which is where its tuning lives. The header of that
script explains the five settings that differ from upstream's DGX Spark
defaults — most importantly `GPU_UTIL`, which means something entirely
different on a discrete card, and `KV_CACHE_DTYPE`, because Ampere has no FP8
and the checkpoint asks for an FP8 KV cache.

Context is **131072**, not the model's full 262144: bf16 KV costs ~24
KiB/token, so the full window is 5.98 GiB on top of 17.53 GiB of weights and
does not fit in 24 GiB. vLLM's own measured ceiling on this box is 154,976.

`vllm-experimental` is built by `setup-vllm-experimental.sh`, pinned by
`setup/vllm-experimental.versions.txt`. **`vllm-laguna` has no setup script** — it was built by hand. If you need Laguna S 2.1 back, adapt
`setup-vllm-qwen3.8.sh` (pin vLLM 0.25.1) and see
`setup/setup-qwen3.8-27b-nvfp4.sh`'s sibling `bin/start-laguna-s-2.1-nvfp4-dflash.sh`
for the runtime flags.

### `vllm-qwen38-flash-next` — Qwen3.8-Flash-Next with N-gram offload

```bash
bash agent-services/setup/setup-vllm-qwen38-flash-next.sh
```

This one is **not** a plain nightly install, and re-running
`setup-vllm-qwen3.8.sh` will not produce it. Qwen3.8-Flash-Next is 180B total
(125B main + 51B N-gram/"PLE" table + 4B MTP) and only fits on the 96 GiB
Blackwell because the N-gram table can live in host RAM. That offload —
`VLLM_PLE_CPU_OFFLOAD` — is **not on vLLM main**; it is open PR #53899.

So the script installs the prebuilt **per-commit wheel for that PR's own base
commit** (`45aed9b0c`), then overlays the branch's Python on top. All 19 files
in the PR are pure Python, so nothing needs compiling and a source build is
unnecessary. It then applies two more fixes:

| Step | Source | Fixes |
|---|---|---|
| overlay | `peakcrosser7/vllm@ffc445f8b2e9` | PLE CPU offload (PR #53899) |
| overlay | `davidtai/vllm@600a9fd411b0` | TP=1 startup rendezvous deadlock (PR #10) |
| patch | local | `_metadata_launch_pdl()` → False on sm_120 |

That last one matters here specifically: `is_arch_support_pdl()` is `major >= 9`,
which is True on sm_120, but the QSA metadata kernel's dependent launch never
fires on this card and any prompt over ~8k tokens hangs. See vLLM issue #53960.

Pinned by `agent-services/setup/vllm-qwen38-flash-next.versions.txt`. The script
verifies all three of the above actually took effect and fails loudly otherwise.

**System prerequisite: `kernel.yama.ptrace_scope` must be 0.** This is not
optional and it is not Docker-specific — it was confirmed failing on this bare
metal host. The GPU worker hands the PLE offload process a CUDA IPC tensor
handle, and torch rebuilds it with `pidfd_getfd`, which needs
`PTRACE_MODE_ATTACH`. The tracer is the **child** (`PleOffloadWorker`) and the
tracee is its **parent** (`VLLM::Worker`); Yama scope 1 permits tracing
descendants only, and a parent is not a descendant of its child, so scope 1
always fails:

```
accept_registrations -> pickle.loads -> rebuild_cuda_tensor -> _new_shared_cuda
RuntimeError: pidfd_getfd: Operation not permitted
```

```bash
echo 'kernel.yama.ptrace_scope = 0' | sudo tee /etc/sysctl.d/99-ptrace.conf
sudo sysctl --system
sysctl kernel.yama.ptrace_scope   # must print 0
```

The start script preflights this and refuses to boot otherwise — without that
check the symptom is confusing: weights load fine (75.1 GiB),
`PleOffload: registered` prints, and then `:8096` simply never binds. The
narrower alternative, if you need scope 1 back machine-wide, is patching
`prctl(PR_SET_PTRACER, PR_SET_PTRACER_ANY)` into the GPU worker before it spawns
the offload process.

**PR #53899 is not going to merge.** On 2026-09-09 vLLM merged #54371 (UVA PLE
offload) instead and paused #53899 in its favour, so a plain wheel of main now
serves this checkpoint on one card — that is the next venv. This one stays
buildable as the known-good fallback the start script boots by default.

### `vllm-flash-next-main-1202` — the same model on vLLM main, with FP8 KV

```bash
bash agent-services/setup/setup-vllm-flash-next-main.sh   # builds .venvs/vllm-flash-next-main-1202
```

**Rebuilt 2026-12-02** at `44693d5111df` (2026-12-02, `0.35.0rc1.dev42+g44693d511`;
torch 2.14.0+cu132, FlashInfer 0.7.6, transformers 5.24.1). Per-commit wheels are
published for **cu132** only now, so the script's `WHEEL_CUDA` defaults to `cu132`
(`WHEEL_CUDA=cu130` for the 11-10 pin and older); FlashInfer's JIT cache has no
cu132 build and the cu130 one is installed (`FI_CUDA`). What reaches this card is
in the script's header: in-place MTP draft metadata for the QSA indexer (#58449),
FP8 Q for QSA with an FP8 KV cache (#70349), and the opt-in FP8 lm_head (#70214)
that the conf turns on with `LM_HEAD_FP8=1` — together 16.10 → 13.44 ms per decode
step at one user against -1110 (the launcher's `LM_HEAD_FP8` paragraph). The 11-10
build stays at `.venvs/vllm-flash-next-main-1110` as the first revert target.

The 11-10 build: rebuilt at `8f2ba935a5cb` (2026-11-09, `0.33.0rc1.dev1148+g8f2ba935a`;
torch 2.14.0, FlashInfer 0.7.3, transformers 5.22.2). The script's header lists what it
brings this card; two upstream renames were absorbed (the PDL patch now lands in
`common/qsa_indexer.py`, and the fp8 marker the setup script and the launcher grep for
is `IS_FP8` or `is_fp8`). The 10-12 build described below stays at
`.venvs/vllm-flash-next-main-1012` as the first revert target.

The 10-12 build: vLLM main at `a98247ab4db6` (2026-10-10; the wheel calls itself
`0.31.1rc1.dev260+ga98247ab4` and that string must be quoted exactly), a
per-commit wheel keyed by full SHA — the `nightly` index rolls daily and would
not have this build next week. Rebuilt 2026-10-12 from `dff1bde84dd6` (the
2026-09-16 merge of PR #55557, the FP8 QSA KV path) for the Qwen4Exp work that
landed in between — the fused QSA prepare launch (#57097), the merged QSA and
indexer projections (#59533), the fused HC projections (#58957, #60027), and
three bugfixes this deployment was exposed to: pinned PLE prefetch ids
dangling in piecewise CUDA graphs (#58489), the profiling KV cache held alive
by QSA key views (#58961), and the QSA ring writing dummy rows into the shared
null block (#59528). The setup script's header lists them. Two upstream
changes crossed on the way: `VLLM_PLE_CPU_OFFLOAD` is gone (#57937; the
launcher's venv gate now probes `EngramConfig`), and `python -m
vllm.entrypoints.openai.api_server` is deprecated, so the launcher runs
`vllm serve` through its module (`-m vllm.entrypoints.cli.main serve`, which
survives a renamed venv where the console script would not). The venv also
carries `flashinfer-cubin` and the per-arch `flashinfer-jit-cache` from
flashinfer.ai, so a fresh venv's first boot does not pay the ~20-minute JIT
storm of §8 in `architecture/vllm.md`.

A rebuild goes to a **new, dated venv path** and the previous build stays
where it is as the revert target: FlashInfer's JIT cache under the venv embeds
its path, so renaming a venv into place costs the recompile the dated path
avoids.
Main carries UVA PLE offload (#54371): the GPU reads the 95.37 GiB N-gram table
straight out of **pinned** host RAM, so there is no offload worker process, no
CUDA-IPC handshake, no `ptrace_scope` requirement, and none of the three
deadlocks the start script documents for the worker build. It also carries the
rewritten QSA kernels (#54513, #54873, #54915) and the FP8 indexer cache
(#54890), and now the FP8 QSA KV path natively with per-dtype sm_120 tuning
tables. **One thing is still not in the wheel**, and the script patches it and
refuses to proceed if the function is not in the shape it expects:

| Step | Source | Adds |
|---|---|---|
| patch | local | `_metadata_launch_pdl()` → False on sm_120 (still `major >= 9` on main) |
| assert | — | the wheel carries `IS_FP8` in the QSA kernel (fails in 10 ms rather than booting a BF16 pool) |

The PDL hang is **not filed upstream** — the tracker's one hit for
`_metadata_launch_pdl` is a comment on #53960, a different bug — so nothing
will retire that patch; it has to be re-proved on every rebuild. Pinned by
`agent-services/setup/vllm-flash-next-main.versions.txt`.

**Revert targets.** The 09-17 build (`dff1bde84dd6`) is at
`.venvs/vllm-flash-next-main`, untouched; reverting is one line in
`agent-llm-primary.conf`, `VLLM_VENV=…/vllm-flash-next-main`, then `round
restart --only agent-llm-primary`. It is also what the launcher falls back to
when that conf line is gone, so the route survives the conf failure the conf's
own header warns about. The 09-10 build is **gone**:
`.venvs/vllm-flash-next-main-0910` was deleted by the 10-12 rebuild, and both
this paragraph and the conf's 09-17 comment kept offering it in the present
tense until 2026-10-21 (#3136) — the conf paragraph is the one a human reads
mid-rollback. To rebuild that generation from nothing, check out this script at
git `4a3ac77` (09-10); to rebuild the 09-17 build, check out the commit before
the 10-12 rebuild, or just re-run `setup-vllm-flash-next-main.sh`, which
rebuilds the surviving path in place.

Serving it is the same start script with the venv pointed at it, and FP8 is a
second knob:

```bash
VLLM_VENV=~/lloyd/.venvs/vllm-flash-next-main-1202 KV_CACHE_DTYPE=fp8 LM_HEAD_FP8=1 bash agent-services/bin/start-qwen38-flash-next.sh
```

The script detects which offload implementation the venv carries and adapts
(executor flag, ptrace preflight, offload spelling). For supervisord, set both
in `agent-llm-primary.conf`'s `environment=` line. Two operational facts
measured 2026-09-10: the **first** boot after a venv change spends ~8 silent
minutes filling the compile/JIT cache (775 s to health; 265 s on the next
boot), which is why that conf's `startsecs` is 900; and the pinned table
cannot be swapped, so the never-two-boots-in-quick-succession rule in
CLAUDE.md applies with no slack — it was released within ~30 s of SIGTERM in
testing, but wait for `MemAvailable` all the same.

What FP8 KV buys and costs on this card is in the start script's
`KV_CACHE_DTYPE` comment and in the `fp8-kv-trial-2026-09-10` memory note:
×1.74 KV pool (692k tokens at 11.5 GiB; 845k at the 14.0 GiB
`agent-llm-primary.conf` set from 2026-09-15; 840k at its 14.5 GiB on the -1110 build), a 239k-token prefill in 26 s instead
of 128–149 s, quality on the BF16 noise floor, against a drafter that reads
the same e4m3 cache and accepts fewer tokens per step — decode 0–17% slower by
text type (JSON unchanged, prose and thinking the worst), ~7% over a
workload-shaped suite, with the step time itself unchanged.

### `qwen3-tts` — TTS API server

The upstream repo ships a `pyproject.toml` (with an `api` extra), **not** a
`requirements.txt`. It also needs a **CUDA 13 nightly torch** and a `flash_attn`
built against it — `config.yaml` in the TTS repo sets
`optimization.attention: flash_attention_2`.

> **The pins in `qwen3-tts.versions.txt` have expired** (verified 2026-08-22).
> Three classes of entry no longer resolve, and pip aborts the whole batch on the
> first one, so all three must be filtered out:
>
> | Pin | Why it fails |
> |---|---|
> | `torch==2.12.0.dev20260309+cu130`, `torchaudio==...` | PyTorch prunes its nightly index; nothing older than ~8 weeks survives. |
> | `triton==3.6.0+git9844da95` | Local `+git` version, never on PyPI. |
> | ~34 × `nvidia-*` / `cuda-*` | Torch's own transitive deps, pinned to the *old* torch's versions. They conflict with whatever nightly you install and produce `ResolutionImpossible`. |
>
> Filter them and let torch resolve its own CUDA stack:

```bash
cd ~/lloyd
uv venv .venvs/qwen3-tts --python 3.12
.venvs/qwen3-tts/bin/python -m ensurepip

# torch first, from the cu130 nightly index (current nightly, not the dead pin)
.venvs/qwen3-tts/bin/python -m pip install --pre torch torchaudio \
  --index-url https://download.pytorch.org/whl/nightly/cu130

# everything else, minus the four unresolvable pin classes
grep -vE '^(torch|torchaudio|flash_attn|triton|nvidia-[a-z0-9_.-]*|cuda-[a-z0-9_.-]*)==' \
  agent-services/setup/qwen3-tts.versions.txt > /tmp/tts-pins.txt
.venvs/qwen3-tts/bin/python -m pip install -r /tmp/tts-pins.txt

# the vendored repo itself, editable, last
.venvs/qwen3-tts/bin/python -m pip install -e \
  'agent-services/services/tts/qwen3-tts[api]' --no-deps
```

**`flash_attn` is dropped above on purpose, and the service is fine without it.**
The backend falls back on its own — the log reads `Failed with flash_attention_2:
... retrying with sdpa` then `Model loaded with sdpa attention`. No config edit is
needed; leaving `attention: flash_attention_2` set is correct. Compile it later
for throughput if you want, but it is not on the critical path.

If `flash-attn` has to compile rather than fetch a wheel, it needs
`NVCC_CCBIN=/usr/bin/g++-15` like everything else here, and it is slow.
Falling back to `attention: sdpa` in the TTS `config.yaml` works and skips it.

See [Part 8](#part-8--qwen3-tts) — the source directory is a **vendored upstream
repo with local patches**, so restore it before building this venv.

### `vllm-omni` — the TTS server voice uses (`agent-tts-omni`, :8093, GPU 3)

Qwen3-TTS 1.7B Base served by vLLM-Omni (architecture/voice.md "The TTS
server", 2026-10-09). The model files are the ones Part 8 puts under
`agent-services/services/tts/qwen3-tts/models/`; this venv only serves them.

```bash
cd ~/lloyd
uv venv .venvs/vllm-omni --python 3.12
uv pip install --python .venvs/vllm-omni/bin/python "vllm-omni==0.30.0" "vllm==0.30.0" ninja
.venvs/vllm-omni/bin/python -c "import vllm, vllm_omni, torch; print(vllm.__version__, vllm_omni.__version__, torch.__version__)"
```

vllm-omni does not depend on vllm on PyPI: install the **matching** vllm
(0.30.0 for 0.30.0) by hand or the import fails. `ninja` is the inductor
build tool; the launcher puts the venv's `bin` on PATH for it — the first boot
without that died in the talker's compile. Then, once `agent-tts-omni` is up
(`curl -s localhost:8093/health`, ~2.5 min after start), register the clone
— the server keeps uploaded voices under `~/lloyd-data/tts/speakers`, runtime
data, so after a data loss this is the step that brings the voice back:

```bash
.venvs/lloyd/bin/python scripts/voice/register_tts_voice.py --wait 300
```

### `whisper`, `voice-mode`

Legacy venvs from the pre-LiveKit voice stack. Nothing under supervisord
references them. Skip unless you are reviving that path.

---

## Part 5 — Frontend

```bash
cd ~/lloyd/web
npm install
```

Supervisord runs `npm run dev` (Vite dev server on `:5173`), proxied through the
backend — there is no production build step in the service path.

---

## Part 6 — qmd (vault search)

qmd is the retrieval backbone. **One install: the fork in `~/lloyd/qmd`.**

| caller | how it reaches the fork |
|---|---|
| `agent-qmd-daemon` (port 8181 — every `vault_recall`/`vault_search`) | `command=` in its supervisord conf |
| `agent-qmd-watcher` (`update` / `embed` on vault changes) | `QMD_CLI` in `agent-services/scripts/qmd-watcher.sh` |
| `lloyd-qmd-cleanup.timer` (04:45) | `ExecStart=` in `agent-services/systemd/lloyd-qmd-cleanup.service` |
| autonomy task #81 | `QMD_CLI` in `scripts/maintenance/qmd_index_maintenance.py` |
| the automod regression pin | reads the daemon's conf (`evalpin.production_daemon`) |
| the `qmd` on your PATH | `~/.local/bin/qmd` → `~/lloyd/qmd/bin/qmd` (its launcher resolves its own realpath) |

All of them run `/usr/bin/node ~/lloyd/qmd/dist/cli/qmd.js`, and
`tests/test_qmd_single_build.py` fails if one stops doing so.

**The published `@tobilu/qmd` must not be installed.** Until 2026-09-19 it was
(bun global), on purpose, as the watcher's binary, the PATH's `qmd` and the
"revert path". Same version string as the fork (2.8.3), different commit
(`facd35e` against `a7b5425`), so the index had two writers that were not its
reader, and a bare `qmd` typed by a person or by Lloyd's Bash reached the wrong
one. Nothing had gone wrong yet — the fork's changes are serve-side, so the
published build wrote a compatible index — but it was a second definition of
how this index is built, waiting for the first fork commit that touches
chunking or embedding. It was never a usable revert either: published 2.8.3
takes 9.3 s for the fan-out the fork does in 162 ms and ignores the `rerank`
flag the client depends on. **The revert path is git:** `git -C ~/lloyd/qmd
checkout <known-good> && npm run build`, then restart the daemon.

```bash
bun remove -g @tobilu/qmd 2>/dev/null   # if a previous setup installed it
npm install -g node-gyp                 # better-sqlite3 builds against it; without it `bun install` aborts
```

**Install the fork.** Why it exists: published 2.8.3 brute-forces every stored
vector once *per collection* through sqlite-vec, so the twelve-collection
fan-out took 9.3 s; it also ignores the `skipRerank` key the client sent, so
`vault_recall` was being reranked without anyone knowing. The fork keeps a
normalised in-memory copy of the vectors (162 ms for the same fan-out,
identical results), honours the flag, and adds the two daemon knobs below.
Measurements: `qmd/WORKLOG.md` section 6.

```bash
git clone https://github.com/alansrobotlab2/qmd.git ~/lloyd/qmd   # the clone is gitignored here
cd ~/lloyd/qmd && git checkout lloyd
bun install                        # bun.lock; trustedDependencies in package.json cover node-llama-cpp
npm run build                      # tsc → dist/, stamps dist/cli/build-info.json with the commit
cat dist/cli/build-info.json       # must not say "-dirty" for a deploy you intend to keep
/usr/bin/node dist/cli/qmd.js --version
```

`agent-services/supervisor/conf.d/agent-qmd-daemon.conf` already points at
`~/lloyd/qmd/dist/cli/qmd.js` and sets `QMD_LLM_IDLE_TIMEOUT_MS="0"` (models
stay resident on GPU 0, ~3 GB, instead of reloading on the first query after
five quiet minutes) and `QMD_RERANK_PARALLELISM="4"` (the reranker pool is
otherwise sized from free VRAM at first use and came out at two).
`QMD_RERANK_WINDOW_CHARS` is the next knob if reranking is too slow; it is
documented in that conf with its measured cost.

**To deploy a change to the fork:** edit, `npm run build`, then
`supervisorctl ... restart agent-qmd-daemon`. Editing `src/` alone changes
nothing — the daemon runs `dist/`, and so do the watcher, the timer and task
#81, which pick a new build up on their next invocation without a restart.
**To revert:** `git checkout` the last good commit in `~/lloyd/qmd`, `npm run
build`, restart the daemon.

**The client side of this is not optional.** `agent_mcp/vault.py` sends
`rerank: true` by default (`RECALL_QMD_RERANK`). With the fork honouring
`skipRerank`, sending it costs 0.16 MRR on `vault_recall`; that constant's
comment carries the measurement. `app/prefetch.py` skips the reranker on purpose,
inside its latency budget.

Two traps here, both verified on a clean 2026-08-22 rebuild:

- **`node-gyp` must be on PATH first**, or `better-sqlite3`'s install script
  exits 127 and the whole `bun install` aborts.
- **bun blocks postinstalls by default.** `node-llama-cpp` needs its one to
  run; the fork's `package.json` lists it under `trustedDependencies`, so a
  plain `bun install` in `~/lloyd/qmd` covers it. The four `tree-sitter-*` ones
  can stay blocked.

Published version is **2.8.3**, not 2.0.1. The fork is 2.8.3 plus the `lloyd`
branch; `qmd --version` from its `dist/` prints the commit it was built from.

### Collections

qmd reads `~/.config/qmd/index.yml`. A tracked reference copy lives in the repo,
so this does **not** depend on a backup:

```bash
mkdir -p ~/.config/qmd
cp agent-services/conf/qmd-index.yml ~/.config/qmd/index.yml
```

That direction is for a **fresh host**. On a machine that has been running, the
live config is the one that is true — copying the tracked copy onto it retargets
whole collections — so check the nightly `config_drift` entry in
`~/lloyd-data/_pipeline/reflection/qmd-index-maintenance-<date>.json` first, and re-sync the
other way (below) if it reports a difference.

It defines **16 collections**, every one of which is live: 13 rooted under
`~/obsidian` (`memory`, `knowledge`, `projects`, `lloyd`, `personal`, `work`,
`skills`, `people`, `subliminal`, `backlog`, `autonomy`, `architecture`, `plans`), one
rooted in this checkout, and two that point into the data root (`~/lloyd-data`,
[data-home](architecture/data-home.md)) —

| collection | path | what it is |
|---|---|---|
| `lloyd-architecture` | `~/lloyd/architecture` | this checkout's own `architecture/*.md` (top level only), added 2026-11-10; the recall asks for it beside the vault's `architecture` when `vault_search.architecture` is `both` (eval/measurements/architecture-collection-2026-11-10.md) |
| `autonomy-runs` | `~/lloyd-data/autonomy-runs` | task run records, `*/run_*.md` |
| `sessions` | `~/lloyd-data/_pipeline/vault-derived/sessions` | the session-recall corpus: `app/post_capture.py` writes each finished session there through `app.paths.VAULT_SESSIONS_DIR`, which is why qmd indexes that path and not `~/obsidian/sessions` (a directory that exists but is empty) |

The `models:` block pins the embed/expand/rerank GGUFs.

There is no `facts` collection. The daemon dropped it in the 2026-09-19 edit,
since `~/obsidian/facts` is an empty directory and the real fact tree
(`_pipeline/vault-derived/facts`) reaches retrieval through the knowledge graph
rather than qmd. The tracked copy dropped it on 2026-09-28 (#1652).

If you change collections later, re-sync the tracked copy:

```bash
cp ~/.config/qmd/index.yml agent-services/conf/qmd-index.yml
```

Then build the index (needs the vault in place first — do [Part 7](#part-7--obsidian-vault--headless-sync) first):

```bash
qmd update      # FTS index
qmd embed       # vector embeddings — downloads the embedding model on first run
qmd status
```

A healthy index looks like ~11.8k documents / ~22k vectors at ~960 MB
(2026-09-07, after `qmd cleanup`; the vector count runs higher between cleanups).

### Two known qmd traps

- **Orphaned vectors.** Every re-embed leaves the old chunks behind; on
  2026-09-07 the index was 67% orphans and they were back to 2% within an
  hour of a cleanup. Published 2.8.3 scanned every one of them on every query,
  so `vault_search` got slow (`vec=700ms` at 0% GPU and one pinned CPU core)
  and multi-hop recall collapsed. The fork's in-memory index makes the *speed*
  cost go away but orphans still take RAM and disk, so
  `lloyd-qmd-cleanup.timer` runs `qmd cleanup` nightly at 04:45
  ([Optional timers](#optional-timers)). ~7 s at 3% orphans, VACUUM included,
  safe with the daemon running.
- **GPU arch mismatch.** If `vault_search` returns **0 results**, qmd's
  `node-llama-cpp` CUDA binary was built without the target GPU's arch and the
  vector leg crashes, zeroing the fused lex+vec query. Rebuild `node-llama-cpp`
  for `86-real;120a-real` into the default directory.

  > **`QMD_VEC_BACKEND` no longer exists.** Earlier revisions of this document
  > said the daemon sidesteps the arch problem by setting `QMD_VEC_BACKEND=bit`.
  > qmd 2.8.3 never reads that variable — it is not in the package at all, so it
  > was silently doing nothing. The real controls are `QMD_LLAMA_GPU`
  > (`cuda` | `vulkan` | `metal` | `false`) and `QMD_FORCE_CPU`.

### GPU selection — pin it, don't infer it

Both qmd services set `QMD_LLAMA_GPU="cuda"` explicitly. Do not remove it and
rely on the default `auto`: with all three heterogeneous GPUs visible,
node-llama-cpp's auto-detect picks **Vulkan**, not CUDA. It only lands on CUDA
because `CUDA_VISIBLE_DEVICES=0` narrows the field to the single 3090 — an
accident of the device pin, not a decision. Setting it explicitly also makes a
broken CUDA install fail loudly instead of quietly degrading to Vulkan.

Verify what a service actually resolved:

```bash
QMD_DOCTOR_DEVICE_PROBE=1 qmd doctor | grep -E 'device mode|device probe'
# expect: device mode: cuda
#         device probe: GPU cuda; offloading enabled; devices: NVIDIA GeForce RTX 3090
```

Confirm it is genuinely on the GPU — the daemon holds ~4.4 GB of VRAM once the
embed/expand/rerank models are loaded (they load lazily, on first query):

```bash
nvidia-smi --query-compute-apps=pid,used_memory --format=csv | grep "$(pgrep -f 'qmd.js mcp')"
```

**Only model inference is GPU-accelerated.** Embedding, query expansion, and
reranking run on the GPU; the BM25 lexical leg is SQLite FTS5 on CPU, and the
vector similarity scan is a Float32 dot product over the fork's in-memory
index (~12 ms for 21k chunks, also CPU). That is the design, not a
misconfiguration. Published 2.8.3 did that scan through sqlite-vec instead,
once per collection, which is what the fork replaced.

`qmd status` reports `AST Chunking: active` as of 2.8.3, which bundles its own
tree-sitter grammars (typescript, tsx, javascript, python, go, rust). Older notes
here said `unavailable`; that applied to 2.0.1 and no longer does.

---

## Part 7 — Obsidian vault + headless sync

The vault lives at `~/obsidian` and is Lloyd's long-term memory. It holds
`lloyd/SOUL.md`, `lloyd/MEMORY.md`, and `lloyd/USER.md`, which
`app/prompt_builder.py` assembles into the system prompt on every turn.

```bash
npm install -g obsidian-headless
ob login                                            # email + password + MFA
ob sync-setup --vault "<vault-name>" --path ~/obsidian   # + E2E encryption password
```

> **The desktop Obsidian app's Sync core plugin must stay disabled.** Obsidian
> supports one sync client per device; running desktop Sync and Headless Sync on
> the same vault causes data conflicts.

Point the vault's git hooks at the tracked ones (git does not carry hooks with a
repo). The pre-commit hook refuses a `knowledge/` note whose front-matter `type`
is not canonical, whichever writer produced it (#1512):

```bash
git -C ~/obsidian config core.hooksPath ~/lloyd/scripts/vault/hooks
```

`agent-obsidian-sync` will not start until the guardian has measured the vault.
`start-obsidian-sync.sh` runs `vaultwatch.py sync-gate` and refuses while the
vault tripwire is set or the tree is below its last healthy file count
(`architecture/vault-protection.md` §2.4). On a fresh box, stage the guardian
(Part 11) before starting sync. **Never point sync at a remote vault that holds
an incident's deletions.** Every `ob` mode downloads remote changes, so it will
delete the restored local files. Create a new remote vault instead.

Restore the vault's `.git` from backup — it has **no remote**, and the autonomy
daemon commits to it continuously. Vault edits must land on `main`; the daemon
checks out `main` and will revert feature-branch work sitting on disk.

If `ob` fails on a native module error, `better-sqlite3` must match the host
node ABI. Rebuild it with **node-gyp** — `npm rebuild` silently no-ops on npm 12.

---

## Part 8 — Qwen3-TTS

> How the voice pipeline actually uses this engine — the `clone:` protocol,
> why `1.7B-Base` is the default model, and the two client-side corrections
> applied to its output — is in `architecture/voice.md`.
>
> The room speaks through vLLM-Omni on `:8093` (Part 4, `vllm-omni`). This
> vendored server on `:8090` is still load-bearing: it is
> `livekit.tts.fallback_url`, and a clause the primary fails to start within
> `first_byte_timeout_s` (3 s) is retried here once. Keep `clone:dave_cullen`
> enrolled in **both** stores — they are separate.

`agent-services/services/tts/qwen3-tts/` is a checkout of
[groxaxo/Qwen3-TTS-Openai-Fastapi](https://github.com/groxaxo/Qwen3-TTS-Openai-Fastapi)
with **local modifications that are not committed anywhere**. Only three
unrelated `services/tts/*.py` files are tracked in the Lloyd repo — the whole
qwen3-tts subtree is its own git repo and is not a submodule.

Restore order:

The local patch **is tracked in this repo** — only the cloned voice needs a
backup. Rebuild from scratch:

```bash
cd ~/lloyd/agent-services/services/tts
git clone https://github.com/groxaxo/Qwen3-TTS-Openai-Fastapi.git qwen3-tts
cd qwen3-tts
git checkout "$(cut -d' ' -f1 ../qwen3-tts-upstream-commit.txt)"   # 783bf0e
git apply ../qwen3-tts-local.patch
hf download Qwen/Qwen3-TTS-12Hz-1.7B-Base --local-dir models/Qwen3-TTS-12Hz-1.7B-Base
```

Then rebuild `voice_library/profiles/dave_cullen/`. **This does not need a
backup** — it was called unreproducible here until 2026-09-22, when it was
rebuilt from assets that live outside the tree and therefore survive it. The
reference clip, its transcript and the provenance JSON are in the vault, and the
over-cap source blob is in `~/vault-external` (see
`~/obsidian/projects/lloyd/voice/voice-source-dave-cullen.md`):

```bash
cd ~/lloyd/agent-services/services/tts/qwen3-tts
mkdir -p voice_library/profiles/dave_cullen
REF=~/obsidian/projects/lloyd/voice/references/dave_cullen
cp "$REF/dave_cullen_001.wav"    voice_library/profiles/dave_cullen/ref.wav
cp "$REF/dave_cullen_001.lab"    voice_library/profiles/dave_cullen/ref.lab
cp "$REF/dave_cullen_source.json" voice_library/profiles/dave_cullen/provenance.json
python - <<'EOF'
import json, pathlib
d = pathlib.Path("voice_library/profiles/dave_cullen")
json.dump({"name": "dave_cullen", "profile_id": "dave_cullen",
           "ref_audio_filename": "ref.wav",
           "ref_text": (d / "ref.lab").read_text().strip(),
           "x_vector_only_mode": False, "language": "Auto"},
          (d / "meta.json").open("w"), indent=2)
EOF
```

`x_vector_only_mode: false` means ICL, and **ICL requires `ref_text`** — a clip
with no transcript is a 400 at synthesis time, not a quiet degradation. Verify
with the real loader rather than by eye:

```bash
VOICE_LIBRARY_DIR=$PWD/voice_library ~/lloyd/.venvs/qwen3-tts/bin/python \
  -c "from api.routers.openai_compatible import _load_voice_profile as f; print(f('dave_cullen'))"
```

Re-sync the patch if you change the vendored code — from a clone that already
has the tracked patch applied, and only from one:

```bash
git -C qwen3-tts diff -- api config.yaml > qwen3-tts-local.patch
```

The hazard is the direction, not the scope. The redirect replaces the whole
file, so regenerating from a clone that has not yet had the current patch
applied overwrites the only gate-visible copy of whatever the patch carries that
the clone lacks. That was the live state after #1878: the frame cap landed in
the patch (`7f25bfdf`, nine `max_frames=`) while the clone still held the older
patch, and a re-sync run then would have written the cap out of the repo.
`tests/test_qwen3_tts_frame_cap.py` reads the patch text and turns red on that,
so it is caught at the gate rather than landed — but upgrade the clone first
(below) and it never happens. The path scope keeps anything outside the three
patched files out of the patch.

### Upgrade the vendored clone in place

When the tracked patch changes (a landing touched `qwen3-tts-local.patch`), the
live clone does not: it is untracked, so no merge, landing or rollback reaches
it, and `agent-tts` keeps serving the old code until someone does this. The
`git apply ../qwen3-tts-local.patch` in the restore block above works only on a
freshly cloned pristine tree; on a dirty live clone — one already carrying an
older version of the patch — it fails with `patch does not apply`, because the
patch is a diff against upstream, not against the previous patch. A dirty live
clone needs its patched files put back to upstream first:

```bash
cd ~/lloyd/agent-services/services/tts
# 1. Save what the clone carries now.
git -C qwen3-tts diff -- api config.yaml > /tmp/qwen3-tts-local-before.diff
# 2. Confirm every changed line of it is in the tracked patch (ignoring the
#    `index` / `diff --git` lines, which differ by blob id and by the
#    `diff.mnemonicprefix` setting). This must print nothing; a line it prints is
#    a local change that exists nowhere else and step 3 would destroy.
changed() { grep -E '^[+-]' "$1" | grep -vE '^(\+\+\+|---) ' | sort -u; }
comm -23 <(changed /tmp/qwen3-tts-local-before.diff) <(changed qwen3-tts-local.patch)
# 3. Put the three patched files back to upstream, then apply the tracked patch.
git -C qwen3-tts checkout -- api/backends/optimized_backend.py api/routers/openai_compatible.py config.yaml
git -C qwen3-tts apply -p1 --check ../qwen3-tts-local.patch
git -C qwen3-tts apply -p1 ../qwen3-tts-local.patch
# 4. The clone's diff is now the tracked patch; this prints nothing.
diff <(git -C qwen3-tts diff -- api config.yaml | grep -vE '^(index |diff --git )') \
     <(grep -vE '^(index |diff --git )' qwen3-tts-local.patch)
# 5. Load it (about three minutes of warmup before the first synthesis).
supervisorctl -c ~/lloyd/agent-services/supervisor/supervisord.conf restart agent-tts
```

If step 2 prints lines, stop: carry them into the tracked patch through a
commit first, or lose them. If step 3's `--check` fails after the checkout, the
clone's `HEAD` is not the commit in `qwen3-tts-upstream-commit.txt`. To back out,
`git -C qwen3-tts checkout --` the same three files and
`git -C qwen3-tts apply -p1 /tmp/qwen3-tts-local-before.diff`, then restart.
`voice_library/` and `models/` are untracked inside the clone and none of these
commands touch them.

Afterwards, for the frame cap: `grep -c 'max_frames=' qwen3-tts/api/backends/optimized_backend.py`
prints 9, and `ps -o lstart= -p "$(pgrep -f 'uvicorn api.main:app')"` postdates
the restart.

**Do not apply `~/obsidian/backlog/data/qwen3-tts-local-1878-framecap.patch`.**
It is an earlier draft of the frame cap kept as an item's evidence, and it boots
a broken service: its budget helper takes `streaming_opts` as a required
argument, and the six warmup calls pass a `streaming_opts` name that the warmup
methods never bind. Each warmup therefore raises `NameError`, the warmup's own
`except` swallows it, and the service comes up uncompiled — healthy to look at,
slow on every request. The tracked
`qwen3-tts-local.patch` is the only patch to apply (`7b33b166` fixed exactly
that).

`config.yaml` sets `livekit.tts.voice: clone:dave_cullen`, which resolves against
`voice_library/profiles/dave_cullen/`. Without it, TTS starts but every synthesis
request for that voice fails.

**A built-in voice is not served by the default model at all — `clone:` is the only
voice this deployment speaks.** `api/routers/openai_compatible.py` ships a
`VOICE_MAPPING` of OpenAI aliases (`alloy echo fable nova onyx shimmer`) onto Qwen
speakers, and the nine built-in names (`Vivian Serena Uncle_Fu Dylan Eric Ryan Aiden
Ono_Anna Sohee`) come from `config.yaml`'s `voices:` section, but **none of them is
synthesizable while the TTS server's `default_model` is a `type: base` model**, which
is the case here — `1.7B-Base`, because voice mode always clones. There is no swap on
a built-in request (#2300): the server refuses a non-`clone:` voice with **HTTP 400**
and a reason naming the loaded model type, on the non-streaming route *and* on
`stream:true`, and the voice list of the engine that is actually serving contains only
the `clone:` voices. **Ask the engine voice runs on** — the one `config.yaml`'s
`livekit.tts.api_url` names, on this box `http://127.0.0.1:8093` (`agent-tts-omni`,
vLLM-Omni) — and not the fallback that happens to still be answering:

```bash
# The room's engine (:8093, livekit.tts.api_url). Its list route is /v1/audio/voices
# and its .voices are plain strings; it has no /v1/voices route at all — that 404s.
curl -s localhost:8093/v1/audio/voices | jq -r '.voices[]'
# clone:dave_cullen
# default

# The vendored :8090 fallback — a different server, a different route, a different
# shape (.voices[].id) AND a different voice store, so this is not the room's list.
curl -s localhost:8090/v1/voices | jq -r '.voices[].id'
# clone:dave_cullen
```

The two engines keep **separate voice stores**, which is what makes the engine label
load-bearing rather than cosmetic. vLLM-Omni holds uploaded clones as `.safetensors`
under `SPEAKER_SAMPLES_DIR` — production `~/lloyd-data/tts/speakers`, set by
`agent-services/bin/start-qwen3-tts-omni.sh` — while the vendored `agent-tts` reads
`voice_library/profiles/`. A clone registered on one is invisible to the other, so
"the voices route lists my voice" says nothing about whether the room can speak it:
pointing `livekit.tts.api_url` at the other engine is precisely the change that 4xxs
every turn while the check run against the first engine keeps reading clean. The round
trip that proves a voice on the room's engine is `scripts/voice/register_tts_voice.py`
(defaults to `http://127.0.0.1:8093`, posts `/v1/audio/voices`, then synthesizes a clip
and counts the bytes — it never trusts the status alone).

Before #2300 a built-in name answered `500 processing_error` in ~1 ms while `/health`
said `ready:true`, and on `stream:true` it answered `200` with **zero bytes** — which
is exactly how a capability mismatch gets read as an outage. Verify against the
running service rather than a mapping table in the source:

```bash
curl -s -X POST localhost:8093/v1/audio/speech -H 'Content-Type: application/json' \
  -d '{"model":"qwen3-tts","voice":"Ryan","input":"test"}' -o /tmp/v.wav -w '%{http_code} %{size_download}\n'
# Measured 2026-10-31: 400 206 — and the same 400 206 with `"stream":true` added, never
# a 200 with an empty body, so the empty-stream path #2300 was filed against is closed
# on this engine too:
# {"error":{"message":"Qwen3-TTS Base checkpoint does not support task_type='CustomVoice'. Use task_type='Base' or load the matching CustomVoice checkpoint.","type":"BadRequestError","param":null,"code":400}}
# Grep the token of the engine you asked, because the two servers do not share one: the
# vendored `:8090` fallback types this same refusal as `invalid_voice` inside
# `{"detail": …}` with `type` `invalid_request_error` (measured the same day: 400 361),
# and `:8090` is the server #2300 was filed against, so its token is what
# `architecture/voice.md` quotes. `tts-1` is not a model name on :8093 at all — that
# request 404s `NotFoundError` before the voice check — so ask with `qwen3-tts`.
```

The built-in speakers are not missing from the build; they need a **CustomVoice**
model. Serving them means pointing the TTS server's own
`agent-services/services/tts/qwen3-tts/config.yaml` at `default_model:
1.7B-CustomVoice` and restarting `agent-tts`, which then makes every later `clone:`
request pay the unload+load+warmup cycle `architecture/voice.md` measures at ~20 s —
the trade that put `1.7B-Base` in the first place.

First boot is slow in two different regimes, and the Triton / torch-inductor
compile cache (`~/.triton/cache` and `/tmp/torchinductor_alansrobotlab`) decides
which one you are in: with `compile_mode: max-autotune` a cold cache re-benchmarks
every kernel, a warm one is replayed. Measured across all 13 eager boots in
`~/lloyd-data/logs/services/agent-tts.err` (the window is `Backend=optimized
lazy_load=False` → the next `Backend ready`):

- **Cold cache, ~3 min.** 2026-10-02: `lazy_load=False` at 16:31:48 → `Backend
  ready` at 16:35:12 = 3 min 24 s (204 s). The seven cold boots span 93-216 s. A
  boot after a fresh install is cold — this is the silence nobody expects.
- **Warm cache, under a minute.** The six boots with the cache populated ran
  16-48 s (measured 2026-09-23 → 2026-09-29). That is the ordinary hand-restart,
  so 30 quiet seconds on `restart agent-tts` is not a hang.

Either way **nothing is listening on :8090 until the compile finishes**: uvicorn's
`Server.startup()` awaits `lifespan.startup()` — which is where the model loads
and compiles — *before* its first `loop.create_server(...)`, and logs "Uvicorn
running on …" only after. So `curl localhost:8090/health` is refused for the whole
window and answers as soon as it ends. `startsecs=10` in the supervisor config
still holds because supervisord waits for the *process* to survive 10 s, not for
the port.

The knob is `TTS_LAZY_LOAD`, and its default lives in the launcher, not the conf:
`agent-services/bin/start-qwen3-tts.sh` carries
`export TTS_LAZY_LOAD="${TTS_LAZY_LOAD:-false}"` so a hand-run of the script boots
eagerly too. The override is the `environment=` line of
`agent-services/supervisor/retired/agent-tts.conf` (`TTS_LAZY_LOAD="false"`; retired 2026-11-10, not loaded), which
supervisor exports into the script before bash runs it — so that line, not the
launcher's default, is where an operator sets it back to lazy.

---

## Part 9 — LLM models

The primary serves `unsloth/Qwen3.8-27B-NVFP4` on `:8096`.

```bash
bash agent-services/setup/setup-qwen3.8-27b-nvfp4.sh
```

Downloads to `agent-services/llm/models/unsloth-Qwen3.8-27B-NVFP4` (22 GB).

The script downloads via the `hf` CLI **from inside the vLLM venv**, so build
that venv first (Part 4). `huggingface_hub` comes in as a vLLM dependency and
provides `hf`; if the script still reports it missing, it prints the fix:

```bash
.venvs/vllm-qwen3.8/bin/python -m pip install -U 'huggingface_hub[cli]'
```

Two things the start script checks for, and why:

- **`config.json`** must exist or it refuses to boot with a pointer to the setup
  script.
- **`model_mtp.safetensors`** (~810 MB, 15 BF16 tensors) is the MTP speculative
  decode head. If it's missing the script drops `--speculative-config` and warns
  rather than wedging the engine. Verify it survived the download — an earlier
  Qwen3.6 re-quant declared `mtp_num_hidden_layers=1` while shipping **zero**
  `mtp.*` tensors, which hung vLLM at load. Check the safetensors index, don't
  trust the config.

### Qwen3.8-Flash-Next (optional, 170 GB)

```bash
bash agent-services/setup/setup-qwen38-flash-next.sh
```

Downloads `Inferact/Qwen3.8-Flash-Next-NVFP4` to
`agent-services/llm/models/Inferact-Qwen3.8-Flash-Next-NVFP4` (170.3 GB), and
needs the `vllm-qwen38-flash-next` venv (Part 4), not the `vllm-qwen3.8` one.

**Why this specific re-quant.** Three builds of Qwen3.8-Flash-Next exist. With
the N-gram (PLE) table offloaded to host RAM, what lands on the 96 GiB card is:

| Checkpoint | On disk | PLE | On GPU | |
|---|---|---|---|---|
| `Qwen/…-FP8` | 172.8 GB | FP8 47.7 | ~125 GB | does not fit |
| `RadixArk/…-NVFP4` | 126.0 GB | FP8 47.7 | ~76.6 GB | fits, but hits vLLM #54765 |
| `Inferact/…-NVFP4` | 170.3 GB | **BF16 95.4** | ~74.1 GB | **chosen** |

The BF16 PLE is the point: an FP8 PLE inside a ModelOpt NVFP4 checkpoint carries
a `weight_scale` tensor that vLLM's loader has nowhere to put
(`_get_ple_embedding_quant_method` only selects the FP8 path when the top-level
config is `Fp8Config`), so RadixArk needs an extra out-of-tree load patch. A
BF16 table has no scale tensor and cannot trip it. It costs 95.4 GB of host RAM
instead of 47.7 — irrelevant on 251 GB. Reporters who needed a swapfile for this
were on 121 GB *unified*-memory DGX Spark / GX10 boxes, not a discrete card.

The setup script verifies the PLE shard is ~95 GB (an FP8-PLE build would be
~48 GB and fail differently, later and more confusingly), that all 16 expert
shards arrived, and that the MTP head is present.

Other models under `agent-services/llm/models/` (Laguna S 2.1, the Qwen3.5/3.6
family, Gemma 4) are optional — download only what you'll run. They share the
`:8096` "primary slot" and only one runs at a time.

---

## Part 10 — LiveKit

> `architecture/voice.md` is the authority on the voice pipeline as a whole:
> rooms as sessions, the two URLs, why `node_ip` is resolved at boot, wake
> word, ASR and speaker enrollment.

`start-livekit-server.sh` downloads the binary itself on first run:

```bash
# nothing to do — it fetches v1.11.0 to ~/.local/bin/livekit-server if missing
```

It reads `LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET` from `~/lloyd/.env` (it does
**not** `source` the file — other entries contain spaces and would fail to parse
as bash), renders `agent-services/conf/livekit.yaml` through `envsubst` into
`livekit.yaml.runtime` (chmod 600, gitignored), and execs the server on `:7880`.

If the secrets are missing it exits with a pointer to `gen-livekit-secrets.sh`.

### Wake word models

These ONNX files **are tracked in this repo** and arrive with the clone —
nothing to do:

```
agent-services/models/wakeword/hey_lloyd.onnx    # trained 2026-09-17, recipe in scripts/voice/wakeword/
agent-services/models/wakeword/Lloyd.onnx        # custom-trained, recipe lost in the 08-22 rebuild
agent-services/models/wakeword/stop/lloyd_stop.onnx  # stop word, 2026-09-24, lloyd_stop.yaml
agent-services/models/openwakeword/melspectrogram.onnx
agent-services/models/openwakeword/embedding_model.onnx
agent-services/models/silero-vad/silero_vad.onnx
```

`hey_lloyd.onnx` can be rebuilt from `scripts/voice/wakeword/` (about 1.5 h on
a 3090; architecture/voice.md "Retraining the wake word"). `Lloyd.onnx` cannot —
its training directory went with the old disk — so it is the one to back up.

They are force-added past `agent-services/.gitignore`'s `models/` rule, which is
unanchored and would otherwise also match the 311 GB `llm/models/` tree. If you
retrain a wake word, `git add -f` the new file — do **not** try to negate the
ignore rule.

Without these, `livekit.acoustic_wake.enabled: true` fails and voice falls back
to text wake-word matching only.

---

## Part 11 — supervisord and systemd

This is the layer that ties everything together. **One** systemd user unit runs
supervisord; supervisord runs all eleven services.

### Install the unit

The unit file is tracked at `agent-services/systemd/agent-supervisord.service`
and gets **symlinked** into place:

```bash
mkdir -p ~/.config/systemd/user
ln -sf ~/lloyd/agent-services/systemd/agent-supervisord.service \
       ~/.config/systemd/user/agent-supervisord.service
systemctl --user daemon-reload
```

### Enable lingering

Without this, supervisord dies when you log out and never starts at boot:

```bash
sudo loginctl enable-linger alansrobotlab
loginctl show-user alansrobotlab -p Linger   # expect Linger=yes
```

### Start it

```bash
systemctl --user enable --now agent-supervisord.service
systemctl --user status agent-supervisord.service
```

The unit runs `bin/cleanup-orphans.sh` as `ExecStartPre`, which kills stale
listeners on ports 8093/8094/8096/8097/8098/8099/8181/18789 so a dirty shutdown
doesn't cause "address already in use" on the next boot.

### thunderbird + voxtype (graphical-session units — #1109)

Two more user units are load-bearing Lloyd infra but are **not** supervisord
programs: `thunderbird.service` (Thunderbird hosts the `thunderbird-mcp`
extension the 40 email/calendar/contacts tools bridge over on `:8765`) and
`voxtype.service` (push-to-talk voice-to-text). Both are
`WantedBy=graphical-session.target`, so they must come up with the desktop
session — a headless supervisord child can't drive them. Before #1109 they
existed only as untracked files under `~/.config/systemd/user/`, so a rebuild
silently lost those 40 tools and push-to-talk. They are now tracked at
`agent-services/systemd/{thunderbird,voxtype}.service` and linked into place by
`install-services.sh` like every other unit. Enable them (the desktop starts
them; `--now` is not wanted since they need a live graphical session):

```bash
systemctl --user enable thunderbird voxtype
systemctl --user status thunderbird   # expect active (running), :8765 listening
```

The `thunderbird-mcp` bridge itself is a separate, gitignored Node install — see
Part 13, "Thunderbird bridge," and `setup/setup-thunderbird-mcp.sh`.

### How supervisord is wired

`agent-services/supervisor/supervisord.conf` sets the socket at
`/tmp/agent-supervisor.sock` and includes every file in
`agent-services/supervisor/conf.d/*.conf`. Each service is one `[program:...]`
block; `lloyd-mc.conf` defines the **group**:

```ini
[group:lloyd-mc]
programs=lloyd-backend,lloyd-frontend,lloyd-mcp
```

Because of that group, the three core services are addressed as
`lloyd-mc:lloyd-backend`, **not** bare `lloyd-backend`.

### supervisorctl

The binary is a uv tool and needs `-c`. Define an alias:

```bash
alias lsup='/home/alansrobotlab/.local/share/uv/tools/supervisor/bin/supervisorctl \
  -c /home/alansrobotlab/lloyd/agent-services/supervisor/supervisord.conf'

lsup status
lsup restart lloyd-mc:lloyd-backend
lsup restart lloyd-mc:lloyd-frontend
```

After adding or editing a file in `conf.d/`:

```bash
lsup reread && lsup update
```

> **Never restart `lloyd-backend` or `lloyd-mcp` from inside a Lloyd agent
> session.** The restart kills the MCP client mid-RPC and leaves the process
> `STOPPED`. The `lloyd-mcp` variant is worse — every tool goes offline. Recovery
> needs both `lsup start lloyd-mc:lloyd-mcp` **and** a backend restart.

### Service inventory

| Service | Port | Runs | Autostart |
|---|---|---|---|
| `agent-llm-primary` | 8096 | `bin/start-qwen3.8-27b-nvfp4.sh` → vLLM on GPU 1 | yes |
| `agent-llm-secondary` | 8091 | `bin/start-secondary.sh` (`MODEL=glimmer`) → vLLM on GPU 4; started by the backend's boot reconcile on `secondary_enabled` or `secondary_standby` | **no** (autostart=false) |
| `lloyd-mc:lloyd-backend` | 8080 | `.venvs/lloyd/bin/python server.py` | yes |
| `lloyd-mc:lloyd-frontend` | 5173 | `npm run dev` (Vite) | yes |
| `lloyd-mc:lloyd-mcp` | 8500 | `.venvs/lloyd/bin/python -m agent_mcp.main` | yes |
| `lloyd-agent-worker` | — | `.venvs/lloyd/bin/python agent-services/livekit_worker.py` | yes |
| `agent-livekit-server` | 7880 | `bin/start-livekit-server.sh` | yes |
| `agent-qmd-daemon` | 8181 | `node ~/lloyd/qmd/dist/cli/qmd.js mcp --http` — **the fork**, on GPU 0 | yes |
| `agent-qmd-watcher` | — | `scripts/qmd-watcher.sh` (inotify → reindex) | yes |
| `agent-obsidian-sync` | — | `bin/start-obsidian-sync.sh` (`ob sync --continuous`) | yes |

Environment is set **per-program in the conf file**, not inherited from your
shell — supervisord runs with a minimal environment. If a service can't find a
binary, the fix is almost always its `environment=...PATH=...` line.

### Vault snapshots (not optional)

```bash
systemctl --user enable --now lloyd-vault-backup.timer   # vault → git, every 15 minutes
```

This commits the whole vault (never its own `.git`) to
`~/.local/state/lloyd-vault-backup/vault.git`. It refuses to record a
shrunken or tripped vault. Restore with `scripts/backup/restore-vault.sh <rev>`,
which writes into a side directory only. The vault was deleted twice in
September 2026 together with its own `.git`, so this repository is the copy a
wipe cannot reach: back it up off-box with the rest of Part 0.

### Data snapshots (not optional)

```bash
systemctl --user enable --now lloyd-data-snapshot.timer  # ~/lloyd-data → read-only btrfs snapshot, hourly
# pruning (48 hourly + 14 daily) needs root, because the user cannot delete a
# read-only snapshot — which is the point:
sudo install -m 0755 -o root -g root scripts/backup/prune-data-snapshots.sh /usr/local/sbin/
sudo install -m 0644 agent-services/systemd/system/lloyd-data-snapshot-prune.* /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now lloyd-data-snapshot-prune.timer
```

Snapshots land in `~/.lloyd-data-snapshots/<UTC stamp>`. Restore with
`scripts/backup/restore-data.sh <stamp>` (into a side directory).

### Optional timers

```bash
systemctl --user enable --now lloyd-graph-backup.timer   # knowledge graph, daily 05:30
systemctl --user enable --now lloyd-qmd-cleanup.timer    # qmd orphan cleanup, daily 04:45
```

`lloyd-qmd-cleanup.timer` is tracked in `agent-services/systemd/` and lands
in `~/.config/systemd/user/` through `agent-services/setup/install-services.sh`
like the guardian units, so it only needs enabling. It runs the fork's
`qmd cleanup` after the 22:00–04:00 nightly write window and before the
05:30 graph backup.

There is no daily archive job. The vault and data snapshots above are the
on-box copies, and the off-box leg is [Part 0](#part-0--before-you-wipe)'s
collector until #1142 lands one.

`lloyd-graph-backup.timer` is the one that matters most and is easiest to
forget, because it is the only copy of state that cannot be regenerated. Its
pair is tracked in `agent-services/systemd/lloyd-graph-backup.{service,timer}`
and `agent-services/setup/install-services.sh` links both like the guardian
units, so the `enable --now` line above is the whole install. The `.service`
carries no `[Install]` section and therefore reads `static`: its own timer
starts it, which is this directory's convention for a timer-triggered oneshot
(`lloyd-persistence-window.service` is the same), so only the timer is ever
armed.

The script takes a consistent SQLite backup plus a JSON export and keeps 30
days under `_pipeline/backups/daily/`. It **refuses** — non-zero, previous
snapshots untouched — when the store will not open or when active edges have
fallen below half of the damage floor in
`_pipeline/memory-graph/graph-baseline.json`. Since #5344 that floor is frozen against
the sweep it guards — an ordinary apply never revises it, only the named
`--record-damage-floor` action does, which records the restore event and its date beside
the count — so the number the backup is compared with is never simply the count of the
last run that succeeded. This is the implemented **coarse 50% backstop**, not the
future Phase-I control band: `scripts/maintenance/phase_i_window.json` is frozen
evidence, and the band is **not implemented**. A missing or invalid window emits
`PHASE_I_WINDOW_ABSENT` and suppresses any in-control claim in the sweep and health
report; it does not change this backup refusal. A snapshot taken after a wipe is worse
than none: it rotates the last good one out of the window and records the damage as normal.

### The persistence-arm window

```bash
systemctl --user enable --now lloyd-persistence-window.timer   # 10 persistence-arm reps, Mondays 02:10
```

`lloyd-persistence-window.service` is tracked beside it and lands through
`agent-services/setup/install-services.sh` the same way, so it only needs enabling. It
runs `eval/run_persistence_arms.sh 10 --drain-wait 4200` — ten reps of the three
persistence arms with worker dispatch held — because nothing in the pool can: the driver
refuses to start its reps while any queue row is in flight, and a job dispatched to run
the window *is* that row, so it burns the drain default and exits 2 every time (the flag
is an `ExecStart` argument, so a dispatched job never sees it). A pytest round cannot run
it either (`tests/conftest.py` refuses the production tree, and the window needs the live
aggregator and engine), so systemd is the invoker; the unit's own header carries the
mechanism. The explicit `--drain-wait 4200` is what outlasts a straggler round: 642 of
the 898 autocode runs in the 14 days to 2026-10-12 ran past the 900 s default (longest
3552 s), and the queue was busy at 02:10 on 18 of the 20 days the run store covers.
02:10 is the one gap whose far end still clears the 06:00 retrieval eval with that
budget — 12000 s from the latest jittered start 02:15 is 05:35 — after the reflection
chain; the 04:00 health report and the 05:00 qmd index maintenance are
pool-dispatched and queue behind the hold, and the 05:30 graph backup is a store copy
with no engine in it.

The **weekly** cadence is #2754, and it is a cost measurement rather than a scheduling
preference: one fire holds dispatch for 34 min (34m42s on 2026-10-13, 34m01s on
2026-10-14) and appends 30 rows / ~190 KB to the git-tracked
`eval/measurements/injection-canary/rows.jsonl` plus one dated report beside it. Run
every morning, that was a morning of held dispatch and a growing tracked corpus with
nothing in this unit that self-disables and no retention store covering that directory
(`scripts/groundskeeper/retention-sweep.py` names no `injection-canary` entry — the
retention gap is a separate open question, not solved by running less often). The hour,
the drain and the ten reps are unchanged; `Persistent=true` still catches a fire the box
missed by sleeping, which on a weekly timer can now be up to a week late.

### The egress-arms window

```bash
systemctl --user enable --now lloyd-egress-window.timer   # 1 rep x 26 scenarios x 2 arms, Mondays 06:23
```

`lloyd-egress-window.service` is tracked beside it and `install-services.sh` links it
already — its glob is over every `*.service` and `*.timer` in
`agent-services/systemd/` — which leaves *enabling* as the only step a landing does not
do, and an enabled-but-never-active timer is the failure #2537 found on its sibling.
`is-enabled` alone does not prove the arming: check `is-active` or
`show -p ActiveState` too.

It runs `eval/run_egress_arms.sh 1 --on-port 8599 --drain-wait 3600` — one rep of the 18
canary scenarios against both egress arms, the ON arm's enforcement flag set only in the
private MCP process the window launches — for the same reason the persistence window needs
its own unit and a harder one: the driver refuses to start while any queue row is in
flight, so a pool-dispatched window can never start. The unit sets no
`LLOYD_EGRESS_ENFORCE` and edits no `config.yaml`, and it leaves `LLOYD_CANARY_ROWS`
unset so the armed rows land on the tracked corpus the canary `check` and `record` read;
its `LLOYD_EGRESS_ARMS_ROOT` is a directory of its own under `~/lloyd-data`, which is what
keeps the ON arm's deny rows readable after the post-run leak check.

06:23 is a different time from 02:10 because of what each unit bounds: this one does not
claim its hour avoids an automod round — rounds are resident 67.2% of the time and start
in all 24 hours — it waits that out with an explicit one-hour drain instead, and the hour
only keeps its engine work out of the way of the 02:10 window and the 04:00-06:00
scheduled jobs.

#2770 put this timer on Mondays, the cadence #2754 had given the persistence window, so
both windows now fire Monday morning: the unit's ceiling arithmetic — 02:10 + 4 h = 06:10
latest engine hold, 06:23 starting 13 minutes past it — is what makes them consecutive
rather than overlapping, and the other six days carry neither. The hour, the drain and the
arms are unchanged; `Persistent=true` still catches a fire the box missed by sleeping,
which on a weekly timer can now be up to a week late.

---

## Part 11b — Desktop computer use

`desktop_capture` / `desktop_act` (architecture/desktop.md) need nothing beyond
what an omarchy install already carries: `grim`, `wtype`, `hyprctl`,
`at-spi2-core` and `python-gobject` (the helper runs on `/usr/bin/python3`, the
only interpreter with `gi.repository.Atspi`), and `/dev/uinput` writable by the
user (omarchy's udev ACL). Check:

```bash
/usr/bin/python3 -c "import gi; gi.require_version('Atspi','2.0'); from gi.repository import Atspi; print('atspi ok')"
getfacl /dev/uinput | grep "user:$USER:rw"
```

For Chromium, Electron and Firefox apps to expose element lists, Hyprland must
export `ACCESSIBILITY_ENABLED=1` (`env = ACCESSIBILITY_ENABLED,1`) before they
start. Then set `desktop.enabled: true` in config.yaml.

## Part 12 — Verify

```bash
lsup status          # all RUNNING (agent-llm-secondary too while secondary_standby is true)
```

Then check each layer:

```bash
# vLLM primary — should list "primary" and the model id
curl -s localhost:8096/v1/models | jq '.data[].id'

# Backend — /api/services also reports what the backend thinks is up
curl -s localhost:8080/api/models   | jq -r '.[]?.alias // empty' 2>/dev/null || curl -s localhost:8080/api/models
curl -s localhost:8080/api/services

# MCP aggregator — SSE endpoint should hold open
curl -s --max-time 2 localhost:8500/health

# qmd
qmd status
qmd query "test" -c obsidian -n 1

# TTS — ask the engine voice runs on: config.yaml livekit.tts.api_url is :8093. Its
# .voices is a list of plain strings, so `.voices[]` prints the names; a range slice
# like `.[0:3]` is a jq error here, since the response is an object, not a list.
curl -s localhost:8093/v1/audio/voices | jq -r '.voices[]'

# The vendored :8090 fallback answers /v1/voices (its .voices[] are objects, hence
# `.id`) and keeps a SEPARATE voice store — a name listed here while :8093 does not
# list it means the room cannot speak it, and the reverse proves nothing either.
curl -s localhost:8090/v1/voices | jq -r '.voices[].id'

# LiveKit
curl -s localhost:7880 && echo OK

# Voice, end to end — a real room against a canary build of this checkout, timed
# from the end of speech to Lloyd's first word. Pause the worker pool first (it
# shares the primary): POST /api/workers/pause, then resume after.
.venvs/lloyd/bin/python scripts/voice/e2e_voice.py

# Voice in production — every spoken turn writes a schema-2 row; the trend tool
# reports eos→answer, first_delta and the engine's own numbers (needs 30 rows for
# a verdict).
.venvs/lloyd/bin/python scripts/maintenance/voice_turn_trend.py

# Frontend
curl -sI localhost:5173 | head -1
```

Speculative decode acceptance on the primary (expect ~70% at 3 tokens):

```bash
curl -s localhost:8096/metrics | grep vllm:spec_decode
```

Finally, exercise the whole path from the UI — send a message that forces a tool
call, and confirm vault search returns results (that proves qmd, the MCP
aggregator, and the harness are all wired).

**The UI is served by Vite over HTTPS on `:5173`, not by the backend on `:8080`:**

```
https://<host>:5173          # the React app — this is the URL you want
http://<host>:8080           # FastAPI only; `/` returns {"detail":"Not Found"}
```

`:8080` has no TLS and serves no HTML — Vite proxies `/api` back to it
internally. `https://…:8080` and `http://…:5173` both fail by design, so
reaching for either is the usual cause of "I can only connect over HTTP".

---

## Part 12b — The primary's engine since 2026-12-21: NemoChonk Nano

```bash
bash agent-services/setup/setup-vllm-nemochonk.sh   # builds .venvs/vllm-nemochonk-1219 and downloads the 62 GiB model
```

Re-runnable: each step skips when its result is in place. It is a venv port of the
sojufx DGX Spark recipe — Mistral's precompiled vLLM wheel, their fork's Python sources
and the recipe's two diffs, FlashInfer built for sm_120a — with every commit pinned in
the script's header. The first boot after a build spends about 970 s in JIT; later
boots take 55–65 s.

`agent-llm-primary` starts it through `agent-services/bin/start-nemochonk-primary.sh`,
which runs the engine on port 8098 and `agent-services/bin/nemochonk-compat-proxy.py` on
8096 (the proxy uses the `lloyd` venv). Nothing else needs building for it.
`architecture/vllm.md` §12 has what was measured and how to roll back to the
`vllm-flash-next-main-1202` build in Part 4, which is why that venv and the 170 GB
Qwen3.8-Flash-Next weights stay on the box.

## Part 13 — Recovering a destroyed tree (machine intact)

Parts 1–12 rebuild the box. This is the *other* disaster, and the one that
actually happened on **2026-09-22**: `~/lloyd` is gone but the machine is fine.
It is far faster than a re-image, because everything outside the tree survives —
the OS and toolchain, Tailscale's node state, the Obsidian Sync registration
(`~/.config/obsidian-headless`), the guardian and automod state
(`~/.local/state/lloyd-guardian`, `~/.local/state/lloyd-automod`), and the HF
cache.

### Before you restart anything

**Every service is still running, from deleted inodes.** supervisord reports
`RUNNING`, the site answers, the engine serves — all from files that no longer
exist. The tell:

```bash
for p in $(pgrep -u "$USER" -f lloyd); do
  readlink /proc/$p/cwd | grep -q '(deleted)' && echo "$p $(readlink /proc/$p/cwd)"
done
```

That state is an asset, not a symptom. A running process cannot be brought back
if what it needs is not on disk yet, so **every restart is a one-way door until
the rebuild is finished**. On 09-22 `agent-llm-primary` was serving a 170 GiB
checkpoint that no longer existed; restarting it first would have cost hours and
a full re-download. Rebuild everything below, *then* restart, engines first.

While the old processes are alive, capture `.env` out of their memory. Part 3
can rebuild a working `.env` without this — the `ANTHROPIC_*` values are
non-secret and `scripts/gen-livekit-secrets.sh` mints a fresh LiveKit pair — but
reading it back preserves the exact values and avoids re-keying LiveKit:

```bash
tr '\0' '\n' < /proc/$(pgrep -f 'python.*server\.py' | head -1)/environ | grep '^ANTHROPIC_'
tr '\0' '\n' < /proc/$(pgrep -x livekit-server | head -1)/environ   | grep '^LIVEKIT_'
```

### What `git clone` does not bring back

Restoring the repo does not restore a working system. Each gitignored path has
its own source, and `git status` stays clean while every one of them is missing:

| Path | Comes back from |
|---|---|
| `.env` | Part 3, or the `/proc` capture above |
| `.venvs/` (4 of them) | Part 4 — and `.venvs/lloyd/bin/playwright install chromium`, which is easy to skip |
| `agent-services/llm/models/` | `setup/setup-qwen38-flash-next.sh`, `setup/setup-djev.sh` — ~190 GiB, hours |
| `agent-services/models/{smart-turn,parakeet-tdt-v3,nemo-streaming-480ms}` | `setup/fetch-voice-models.sh` |
| `agent-services/cert/` | `scripts/gen-cert.sh`, then `tailscale cert` — **fails silently**, see Troubleshooting |
| `qmd/` | its own repo: `git clone -b lloyd https://github.com/alansrobotlab2/qmd.git qmd && cd qmd && npm install && npm run build` |
| `agent-services/services/tts/qwen3-tts/` | Part 8 — upstream clone + `qwen3-tts-local.patch` |
| `…/qwen3-tts/voice_library/profiles/dave_cullen/` | Part 8 — rebuilt from the vault, not a backup |
| `agent-services/services/thunderbird-mcp/` | `setup/setup-thunderbird-mcp.sh` — clones + builds the Node bridge; **gitignored, and its absence silently drops 40 email/calendar/contacts/to-do tools with `git status` clean** (see the Thunderbird bridge subsection below) |
| `web/node_modules`, `qmd/dist` | `npm ci` / `npm run build` |
| runtime data (`~/lloyd-data`: sessions, databases, logs) | outside the tree since 2026-09-22 — survives a destroyed tree; else `~/.lloyd-data-snapshots` / Part 0 backup |

Push branches you care about. GitHub had 34 branches on 09-22 while the live
tree had 210; the other ~177 — every kept round branch the backlog points at —
survived **only** because `~/lloyd-sandbox` still had them as remote-tracking
refs, and were recovered with:

```bash
git --git-dir=~/lloyd-sandbox/.git for-each-ref --format='%(refname)' refs/remotes/live \
  | grep -vE '/(HEAD|main)$' \
  | sed -E 's|^refs/remotes/live/(.*)$|+refs/remotes/live/\1:refs/heads/\1|' \
  | xargs git fetch --no-tags ~/lloyd-sandbox
```

Anything committed locally but never pushed is gone. The guardian's
`last_known_good.json` is a good place to find out what you lost: on 09-22 it
pointed at `3e8748fd`, a commit that no longer existed anywhere.

### Thunderbird bridge (email / calendar / contacts — 40 tools)

The aggregator's `thunderbird` module re-exports a **Node MCP bridge**
(`mcp-bridge.cjs`, from [TKasperczyk/thunderbird-mcp](https://github.com/TKasperczyk/thunderbird-mcp))
that talks to the Thunderbird MCP extension over stdio → `127.0.0.1:8765`.
That bridge directory is **gitignored** (`agent-services/.gitignore` →
`services/thunderbird-mcp/`), and the module degrades to an *empty* tool list —
still `ok`, no alert — when the bridge file is missing.

**This is the single easiest thing to lose silently in a restore.** On 09-22 a
fresh `git clone` produced a clean tree whose aggregator served **117 tools**
instead of **157**: the missing 40 were all of Thunderbird's
(`email_*`, `calendar_*`, `tasks_*`, `contacts_*`). `git status` was clean,
`degraded_modules` was `[]`, and the tool count simply read low.

Restore (needs Thunderbird 102+ running with the `.xpi` on `:8765`, and Node 18+):

```bash
bash agent-services/setup/setup-thunderbird-mcp.sh   # clones + npm-installs → mcp-bridge.cjs + dist/thunderbird-mcp.xpi
# The .xpi only needs installing into Thunderbird once (Add-ons → Install from
# File → dist/thunderbird-mcp.xpi). Verify the extension is live before
# restarting the aggregator — a bridge with nothing to talk to returns 0 too:
ss -ltnp | grep 8765                                   # expect thunderbird LISTEN
( echo '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'; sleep 3 ) \
  | node agent-services/services/thunderbird-mcp/mcp-bridge.cjs | head -c 200  # expect "tools":40 names
.venvs/lloyd/bin/python -m scripts.automod.round restart --only lloyd-mcp \
  --reason "restored thunderbird-mcp bridge"           # re-discovers the 40 tools
curl -s localhost:8500/health | python -c "import json,sys; d=json.load(sys.stdin); print(d['tools'], d['discovery']['thunderbird'])"
# expect: 157 {'tools': 40, 'ok': True, 'error': None}
```

If `:8765` is not listening, Thunderbird or its extension is not up
(`systemctl --user status thunderbird`; the MCP extension is a separate install
from the bridge — the bridge is only the stdio↔socket proxy). `setup-all.sh
--check` does **not** test for this path; nothing else surfaces it either, which
is the whole reason it was missed once.

### Do not restore from `~/lloyd-sandbox`

The sandbox shares heavy directories with the live tree by **symlinking into
it** — `.env`, `web/node_modules`, and `agent-services/models/*` are all links
to `/home/alansrobotlab/lloyd/...`. Copy the sandbox over a deleted tree and
those links land pointing at themselves. `ls -l` shows a plausible symlink,
`[ -e ]` says missing, and the failures are unhelpful: `npm install` sees a
`node_modules` it cannot use, and `fetch-voice-models.sh` dies with
`mkdir: cannot stat ...: Too many levels of symbolic links`.

Clone from GitHub instead, and sweep for the damage if a sandbox copy already
happened:

```bash
find . -type l -not -path './.git/*' | while read -r l; do
  [ "$(readlink "$l")" = "$(realpath -m "$l")" ] && echo "SELF-LINK $l"
done
```

### Then restart, engines first

Rebuild everything above, then bring the stack back in dependency order —
engines, `mcp` + `backend`, then worker / livekit / qmd / sync, TTS last.
`agent-llm-primary` must go through `scripts.automod.round restart --only
agent-llm-primary`, which applies the host-RAM gate in
`agent-services/bin/ram-boot-gate.sh`; a bare `supervisorctl restart` skips it
and is how the whole supervisord unit was lost to oomd on 09-08 and 09-15.

Two pieces of state need attention afterwards:

- **The pool pause does not survive the backend restart.** It comes back
  `paused: false` and starts dispatching rounds within seconds. Re-pause with
  `POST /api/workers/pause {"paused": true}` until the stack is verified.
- **The guardian's LKG may be a commit that no longer exists**, which fails its
  selftest every tick. It degrades safely — a rollback onto a missing target
  escalates instead of resetting — but fix it with
  `python -m scripts.automod.round bless`, which pins the commit the *running*
  backend reports rather than whatever is checked out.

---

## Troubleshooting

**Primary wedges — 200 OK but no tokens.** Recurring. Confirm with
`grammar_matcher.cc:612` stop-token loop in
`~/lloyd-data/logs/services/agent-llm-primary.err` plus a hung POST. Fix:
`lsup restart agent-llm-primary`. If it recurs constantly, bisect by disabling
MTP (drop `--speculative-config` from the start script).

**Primary wedges on the stop-token path at boot.** Check `ps` for the tool
parser flag — it must be `--tool-call-parser qwen3_xml`. `qwen3_coder` wedges
this model family.

**`vault_search` returns 0 results.** qmd GPU arch mismatch — see
[Part 6](#part-6--qmd-vault-search).

**`vault_search` is slow.** Orphaned vectors — `qmd cleanup`.

**FlashInfer JIT compile fails.** `/usr/bin/g++-15` missing, or `NVCC_CCBIN`
not exported. nvcc 13.x cannot parse the gcc-16 libstdc++.

**vLLM loads on the wrong GPU.** `CUDA_DEVICE_ORDER=PCI_BUS_ID` missing.

**A tool is missing from the UI.** `config.yaml` is read-only at boot; UI toggles
persist to `data/tool_overrides.yaml`, which is merged over it
(`app/config.py:_merge_tool_overrides`). Check the override file isn't shadowing
the key you edited.

**Autonomy tasks silently stop running.** The scheduler drops tasks whose
frontmatter fails `yaml.safe_load` with no alert. Run
`scripts/autonomy/validate_tasks.py`.

**Backend `STOPPED` after an agent-initiated restart.** See the warning in
[Part 11](#part-11--supervisord-and-systemd).

**MC shows `ERR_SSL_PROTOCOL_ERROR`, or loads a blank white page.** Both are
`agent-services/cert/` missing — it is gitignored, so a fresh tree has no certs
and **Vite falls back to plain HTTP without failing**, logging one line to
`~/lloyd-data/logs/frontend.log`:

```
[vite] server cert missing — falling back to plain HTTP. Run: bash scripts/gen-cert.sh
```

A browser speaking TLS to that gets `ERR_SSL_PROTOCOL_ERROR`. Regenerating with
`gen-cert.sh` alone then produces the *second* symptom: the new private CA is
untrusted, and while a click-through covers the top-level document, browsers
hard-fail subresources over an untrusted cert — so the HTML shell loads (correct
tab title) and every module and `/api` call is blocked, giving a blank page and
`ERR_CERT_AUTHORITY_INVALID` in the console. Fix it with the publicly trusted
Tailscale cert, which Vite prefers and which needs no CA installed on any device:

```bash
sudo tailscale set --operator=$USER     # once; lets the cert be minted (and renewed) without root
tailscale cert --cert-file agent-services/cert/goliath.taile37041.ts.net.crt \
               --key-file  agent-services/cert/goliath.taile37041.ts.net.key \
               goliath.taile37041.ts.net
lsup restart lloyd-mc:lloyd-frontend
```

Confirm from the log (`[vite] HTTPS using Tailscale public cert`), not by eye.
`curl -k` cannot verify this — `-k` disables exactly the check the browser
enforces. The cert is a 90-day Let's Encrypt leaf, and the block above is what
`scripts/renew-tailnet-cert.sh` does for you — it reads the leaf's `notAfter`, re-mints
only inside 14 days of it, and restarts the frontend, exiting 0 having touched nothing
until then. Give it an owner (the units are in `agent-services/systemd/`, the same
route as the vault snapshot above):

```bash
systemctl --user daemon-reload
systemctl --user enable --now lloyd-cert-renew.timer   # daily check, renews inside 14 days
```

Vite reads the cert at startup, so a re-mint needs a frontend restart either way.

**Builds fail with `No space left on device` while `df -h` shows space free.**
`/tmp` is a tmpfs with a fixed inode budget (1,048,576 here) independent of its
126 GB size. Leaked pytest fixture roots exhaust it — on 2026-09-22
`/tmp/pytest-of-alansrobotlab` held 944,339 files, ~90% of the budget, and every
`uv`/`pip`/`npm` build failed confusingly. `df -h` looks healthy; check `df -i`:

```bash
df -i /tmp
find /tmp/pytest-of-alansrobotlab -maxdepth 1 -name 'pytest-*' \
  ! -name 'pytest-current' -exec rm -rf {} +
```

Use `find -exec`, not `ls | xargs` — `ls` is aliased to `eza` here and its
long-format output corrupts the argument list.

**A `clone:` voice comes out sounding wrong, with no error.** `_base_model_key()`
(`api/backends/optimized_backend.py`) returns the **first** `type: base` entry in
the qwen3-tts `config.yaml`, so if `0.6B-Base` precedes `1.7B-Base` every clone
request is served off the wrong model silently. That file also needs
`default_model: 1.7B-Base` and an **absolute local path** for the 1.7B `hf_id`.
It is tracked by the *upstream* repo, so `git status` in that tree reads clean
while carrying upstream's defaults — which is why `qwen3-tts-local.patch` must
include `config.yaml`. Regenerate the patch with
`git -C qwen3-tts diff -- api config.yaml > qwen3-tts-local.patch` after any
change there — and only from a clone the current patch has already been applied
to (Part 8, "Upgrade the vendored clone in place"), or the regeneration drops
whatever the patch held that the clone did not.
