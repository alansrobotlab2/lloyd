---
segment: architecture
tags: [architecture, lloyd, infrastructure, supervisord, systemd]
type: reference
status: implemented
date: 2026-12-15
---

# Infrastructure

Everything runs **directly on the host** under one supervisord, itself a
systemd `--user` unit. There is no container in the loop: the distrobox
setup this doc used to describe was retired with the move to the in-process
harness. `SETUP.md` is the rebuild authority (packages, venvs, secrets,
what to back up); this is the running shape.

## Host

| Property | Value |
|---|---|
| OS | Omarchy (Arch Linux), kernel 7.2 |
| CPU / RAM | 32 threads / 251 GiB |
| Production tree | `~/lloyd` — a saved file is a deploy |
| Development clone | `~/lloyd-sandbox` (remotes `origin` = GitHub, `live` = `~/lloyd`), lands as a PR |
| Automod worktrees | `~/lloyd-work/SM_<stamp>/`, cut from live `main` per round |
| Vault | `~/obsidian` (Obsidian Sync, headless via `agent-obsidian-sync`) |
| Secrets | `.env` (gitignored), expanded into `config.yaml` `${VAR}` placeholders at boot |
| Python venvs | `.venvs/lloyd` (backend, aggregator, voice worker), `vllm-nemochonk-1219` (primary, served since 2026-12-21), `vllm-flash-next-main-1202` (the Qwen3.8-Flash-Next build the primary served until then, now the revert target), `vllm-flash-next-main-1110` (the 11-10 build, first revert target), `vllm-flash-next-main-1012` (the 10-12 build), `vllm-flash-next-main` (the 09-17 build), `vllm-djev` (djev's engine), `vllm-omni` (the voice TTS's), `vllm-qwen4-moe-1208` (the secondary's since 2026-12-08, pinned by its conf), `qwen3-tts`. Two more are named by launchers and **not installed**: `vllm-qwen38-flash-next` and `vllm-qwen3.8` — see §Model slots |
| State outside the repo | `~/.local/state/lloyd-automod/` (ledger, rounds, clusters), `~/.local/state/lloyd-guardian/` (pinned guardian snapshot), `~/.local/share/<channel>/` (youtube `seen.json`) |

## GPUs

`nvidia-smi` indices. `/dev/nvidiaN` does **not** match these numbers, and
neither does the CUDA runtime left to itself — without
`CUDA_DEVICE_ORDER=PCI_BUS_ID` it orders devices by capability, which is why
every launcher that sets it calls it mandatory.

Every program that touches a GPU does set it, but **not in one place**, and
this doc claimed otherwise until 2026-09-11 ("in every program's
environment") — worth correcting rather than dropping, because the wrong
half is exactly the half you would check. Four programs set it in the
supervisord `environment=`: `agent-tts-omni`, `lloyd-agent-worker`,
`agent-qmd-daemon`, `agent-qmd-watcher`. That list was four until 2026-10-09
added `agent-tts-omni.conf`, and the sentence still said *four* a week later;
it was five until 2026-11-10 retired the vendored TTS server. A count in prose is worth no more than the drop-in
directory it was read out of, which is why
`tests/test_infrastructure_gpu_inventory.py` reads the confs rather than this
line. The four live engine launchers export it themselves —
`agent-services/bin/start-nemochonk-primary.sh` (with `CUDA_VISIBLE_DEVICES=1` on the next
line; the primary's since 2026-12-21), `start-secondary.sh` (taking the conf's
`GPU="4"`, the card it moved to on 2026-12-08; before either exec it reads the card through
`agent-services/bin/gpu-mem.sh` — see the preflight in `architecture/djev.md`),
`agent-services/bin/start-djev.sh` (`:266-267`, taking its conf's `GPU="2"` — GPU 2's conf
sets no `environment=` pin, so for the card's live tenant this launcher is the only pin
that exists), and `agent-services/bin/start-qwen3-tts-omni.sh`.
The retired vendored server's `agent-services/bin/start-qwen3-tts.sh` exports it too, for
the day it comes back; it was in this list as a live launcher until 2026-11-10, and
`start-djev.sh` was missing from it, which is what a prose count with no conf behind it
costs. **No LLM program
names it in `environment=` at all**, so a `supervisorctl` dump of the primary's
environment shows no pin and the pin is nonetheless there. The retired
vendored TTS server was pinned twice, in both places, to the same device;
`agent-tts-omni` is the one pinned by **card UUID** rather than by index, in
both places too.

Read the launcher, not only its header: until 2026-09-24 (#1447)
`start-qwen3-tts.sh` said "(GPU 1)" on line 4 while exporting
`CUDA_VISIBLE_DEVICES=0` twenty lines down. The export was the correct half —
GPU 0 is the RTX 3090 this table puts that engine on, whichever of the two TTS
servers is answering for voice — and the header now says so;
`tests/test_gpu_placement_comments.py` holds the two in step.

| GPU | Hardware | VRAM | Serves |
|---|---|---|---|
| 0 | RTX 3090 | 24 GB | the desktop, the LiveKit voice worker (`lloyd-agent-worker`), and qmd: the daemon's embedding model and reranker (`agent-qmd-daemon`, `:8181`) and the watcher's re-embeds (`agent-qmd-watcher`). Until 2026-11-10 it also held the vendored TTS server (`:8090`, the fallback since 2026-10-09, now retired to `supervisor/retired/agent-tts.conf`); qmd spent 2026-11-10 to 12-08 on GPU 4 because the watcher's embed could not fit beside two TTS servers, and came back once GPU 4 was wanted for another use. This is the gen-4 slot (GPU 4's gen-3 slot cost the fallback rerank +16%) |
| 1 | RTX PRO 6000 Blackwell | 96 GB | the primary LLM, vLLM (`agent-llm-primary`) |
| 2 | RTX 3090 | 24 GB | djev, DiffusionGemma on vLLM (`agent-djev`) at `GPU_UTIL=0.97` since 2026-09-20, see [[djev]]. The secondary LLM (`agent-llm-secondary`, llama.cpp until 2026-12-08) shared this card as an either/or until it moved to GPU 4 and to vLLM on that date, and a third conf pinned it until #4029 removed that on 2026-11-11 |
| 3 | RTX 3090 | 24 GB | Qwen3-TTS 1.7B on vLLM-Omni (`agent-tts-omni`, `:8093`) — the TTS the voice path actually uses since 2026-10-09, UUID-pinned to this card by both its conf and its launcher; its two `VLLM::StageEngineCoreProc` stages are the ~9.6 GB resident here, see [[voice]] |
| 4 | RTX 3090 | 24 GB | the secondary LLM since 2026-12-08 (`agent-llm-secondary`, `:8091`): Muse Glimmer 1.5 30B NVFP4 + DFlash-2 drafter on vLLM since 2026-12-20, Qwen4-35B-A3B W4A16 before; on standby (`secondary_standby: true`, `secondary_enabled: false`), so nothing routes to it — see [[vllm]] "The secondary on GPU 4". Added 2026-10-07 alongside GPU 3; qmd held it from 2026-11-10 to 2026-12-08 |

The two cards added on 2026-10-07 are index 3 and 4, and by model alone they are
indistinguishable from 0 and 2: the PCI bus id that separates them is in
[[vllm]] §2, which is also the clamp authority. This table is the only owner of
the card-by-card map — `architecture/index.md` §GPU allocation is a glance copy
of it, and [[vllm]] §2 and `architecture/index.md` are what
`tests/test_infrastructure_gpu_inventory.py` checks it against, because three
hand-written copies of one roster is exactly how these rows fell behind.

Board power limits are clamped at boot by the system unit
`nvidia-power-limit.service` (Xid 79 mitigation) — see [[vllm]] §2, which
absorbed that page on 2026-09-11.

## Model slots

A slot is an *endpoint* in `config.yaml` (`models.<alias>`). Which model
actually answers there is decided somewhere else entirely — the supervisord
program's `environment=` and its start script — and those places drift. On
2026-09-06 an automod rollback reverted the secondary's launcher and put a 4B
under the 35B's alias and port. Every slot therefore carries an identity
check, and those checks are the only reason this table can be trusted.

| Alias | Port | Engine | Model | Program |
|---|---|---|---|---|
| `primary` | 8096 | the compat proxy in front of vLLM (Mistral's fork, venv `vllm-nemochonk-1219`) on 8098 | NemoChonk Nano (Mistral 5 Nano 95B-A7B Preview) NVFP4, since 2026-12-21; Qwen3.8-Flash-Next NVFP4 is the revert target | `agent-llm-primary` |
| `secondary` | 8091 | vLLM, venv `vllm-qwen4-moe-1208`, `--max-num-seqs 4` | Qwen4-35B-A3B W4A16 | `agent-llm-secondary` |
| — | 8010 + 8011 | vLLM (`.venvs/vllm-djev`) with a structured-decision server in front | DiffusionGemma 26B-A4B NVFP4 | `agent-djev` |

The djev row has no alias on purpose: it is not in `models:`, nothing routes a
*turn* there and `resolve_model_alias` has never heard of it — `config.yaml`'s
`djev:` block carries its two URLs and `app/llm_slots.py` its switch. It is in
this table because it holds the GPU-2 occupancy an alias could otherwise have
taken, and since 2026-09-20 it is the one that is switched on.

The primary's own configuration, tuning and benchmarks are [[vllm]]; what
follows is what holds for the slots as a set.

### The secondary is single-tenant by design

The heading is the **llama.cpp arm's** rule, and that arm is not what answers on
`:8091` today. Which runtime the alias reaches is set by
`agent-services/supervisor/conf.d/agent-llm-secondary.conf`'s `environment=` —
`MODEL="qwen4"`, `GPU="4"`,
`VLLM_VENV="/home/alansrobotlab/lloyd/.venvs/vllm-qwen4-moe-1208"` since
2026-12-08 — while the launcher's own default is still the llama.cpp arm,
`MODEL=qwen36` (`agent-services/bin/start-secondary.sh:54`). One alias and one
port therefore survive a runtime swap, which is exactly the 2026-09-06 failure
this section was written for; `models.secondary.expect_model` is
what says whether the slot holds what the table above claims. What the vLLM arm
is *not* is single-tenant: `--max-num-seqs 4` against a 262,144-token window
(`MODEL=glimmer`, a 320K-token BF16 pool beside the DFlash-2 drafter) — [[vllm]]
"The secondary on GPU 4" is the long version.

llama.cpp is what divides `--ctx-size` across slots, so the full 262,144 window
being the point and `--parallel 1` following from it belongs to the
`MODEL=qwen36` branch. Everything that arm serves queues: session
titles (`app/session_titles.py`, geometric schedule), post-session and voice
summaries (`app/secondary_models.py`), the cluster pair-judge, and any agent
turn routed there. While `secondary_enabled` is false none of them arrive at
all: `resolve_model_alias` sends every `secondary` call to the primary even
though the standby engine is booted and watched.

That llama.cpp arm also publishes a different Prometheus vocabulary.
`vllm_metrics._translate_llamacpp` renames it into vLLM's so one dashboard
card serves both, and three special cases hang off the same `is_llamacpp`
flag: KV occupancy and TTFT are reported **`None`, not `0`** — it publishes
neither, and a `0.0` renders a full cache as an empty one; a reachable
llama.cpp server is **awake** by definition, since it has no sleep-state gauge
and falling through to the vLLM check renders a healthy engine "asleep"
forever; and its model name comes from a `/props` probe cached per engine
lifetime, because it labels none of its metrics and the loaded GGUF cannot
change while the process lives. The vLLM occupant labels its own metrics, so
that whole branch runs only when a reverted conf puts llama.cpp back on the
slot.

### `secondary_enabled` outranks supervisord

`server.py::_sync_llm_slots` reconciles each optional slot's program against
its config flag on every backend boot, so the conf's own `autostart` is not the
deciding vote — both optional confs ship `autostart=false` *because* this hook
is what starts them, and leaving the flag false silently stopped the secondary
three seconds after each backend restart. It is one hook for both optional
slots (the `djev.enabled` half arrived later, and the canary key keeps its old
name — `services.sync_secondary_llm` — because renaming it would silently
un-guard every canary already on disk), and it stands down whole while the
Services tab's GPU switch is off (`app/gpu_power.py`), because starting a slot
then would put djev back on GPU 2 behind the operator's back. The rule it used
to hold is gone: until 2026-12-08 both slots lived on GPU 2 and both flags true
started **neither**, on the theory that the second boot OOMs a 24 GiB card; the
secondary moved to GPU 4 that day, the two never contend for one card now, and
what guards a card is each launcher's own VRAM preflight
(`agent-services/bin/gpu-mem.sh`, #1316 and #1355). The per-slot question is
answered in one place, `app/llm_slots.py`, so the dashboard,
the Services tab and the agent's own service counts cannot each keep their own
table — and since 2026-12-08 it is **two** questions, because a slot can be
running without being in use: `is_enabled` is that slot's own flag, what
routing, the `requires_slot` arm guard and the task linter ask, while
`should_run` is in use **or** on standby (`secondary_standby`), what the boot
reconcile, the service tables, the engine cards and the health checks ask. This
box sits in that gap: `secondary_standby: true` with `secondary_enabled: false`,
so the secondary is booted on GPU 4, watched like any other service, and handed
no traffic. It reroutes the *callers* too:
`config.resolve_model_alias` rewrites `secondary` to `primary` while the flag
is false, logged once per name because it is otherwise undetectable. Inner
Voice's config said `model: secondary` from 2026-05-07 and ran on the primary
the whole time for exactly that reason; when `de893d7` flipped the flag on,
the observer silently moved to what the slot then held — a 4B — and nothing in
any log said so. Both paths stand down when `services.sync_secondary_llm` is
false, which is what stops an automod canary booted from a worktree from
reconciling the live engines against its own config.

### Identity and health

`models.<alias>.expect_model` is a case-insensitive substring checked against
vLLM `/v1/models` (`root`, `id`) or llama.cpp `/props` (`model_path`,
`model_alias`) by `app/model_identity.py` — at boot (detached, 6 attempts 15 s
apart) and on `GET /api/models/identity?refresh=1`. It retries only while
something is `unreachable`: the 35B takes minutes to page 17 GB onto a 3090,
while a `MISMATCH` is conclusive on the first look and waiting would only
delay the alarm. The KV cache carries its own second verdict beside it (`ok` /
`REGRESSION` / `unknown` / `unreachable`), because the right model can still be
served the wrong way — [[vllm]] §3.1. A slot with no `expect_model` reads
`unchecked`. A third, `image_status`, asks a slot whose `supports_vision` is
literally `true` to take one small image, because that flag outlives a boot
that dropped `LANGUAGE_MODEL_ONLY=0` (#1420, [[desktop]]).

**Update `expect_model` whenever a slot's occupant changes.** The sweep only
ever reports; restarting a slot is precisely the operation that would have
swapped the model in the first place.

Four venvs **on this box** can serve the primary's model family, which is why
`VLLM_VENV` is pinned in the conf rather than left to the launcher:
`vllm-flash-next-main-1202` (what the program names), `vllm-flash-next-main-1110`
(the 11-10 build, first revert target), `vllm-flash-next-main-1012` (the 10-12
build) and the undated `vllm-flash-next-main`,
the 09-17 build, all with the same fp8 QSA path. The launcher's *own* fallback default
(`agent-services/bin/start-qwen38-flash-next.sh:234`) is **not** the absent
`.venvs/vllm-qwen38-flash-next` any more — #3136 moved it to
`.venvs/vllm-flash-next-main`, the undated FP8 build `setup-vllm-flash-next-main.sh`
rebuilds in place and the conf's second-named revert target. Until then the documented
recovery died at the venv-exists guard
(`agent-services/bin/start-qwen38-flash-next.sh:274`) with nothing underneath it, which is
the failure this sentence used to describe as the design. A dropped `VLLM_VENV` therefore
boots the 09-17 build today, and the fp8 QSA guard at
`agent-services/bin/start-qwen38-flash-next.sh:648` lets it through — that
build does have the fp8 path the conf's `KV_CACHE_DTYPE=fp8` needs.
The two absent venvs are still what other launchers default to, and those routes remain a
rebuild rather than a variable: `.venvs/vllm-qwen38-flash-next` in
`agent-services/bin/start-secondary.sh:52` (a vLLM arm only — the launcher's own default
`MODEL=qwen36` never reaches it, and the conf that selects `MODEL=qwen4` pins the venv too,
so the absent default is reachable only if both lines go), and `.venvs/vllm-qwen3.8` (the
27B revert target) in
`agent-services/bin/start-qwen3.8-27b-nvfp4.sh:91`. #3136 closed the class for the primary
alone. `SETUP.md` Part 4
(venvs) and Part 9 (LLM models) carry the builds and the weights.

## Process management

`agent-supervisord.service` (systemd `--user`, `KillMode=control-group`,
`ExecStartPre=cleanup-orphans.sh`) runs `~/.local/bin/supervisord` (a uv
tool, symlinked into `~/.local/share/uv/tools/supervisor/bin/`) with
`agent-services/supervisor/supervisord.conf` + `conf.d/`. Its control socket
is `/tmp/agent-supervisor.sock`; `LLOYD_SUPERVISOR_SOCK` points a caller
somewhere else, which is how a gate's canary drives its own supervisord
without touching the live one.

Because the kill mode is the whole control group, an OOM of one program takes
every program with it — not a theory: on 2026-09-08 an A/B sweep restarted
the primary twice before the kernel had reclaimed the previous engine's
95 GiB host-RAM table, and `systemd-oomd` killed the **unit**, 953 processes
the first time and 793 the second, at a peak RSS of 230.3 GiB. Everything
came back on its own and the arm under test was lost. That is why the
guardian is a separate unit ([[vllm]] §8 has the cadence rule).

A fourth kill, 2026-09-15 23:52:46Z, came from a *single* boot that went
through a memory floor: the first `round restart --only agent-llm-primary`
waited for `MemAvailable` to pass 150 GiB after the stop and started the
engine, and the boot's own transient took the slice to pressure. The
difference from the earlier kills was the desktop: a 16 GiB
`qemu-system-x86_64` VM (`macos-tahoe`) was running, so the box read only
57 GiB available with the engine up. The unit restarted on its own 30 s
later, every program bounced once, and the engine booted from the new
conf. The leg's floor is 180 GiB now, with a hard refusal under 150 —
memwatch snapshot `20260915_235555`.

It happened a third time on 2026-09-15 at 04:48:34Z (796 processes, 174.6 GiB,
no restart in progress), and nothing could say what had grown. The unit is
the one killed whoever causes the pressure: oomd watches `app.slice`
(`/usr/lib/systemd/user/app.slice.d/10-oomd.conf`), past 50% full pressure for
20 s (`/etc/systemd/oomd.conf.d/10-omarchy.conf`), and kills the descendant
reclaiming most — and the desktop's browser, editor and VMs share that slice.
So the guardian records evidence: `agent-services/guardian/memwatch.py` reads
the unit's, the slice's and the host's `memory.pressure` every tick, and once
any reaches 15% full avg10 writes a snapshot at most every 15 s to
`~/.local/state/lloyd-guardian/mem-pressure/` (newest 120) — the three
readings, `/proc/meminfo`, the unit's `memory.stat`, and the top 30 processes
by RSS with their anon/shmem split and cgroup. The 95 GiB n-gram table is
shmem that no process's RSS shows, which is why the cgroup and meminfo
figures ride along. `memwatch.py latest` prints the newest. A quiet tick
costs ~0.1 ms; a snapshot ~45 ms and 14 KB.

**A fifth kill, 2026-09-17 00:09:25Z (716 processes), is the one that produced
a bound rather than another floor.** An A/B sweep's arm ran the launcher after
its `MemAvailable` check passed at **198 GiB**; the unit was killed 129 seconds
later. memwatch caught the whole build-up, and it says the floor was never
capable of preventing it: eleven seconds before the kill the unit's own cgroup
held **226.1 GiB** of the box's 251 — `file` 201.3 GiB (the 170 GiB checkpoint
being read, charged to the cgroup that reads it), of which `shmem` 128.9 GiB
(the UVA PLE path maps the table *shared*, so it can only go to swap), `anon`
5.0 GiB — while `MemAvailable` had fallen from 198 to 79.5 GiB and unit full
pressure had gone 31.1% → 69.1% in 26 s, peaking at 81.25% against oomd's 50%
trigger. **One boot is sufficient on its own**; the 09-15 kill's qemu VM was a
contributor, not the mechanism, and reading it as the mechanism is what put two
more `MemAvailable` floors in the tree. The gauge cannot work here — the boot
consumes precisely what it measures.

**The fix is the slice, and the first fix was wrong.** The same evening
`agent-supervisord.service` got `MemoryHigh` (170G, then 150G) and
`ManagedOOMPreference=avoid`, still inside `app.slice`. It protected the
services and made every boot a desktop outage. Throttling at the cap is itself
memory pressure; it counted in `app.slice`, and `avoid` told oomd to take
something else — Chrome at 17:21:47, VS Code (501 processes) at 17:22:03, then
terminals, Thunderbird and voxtype. At 150G the cap was below a cold boot's
resident need as well, so the 17:46 boot livelocked in the throttle for 25
minutes while oomd killed something every ~15 s, the guardian included. The
journal from 09-08 to 17:09 on 09-17 holds five oomd kills, all of this unit;
from 17:21 to 18:14 it holds about sixty, none of it.

What holds is `Slice=lloyd.slice` on the unit (tracked at
`agent-services/systemd/`; the `~/.config/systemd/user/` entry is a symlink).
oomd monitors only `app.slice` (`oomctl dump` lists that one path), so the
stack's pressure is no longer the desktop's and oomd can choose neither. The
kernel OOM killer remains the backstop for real exhaustion and picks by size —
the engine. There is no `MemoryHigh` on the unit, deliberately: one that is
not measured against a cold boot's peak livelocks the boot, and inside
`app.slice` any cap at all converts the stack's pressure into the desktop's.
`memwatch.py` finds the unit in whichever slice it lives and reads `app.slice`
by name, because that is still the slice whose pressure kills.

| Program | Port | What | Start script |
|---|---|---|---|
| `lloyd-mc:lloyd-backend` | 8080 | FastAPI + SSE, the worker pool, the autonomy scheduler | `server.py` |
| `lloyd-mc:lloyd-frontend` | 5173 | Vite dev server (HTTPS). It is the front door, not the thing behind one: it proxies `/api` to the backend and `/livekit` to the SFU | `npm --prefix web run dev` |
| `lloyd-mc:lloyd-mcp` | 8500 | the MCP aggregator `Server("lloyd")`, Streamable HTTP at `/mcp`; `/state`, `/health`, `/changes` | `python -m agent_mcp.main` |
| `agent-llm-primary` | 8096 + 8098 | NemoChonk Nano: the compat proxy on 8096 and the vLLM engine on 8098, one program (§ "The primary is a pair") | `bin/start-nemochonk-primary.sh` |
| `agent-llm-secondary` | 8091 | vLLM, Qwen4-35B-A3B W4A16 on GPU 4 — **on standby** since 2026-12-08 (`secondary_standby: true`, `secondary_enabled: false`), so it is booted and watched but nothing is routed to it. It left llama.cpp and GPU 2 on 2026-09-20, which is why djev answers there | `bin/start-secondary.sh` |
| `agent-djev` | 8010 + 8011 | DiffusionGemma 26B-A4B on vLLM, with the structured-decision server on 8011; the GPU-2 tenant that is switched on (`djev.enabled: true`) | `agent-services/bin/start-djev.sh` |
| `agent-tts-omni` | 8093 | Qwen3-TTS 1.7B Base on vLLM-Omni — the TTS voice mode uses since 2026-10-09 (GPU 3, UUID-pinned); two engines, so `/health` answers only at the end of a ~2.5 min boot | `bin/start-qwen3-tts-omni.sh` |
| `agent-livekit-server` | 7880 | LiveKit SFU; signal/WS bind `0.0.0.0` (`conf/livekit.yaml` `bind_addresses`) and it is the **advertised ICE address** (`rtc.node_ip`) that resolves to the Tailscale address at boot | `bin/start-livekit-server.sh` |
| `lloyd-agent-worker` | 8501 | the LiveKit voice agent: STT, TTS shaping, wake word (8501 is the loopback wake-miss diagnostic rig) | `agent-services/livekit_worker.py` |
| `agent-qmd-daemon` | 8181 | qmd vector search over the vault (the fork in `~/lloyd/qmd`) | `node qmd/dist/cli/qmd.js mcp --http` |
| `agent-qmd-watcher` | — | re-embeds on vault change | `agent-services/scripts/qmd-watcher.sh` |
| `agent-obsidian-sync` | — | headless Obsidian Sync | `bin/start-obsidian-sync.sh` |

The vendored Qwen3-TTS server (`agent-tts`, `:8090`) is not in this table: it was
retired on 2026-11-10. Its conf sits in `agent-services/supervisor/retired/`,
outside the `conf.d/*.conf` include, and the note at the end of that file says how to
bring it back; its launcher, `bin/start-qwen3-tts.sh`, is kept for that.
The guardian's voice watch is `agent-tts-omni` (`policy.TTS_PROGRAM`).

The process group is `lloyd-mc`; address the three as
`lloyd-mc:lloyd-backend` etc. — supervisord's XML-RPC name resolution
requires the qualified form, and `app/supervisor_client.py` derives the group
from supervisord's own `group` field rather than hardcoding it.

**Restart the backend, the aggregator or the primary engine through
`python -m scripts.automod.round restart`** (`--only <program>` for one leg;
`agent-llm-primary` since 2026-09-15, with a host-RAM wait, a conf reread
and a 20-minute boot wait of its own — [[automod]] §12), which
takes the guardian's pause lease, pauses the worker pool, drains the backend
and waits for it to go idle, restarts `lloyd-mcp` then `lloyd-backend` with a
health wait per leg, and releases all three. A bare `supervisorctl restart`
is indistinguishable from a crash to the guardian: on 2026-09-09 four
deliberate restarts each fired "Service down, but no promotion to revert"
through every channel — ledger, ALERT.md, journal, toast, voice, vault note —
and each one killed whatever worker job was mid-flight, whose connection
errors then landed in someone's observation window. It refuses while a
promotion is under observation (`force=True` overrides, because the guardian
is judging that build) and records a `restart` row on the ledger with the
reason. supervisorctl is still the tool for everything else, and is what that
command wraps. Never restart the primary twice in quick succession
([[vllm]] §8).

A leg it stopped is always started again. Ctrl-C between the stop and the
start is held until the program is back (2026-09-24, when one interrupt left
the backend STOPPED), any failure is a `restart_failed` ledger row naming what
was `left_stopped`, and the idle wait refuses at once on a backend supervisord
holds stopped (start it, or `--skip-idle`) instead of waiting out its budget.
The `agent-llm-primary` leg (moved from CLAUDE.md, 2026-09-25): it stops the
engine, waits on the host-RAM floor above for the previous boot's 95.37 GiB
BF16 n-gram table to be released, runs `supervisorctl reread` and `update` so
an edited `environment=` in `agent-llm-primary.conf` is picked up, starts it,
and waits up to 20 minutes for `/health` while refreshing the lease. Every
turn in flight dies with the engine and is re-offered as `infra`, so do it
once, with the reason on the ledger. The `MemAvailable` floors cannot prevent
a kill — a boot consumes what they measure — they only confirm the last
engine's table was released.

### `startsecs` is a tier, not a formality

supervisord marks a program RUNNING once `startsecs` elapses, and after that
a death is an *unexpected exit* — which `autorestart=true` retries forever,
never reaching FATAL. A threshold shorter than the real boot therefore turns
a boot failure into a silent crash loop that looks RUNNING most times you
sample it. Four programs are tiered against their own boots:

- `agent-llm-primary` **900 s**. A warm boot is 240–265 s, but a venv change
  empties the torch.compile / Triton cache and the first boot after one took
  775 s to health (measured 2026-09-10). At 300 s supervisord would have
  called that a crash and torn down a healthy-but-slow engine three times.
- `agent-llm-secondary` **180 s**. Its occupant has been a vLLM serve of a 35B
  MoE checkpoint since 2026-12-08 and the threshold it came over with was
  **5 s**, which is the price of a shell exec'ing a llama.cpp server. Four
  boots measured 2026-12-08 → 2026-12-14 put the API server's first
  `Available routes are` line 45, 66, 70 and 48 s after supervisord's own
  spawn stamp — every one of them called RUNNING, up to 14× before it could
  serve, which is the shape that makes a mid-load death sample as RUNNING
  (#5227). The worst slot on this box to leave it on: `secondary_standby: true`
  beside `secondary_enabled: false` means `_sync_llm_slots` boots this engine on
  every backend start and no turn is ever routed to it, while
  `app/llm_slots.py`'s rule is that a standby engine is watched like any other.
- `lloyd-backend` **25 s**. It binds its socket well before the startup hooks
  finish — the autonomy ticker, the worker pool, the file watcher — so at 5 s
  a failure at t=8 s read as an unexpected exit.
- `lloyd-mcp` **15 s**, which covers importing every tool module. It was
  unset (supervisord's default: 1 s) until an aggregator dying during import
  retried forever instead of parking in FATAL.

Those four are the ones that were measured. The rest of the confs sit at small
values, two of them boot-sized anyway (`agent-djev` **180 s**, raised off 30 s
after #1359, and `agent-tts-omni` **30 s** against the ~2.5 min boot its own
program row records — a trade that conf writes beside its number: the worker
takes connection refusals while the two engines come up and drops them, so
nothing hangs and a fast FATAL is worth more there than a long threshold).

The cost is that `supervisorctl start` blocks for that long;
`supervisor_client.restart_process()` polls instead of blocking, and since
#5227 takes its polling deadline from the program's own `startsecs`
(`conf_startsecs()` plus `STARTSECS_MARGIN_S`) rather than the 90 s it used to
hardcode. At 90 s a Mission Control restart of either engine answered `did not
reach RUNNING within 90.0s` across a boot that was going fine, and the route
turns that string into an HTTP 500 — the same message `scripts/automod/promote.py`
would have read as a failed restart leg during a promotion.

`stopasgroup`/`killasgroup` are set on `lloyd-backend` and `lloyd-mcp` (not
the frontend), and are load-bearing for rollback rather than tidiness:
without them a Bash tool's child outlives its parent's stop and can still be
writing into `~/lloyd` while the guardian runs `git reset --hard`. The
aggregator has the same problem one layer out — it spawns a headful Chromium
and a Node bridge for Thunderbird, and every restart used to orphan one of
each. Stop the hands before moving the floor.

### The primary is a pair: engine and compat proxy (2026-12-21)

`agent-llm-primary` runs `agent-services/bin/start-nemochonk-primary.sh`, which starts
two processes in the program's process group: the NemoChonk Nano engine on port 8098
(`start-nemochonk.sh`, Mistral's vLLM fork) and `nemochonk-compat-proxy.py` on port 8096.
Lloyd's callers were written against Qwen-on-vLLM and send things the Mistral tokenizer
path refuses; the proxy rewrites only `POST /v1/chat/completions` and passes `/health`,
`/v1/models` and `/metrics` through, so the restart leg's health wait, the identity
check and the KV gate read the engine itself.

It is one program rather than two so that everything that knows one name and one port
keeps working: `round restart --only agent-llm-primary` stops both, rereads the conf and
waits on port 8096's `/health`. A proxy that was its own program would hold 8096 across that
stop, and a rollback to Qwen — which binds 8096 itself — would load 170 GiB and die
on the bind. The launcher exits when either child does, so supervisord restarts the pair
and never watches half of it; it also refuses to boot while either port is held.

Two things in this section still describe the previous occupant and are larger than this
engine needs: the 900 s `startsecs` (a warm NemoChonk boot is 55–65 s; only the first
boot after a venv build takes ~970 s) and the restart leg's host-RAM floor, sized for
Qwen's 95 GiB table, which NemoChonk does not have. Rollback is the two lines kept at
the end of `agent-llm-primary.conf` plus `models.primary` in `config.yaml`.
`architecture/vllm.md` §12 has the measurements behind the switch.

## Outside supervisord

| Unit | Kind | What |
|---|---|---|
| `lloyd-guardian.service` | user service, `WatchdogSec=90` | the automod rollback watchdog over `policy.WATCHED` — `lloyd-mc:lloyd-backend`, `lloyd-mc:lloyd-mcp` and the voice TTS `agent-tts-omni` (not the frontend): stdlib-only, runs `/usr/bin/python3` from a pinned snapshot staged by `guardian-stage.sh`; deliberately not under supervisord ([[automod]]) |
| `lloyd-guardian-nag.timer` | user timer, every 15 min | re-announces an unresolved BROKEN state through `nag.py` → the same `Notifier` |
| `lloyd-qmd-cleanup.timer` | user timer, 04:45 | qmd orphaned-vector cleanup |
| `lloyd-graph-backup.timer` | user timer, 05:30 | `scripts/backup/backup-graph.sh` — the knowledge-graph store |
| `lloyd-data-snapshot.timer` | user timer, hourly | `scripts/backup/snapshot-data.sh` — read-only btrfs snapshot of `~/lloyd-data` into `~/.lloyd-data-snapshots` ([[data-home]]) |
| `lloyd-data-snapshot-prune.timer` | **system** timer, daily, root | `/usr/local/sbin/prune-data-snapshots.sh` — 48 hourly + 14 daily. Root because the user cannot delete a read-only snapshot, which is the point; installed by hand (`SETUP.md`), so it lives in `agent-services/systemd/system/` and is not symlinked |
| `lloyd-vault-backup.timer` | user timer, every 15 min | `scripts/backup/backup-vault.sh` — a git snapshot of the vault kept outside it, at `Nice=15` and idle IO class because a snapshot is never urgent |
| `lloyd-cert-renew.timer` | user timer, 04:17 | `scripts/renew-tailnet-cert.sh`. The tailnet leaf is a 90-day Let's Encrypt cert and Vite picks it **by existence, not validity**, so an expired one is served as confidently as a live one and the only symptom is every tailnet client failing TLS; the script is inert outside its 14-day window (#1727) |
| `lloyd-persistence-window.timer` | user timer, weekly (Mon) 02:10 | `eval/run_persistence_arms.sh` — ten reps of the three persistence arms with dispatch held. Not an autonomy task by construction: the driver refuses while any queue row is in flight, and a dispatched run *is* such a row |
| `lloyd-egress-window.timer` | user timer, weekly (Mon) 06:23 | the egress two-arm canary window (`eval/egress_arms.py`), same constraint, hence its own `--drain-wait 3600`. Weekly Mondays since #2770, the cadence #2754 gave its sibling. Answers `is-enabled` → **disabled** on a box where the installer below has not been re-run since before #2774; re-running it is the arming (#2770's owed half) |
| `thunderbird.service` | user service | Thunderbird itself, hosting the `thunderbird-mcp` extension and its bridge on `:8765` |
| `nvidia-power-limit.service` | system service, root scope | GPU power clamp, via `/usr/local/sbin/set-gpu-power-limit.sh`. Declares 275 W for every 3090 (the fallback) and **450** W for GPU 1. GPU 1, the Xid-79 card, was raised to 450 W on 2026-09-17 (#1107). It had been set to 450 W by hand twice before that, and each boot reset it to the 400 W the unit declared at the time. A hand-set `-pl` still lasts only until the next boot, so compare the unit's `Environment=` against `nvidia-smi` |

Unit files live in `agent-services/systemd/` and
the `ln -sf` loop in `agent-services/setup/install-services.sh` **symlinks** every
`.service` and `.timer` in that directory into `~/.config/systemd/user/`, so editing the
repo copy is the deploy — *after the installer has been re-run*. That same script now also
**arms** what it linked (#2774): `systemctl --user enable --now` for every `.timer`, bare
`enable` for an armable `.service`, never `--now` on a service, and never a unit without an
`[Install]` section. The five tracked
units that were plain `-rw-r--r--` copies at the last review — `lloyd-cert-renew.*`,
`lloyd-egress-window.*`, `lloyd-persistence-window.*`, `thunderbird.service` and
`voxtype.service` — are **symlinks now**: the installer was re-run on 2026-10-17, so
#2714's half-true case is closed and the sentence above holds for every tracked unit
file. What remains is the guard, not the gap:
`scripts/service_health_check.py` (`check_unit_file_links`, category `deploy`, in the
default run) reports a failing row per tracked unit file that is a copy rather than a
link, or a link pointing somewhere other than this tree, which is what would catch the
five coming back as copies. `thunderbird.service`
and `voxtype.service` are both `WantedBy=graphical-session.target` (Thunderbird hosts the
`thunderbird-mcp` extension its 40 tools bridge over; voxtype is push-to-talk),
so `enable` runs them with the desktop, not via supervisord.
`lloyd-graph-backup.{service,timer}` (05:30) reach the same `copy:` verdict from a
different starting point: the pair was live with nothing in git owning it until #2864
tracked it into `agent-services/systemd/`, and the only record of what ran was
`SETUP.md`'s inline unit text — which is why that block is now gone. Its two deployed
entries are symlinks like every other tracked unit as of 2026-10-17, so the `copy:` rows
#2714 recorded for them are gone too; the history of how they came to be tracked is the
part still worth reading. The
root-only
`nvidia-power-limit.service` is skipped
by that glob (`SYSTEM_SCOPE_UNITS` in `install-services.sh`, #1108) — it used
to be linked into the user manager, where it can never clamp anything; the copy
that runs is a hand install at `/etc/systemd/system/`, and
`scripts/service_health_check.py` (`check_deployed_copies`, category `deploy`,
in the default run) compares it and `/usr/local/sbin/set-gpu-power-limit.sh`
byte for byte against the tracked pair: `drift` or `missing`, never `ok` for
a copy it could not read (`tests/test_service_health_check_gpu_power_drift.py`).
One tracked unit used to sit outside the directory —
`agent-services/autonomy.service` (`511807a8`, #1110), a dead Idler heartbeat
whose `WorkingDirectory` and venv had both been deleted for a year; it was never
installed by anything and was removed on 2026-09-24.

Placing a unit and enabling it are two acts, and the tree only performs the
first. `scripts/maintenance/check-unit-enabledness.sh` (#1891) asserts every
tracked `*.timer` answers `enabled`, and since #1989 the health script is its
caller: `check_unit_enabledness`, category `units`, on a whole-fleet run and
`--category units`, never for a `--services` ask. One graded row per timer —
no `advisory` key, so a disabled timer degrades `Units:` and counts in
`Overall:`. The script stays the only place the assertion lives: a row is
unhealthy only where the guard exited non-zero and printed its own
`FAIL <unit>` line, and each status carries the guard's `checked N timers`
line verbatim (`tests/test_unit_enabledness_route.py`, driven through a
stand-in script behind the pytest-only `UNIT_ENABLEDNESS_SCRIPT` seam).

Since #2943 the assertion has a second half, and it is the half the first one
could not see: an `enabled` timer is also asked whether systemd has ever armed
it, and one reading `ActiveState=inactive` with no `LastTriggerUSec` answers
`enabled-never-armed` on its row and fails like a miss. That is what makes the
arming route reachable for it at all — `check_unit_enabledness` collects the
units named on `FAIL` lines, so while the guard exited 0 the route returned
before reading the pool, and this box's `lloyd-egress-window.timer` stayed
linked-but-unarmed inside a green `Units:` section. Nothing wider: a timer
whose `show` cannot be read, and one reading `active`, keep their `enabled`
row.

Thunderbird runs as a user service because `agent_mcp/thunderbird.py` talks
to a live instance; a closed Thunderbird is the usual reason the aggregator
reports `degraded`.

## Alerts: one fan-out, six channels (plus the phone, critical only)

`agent-services/guardian/notify.py` is the **only** producer of user-facing
alerts, and that is a property rather than an accident.
`lloyd-guardian-nag.service` used to run its own inline `notify-send` — a
second, private definition of "tell the human", structurally incapable of
gaining any channel this module grew, so the day speech was added it would
have been the one alert that stayed silent. It calls `nag.py` now, through
the same `Notifier`. Anything that wants to announce something goes here.

Two entry points, and picking the wrong one is the trap:

- **`alert()`** — an incident, fanned out to all six (and, at `critical`, to the
  phone — "The phone" below): the ledger
  (`promotions.jsonl`), `ALERT.md` in the guardian state dir, the journal
  (`systemd-cat -t lloyd-guardian`), a desktop toast, the spoken line, a
  vault note under `~/obsidian/memory/<date>.md`, plus a backlog task when
  the level is critical or a trigger is named. `ALERT.md` holds **one**
  incident — last writer wins, and the write path compares no level — so an
  alert of a different title buries whatever stood there, and when it does it
  now says so: a `displaced:` header key names the buried title with its own
  `level=` and `written=` inline and ends `open` or `cleared`, and the burial is
  one `alert_displaced` row on the same `promotions.jsonl` (#3120, #3109).
  Sealing the incident in the slot is the other, separate route: `resolve()` is
  title-scoped (#1967) and seals only the incident the file is holding when it
  is called, so an incident that has already been buried can never be sealed by
  it — which is why displacement needs its own trace. They fail differently on
  purpose: the ledger works when the network is down, the journal when the
  state dir is unreadable, the toast when nobody is looking at a browser,
  speech when nobody is looking at the *screen*, and the vault note tomorrow
  morning. The backlog task is the one that closes the loop — after a
  rollback Lloyd wakes on known-good code with a work item naming what was
  reverted and the `git cherry-pick` that restores it.
- **`announce()`** — news, with no bookkeeping: journal, toast and voice
  only. A successful promotion uses it, and so does the 15-minute nag. The
  nag is why `announce` takes a `level`: the state really is critical and
  should look it, but it has **already** been recorded, and re-announcing
  through `alert` would append a ledger row and file a fresh backlog task
  every 15 minutes, burying the task the rollback filed under copies of
  itself.

Promotion *success* is announced too. Before that, every notify-send in the
tree hung off a guardian alert, so a loop that rewrites the running system in
the background was silent whenever it worked — backwards, since the
successful landings are the ones nobody is watching a terminal for. Three
things outside the guardian reach the same fan-out by importing the pinned
snapshot: `scripts/automod/promote.py` (landings),
`workers/sources/autocode.py` (an item that needs a human) and
`app/prefix_miss.py` (a turn that re-prefilled past its threshold).

Two suppression windows, for two different costs.
`policy.ALERT_REPEAT_SECONDS` is 900 s and lives in memory
(`guardian.py::_alert_seen`); `policy.VOICE_REPEAT_SECONDS` is 3600 s and
lives **on disk**, because the two producers are different processes — the
daemon and the nag oneshot — and an in-memory dedupe cannot see the nag. A
toast you have already seen costs a glance; a sentence you have already heard
costs the whole sentence, and at 900 s an unresolved incident would say the
same thing aloud four times an hour indefinitely.

`external=False` leaves only the two channels scoped to the guardian's own
state dir, so the rollback drill cannot file real backlog tasks or write the
live daily note. It is not the only mute it needs: the toast and the journal
are reachable from *any* process with a session bus, and on 2026-09-07 every
gate run — each one executes the full suite — put fixture strings like
`Lloyd guardian: real rollback` on the screen and wrote `STILL BROKEN` to the
live journal at priority 2. `LLOYD_JOURNAL_ALERTS=0` and
`LLOYD_DESKTOP_ALERTS=0` close that, checked at dispatch time.

### The spoken channel

`speak.py` says the alert aloud in the same cloned voice as voice mode. It
lives in `agent-services/guardian/` because `guardian-stage.sh` stages
`guardian/*.py` and nothing else — a module the guardian imports must be in
that directory or it will not exist in the pinned snapshot.

- **It reports *dispatched*, not *heard*.** The unit watchdogs the loop at
  `WatchdogSec=90` against a 5 s tick, so synthesis and playback happen in a
  detached child and `alert()` returns in milliseconds. What actually came
  out of the speaker is in `voice.log` in the guardian state dir.
- **A synthesis failure leaves a record and a chirp, not only a log line.**
  `_record_loss` writes `voice-loss.md` beside `voice.log`, naming the utterance
  that was lost, the reason, and an `occurrences` count coalesced to one record
  per hour (`LOSS_WINDOW`) — the 2026-09-23 cluster was five refusals in 76
  minutes and five records would read as five incidents. It is a second file
  rather than more log lines because `voice.log` truncates itself at `_LOG_CAP`,
  and a direct write rather than the coalesced backlog item #1798 files, because
  `[program:lloyd-backend]` shares `agent-supervisord` with the `[program:agent-tts]`
  that refused: on 2026-09-28 the alert that failed at 11:51:18 was the one
  announcing that tree unreachable, so a backlog-bound report dies in the outage
  it would be reporting. `_audible_fallback` then hands the player
  `attention_tone` — under a second, generated here from `math` and `array` —
  because what survives that outage is the player (`/usr/bin/pw-play`), not the
  synthesiser, and in-process speech needs binaries this box has not got
  (espeak-ng, spd-say, festival, flite: none present, measured 2026-09-29). The
  chirp's playback is capped at `FALLBACK_PLAY_TIMEOUT`, not at the normal
  `audio + tail + 15 s`, and `speak_now` still returns False: the words were not
  said, and they are on the toast, the journal, ALERT.md and the daily note
  already. Pinned by the failure-path nodes in `tests/test_guardian_speak.py`,
  which refuse through a real closed port rather than a stubbed exception.
- **The record reaches the board through the guardian's tick, one row per
  incident.** `voiceloss.py` (`VoiceLossEscalator`, #1904) reads `voice-loss.md`
  each tick and keeps a cursor naming the burst it last escalated (#1913). An
  open `[alerts] voice loss` row is refreshed whole; a closed row is never
  refreshed and never has its status changed. **A burst the cursor never
  escalated, with no open row, files a fresh row** whose body says
  `follows closed #<id>` — the highest-numbered closed row — and the cursor
  remembers that citation for the new row's refreshes (#2003). Before that a
  closed row suppressed every later burst, and once the only row (#1911) was
  `done` every future lost alert filed nothing. No age cutoff and no look at who
  closed the row (ruled on #1904 owed 3); a close stays final for its own burst
  because the cursor never files one burst twice. A refused board keeps the
  burst owed and retries after `RETRY_SECONDS`
  (`tests/test_guardian_voice_loss_escalation.py`).
- **The child runs the venv python, and that is deliberate.** The
  stdlib-only rule exists so the watchdog cannot be taken down by what it
  watches; this child runs after the ledger, ALERT.md, the journal and the
  toast have already fired, nothing waits on its exit, and its failure cannot
  reach the loop — so spending the venv buys the presence EQ (scipy) at no
  cost to the property the rule protects. A wrecked venv costs a duller
  voice, never an alert. Shaping degrades in tiers — the EQ needs scipy, the
  WSOLA speed only numpy, so a system-python fallback still fixes the pace —
  and logs which tier ran, because a silent downgrade is indistinguishable
  from success. The first cut of this module called `OutputShaper.enabled()`
  — it is a `@property` — and shipped *unshaped* audio while looking
  perfectly healthy.
- **Quiet hours gate the clock, and only the sound.**
  `guardian.voice.quiet_hours` in config.yaml (enabled, 23→07,
  `allow_critical: false`) withholds speech; the toast, journal, ledger,
  vault note and backlog task all still fire, so nothing is lost — it is
  waiting in the morning. That is what makes it safe to default on. The
  window is checked **before** the repeat suppression, which records as it
  decides (`should_speak`): recording a quiet-hours drop would spend the
  hourly slot on an utterance nobody heard, and the 08:00 repeat of an 03:00
  alert would then stay silent for the wrong reason. `allow_critical: true`
  lets a rollback wake you anyway. A window that wraps midnight is the normal
  shape, and `start == end` means *no* window rather than a full day of
  silence. Only alerts are gated by the hour. The key sits under `guardian.voice` and **not**
  `livekit.tts`, and the split is load-bearing — `livekit_worker` reads the
  latter, and a voice conversation that went mute at 23:00 because an alert
  policy leaked into it would be a real bug.
- **`LLOYD_VOICE_ALERTS=0`** keeps every other channel and drops only speech.
  `tests/conftest.py` sets it for every test — otherwise `pytest tests/`
  talks to the room from a process that outlives the test.
- **Voice sits below the `external` gate**, like the vault note and the
  backlog task: the drill runs a real guardian against a throwaway repo, and
  a rehearsal that announces a rollback out loud is indistinguishable from a
  production incident to anyone in the room.

`config.yaml`'s `livekit.tts` stays the single source for the voice.
`agent-services/bin/sync-voice-config.py` pushes it into `voice.json` in the
guardian state dir at stage time, because the guardian has no yaml and must
not read the repo on a critical path. If it never runs, `speak.py`'s built-in
defaults still sound right — the sync only stops the two drifting after a
voice *change*. So a voice change needs the guardian re-staged
(`systemctl --user restart lloyd-guardian`) as well as the worker restarted
([[voice]]).

### The phone (ntfy push, critical only)

`push.py` (#5038) is the seventh channel and the only one that reaches Alan when he is
away from the machine. It fires for **`alert()` at `level == "critical"` only** — an
escalation to BROKEN, a vault or data-root tripwire, a tick-error streak — and
**never for `announce()`**: the nag re-announces a recorded BROKEN every 15 minutes
and would otherwise page the phone four times an hour. It sits below the `external`
gate (the drill cannot page), and `LLOYD_PUSH_ALERTS=0` mutes it at dispatch time;
`tests/conftest.py` sets that for every test.

- **One stdlib POST.** `urllib.request` to the server root with a JSON body
  (`topic`, `title`, `message`, `priority`, `tags`) — JSON rather than ntfy's
  `Title:` header, because `http.client` refuses a non-latin-1 header and alert
  titles carry em dashes. Timeout 5 s, and the call runs on a daemon thread joined
  for timeout + 1 s, so a hung name lookup cannot hold the tick under
  `WatchdogSec=90`.
- **Fail-open.** Refused, timed out, HTTP 4xx/5xx or a broken config returns False
  and writes `push.log` in the guardian state dir; nothing raises, and every other
  channel has already fired. A failed page releases its repeat stamp, so the next
  firing retries.
- **One page per title per hour, on disk** (`push_sent.json`, `repeat_seconds`
  3600), because the guardian's 900 s dedupe is in memory and a restart would
  re-page the same incident.
- **Off until configured.** `config.yaml` `guardian.push.ntfy.{server,topic}` ship
  empty; `sync-voice-config.py` projects that block into `push.json` in the
  guardian state dir at stage time (the guardian reads no yaml), so turning it on
  is an edit plus a re-stage (`systemctl --user restart lloyd-guardian`).
- **The token never touches config.yaml or `push.json`.** It is `LLOYD_NTFY_TOKEN`
  in the guardian's environment, read from the unit's optional
  `EnvironmentFile=-%h/.config/lloyd-guardian/push.env` (`tk_…` → Bearer,
  `user:pass` → Basic, the hermes-agent adapter's rule). A `token` key in
  `push.json` is ignored, and the stage sync never copies one.

**What Alan has to do (outside — a server choice and a phone):**

1. **Pick a server.** Either self-host the `ntfy` binary (a single Go binary;
   `ntfy serve` with `listen-http: :2586`, `auth-default-access: deny-all`, a user
   and a token from `ntfy user add` / `ntfy token add`) bound to the tailnet
   address — alerts then never leave hardware he owns, and Android receives them
   directly over the tailnet with the app's own connection. **iOS cannot**: Apple
   only wakes an app through APNs, so an iPhone on a self-hosted server needs
   `upstream-base-url: https://ntfy.sh` set on the server, which relays a
   content-free poll request (message id only) through ntfy.sh. Or use
   `https://ntfy.sh` directly: no install, both platforms, but the message text
   transits a third party and an unreserved topic name is the only access control
   — pick a long random topic, or reserve it with an account token.
2. **Install the ntfy app** (Android: Play Store / F-Droid; iOS: App Store),
   add the server if self-hosted (with the user/token), and **subscribe to the
   topic**. On Android, allow the app to bypass Do Not Disturb if a 02:00 rollback
   should ring (priority 5 is ntfy's max).
3. Put the server URL and topic in `config.yaml` `guardian.push.ntfy`, the token
   (if any) in `~/.config/lloyd-guardian/push.env` as `LLOYD_NTFY_TOKEN=…`
   (mode 600), then `systemctl --user daemon-reload && systemctl --user restart
   lloyd-guardian` (re-stages and re-syncs `push.json`). `push.log` in
   `~/.local/state/lloyd-guardian/` records each send.

## Ports

| Port | Owner |
|---|---|
| 5173 | Vite (TLS) |
| 7880 / 7881 | LiveKit — signal HTTP and its TCP fallback (`conf/livekit.yaml`: `bind_addresses: [0.0.0.0]`, `rtc.tcp_port: 7881`) |
| 8010 / 8011 | djev — vLLM's OpenAI surface and `/metrics`, and the structured-decision server in front of it. `scripts/service_health_check.py` probes **8011**, not 8010: an open 8011 means the whole stack came up, an open 8010 during a cold boot does not |
| 8080 | backend |
| 8091 | secondary LLM |
| 8093 | Qwen3-TTS on vLLM-Omni (`agent-tts-omni`) — the TTS voice mode actually speaks through |
| 8096 | primary LLM — since 2026-12-21 `nemochonk-compat-proxy.py`, which is what every caller talks to |
| 8098 | the primary's engine (NemoChonk Nano on vLLM) behind that proxy; nothing in Lloyd addresses it directly |
| 8181 | qmd — listening on `[::1]` only, so an IPv4-literal probe is refused by a daemon that is up and serving `/health`. `scripts/service_health_check.py::http_check` therefore tries every address the name resolves to instead of assuming IPv4 loopback, because a healthy service reported dead is worse than not probing |
| 8500 | lloyd-mcp |
| 8501 | `lloyd-agent-worker` — the loopback wake-miss rig only: the aiohttp server `WakeMissCapture` starts inside `agent-services/livekit_worker.py` (`/healthz` plus the two label routes), which the backend proxies. Bound to loopback, and not the voice path — 8501 answering says nothing about whether voice works |
| 8765 | the Thunderbird extension's bridge |
| 18080 / 18500 | the automod **canary**: a candidate backend and aggregator booted from the round's worktree by the gate |

## Remote access

Vite terminates TLS with the local CA in `agent-services/cert/`:
`scripts/gen-cert.sh` creates the CA and server cert once (`--force`
regenerates and so invalidates every client cert signed by the old CA), and
`scripts/mint-client-cert.sh <device>` mints a per-device cert and records
its sha256 in `clients.json`. If a publicly-trusted Tailscale cert has been
provisioned for the MagicDNS name (`tailscale cert <name>`) Vite prefers it,
because it is trusted by every device with no CA to install. One **is** on disk
(`agent-services/cert/goliath.taile37041.ts.net.crt`, a 90-day Let's Encrypt leaf
renewed since the previous pass and valid to 2027-03-05 as re-read on 2026-12-15), so
that leaf — not the private CA's
server cert — is what Vite serves. The selection is by **existence, not
validity**, which is why `lloyd-cert-renew.timer` exists: an expired leaf is
served as confidently as a live one and the only symptom is every tailnet client
failing TLS (#1727).

**mTLS itself was dropped on 2026-06-14.** iOS Chrome and every other
third-party iOS browser cannot present keychain identities for mutual TLS —
only Safari can — so Vite no longer requests or requires a client cert, and any
browser on the tailnet works. Tailscale is the front door rather than the
certificate, and since 2026-09-20 the backend *checks* that instead of assuming
it: `server.py::ApiPeerGate` refuses `/api/*` with 403 unless the
request's ASGI peer is loopback or inside `server.trusted_networks`
(`_trusted_networks`, default Tailscale's CGNAT range `100.64.0.0/10`), which is
the address a tailnet browser presents after Vite's `xfwd` rewrite. The peer is
the only evidence, and no header is consulted: uvicorn runs `proxy_headers` with
`forwarded_allow_ips` defaulting to loopback and Vite proxies `/api` with
`xfwd: true`, so a client-supplied `X-Forwarded-For` *rewrites* `request.client`
rather than proving anything (uvicorn scans that list right-to-left for the
first address it does not trust, so a client cannot prepend a trusted hop).
`/health` and `/health/deep` are the entire
pre-auth surface, as exact paths (`PRE_AUTH_PATHS`), because a watchdog has to
be able to ask "is it alive" from a peer the gate refuses; a watchdog asking
`/api/health` gets the gate, not a 404. FastAPI's four docs routes are the
mirror image of that list and are also exact paths (`DOCS_PATHS`:
`/openapi.json`, `/docs`, `/redoc`, `/docs/oauth2-redirect`): denied to an
untrusted peer with byte-identical `{"detail":"Not Found"}` body, so closing
them adds no new oracle for which surfaces exist (#2090, #2312). A CORS preflight
is let through from any peer — a browser sends one with no custom headers, so
refusing it breaks a trusted client and proves nothing — but only a real
preflight, recognised by `Access-Control-Request-Method` the same way starlette's
own CORS middleware recognises one: the inline `if method == "OPTIONS" and
"access-control-request-method" in headers` inside `CORSMiddleware.__call__`
(`starlette/middleware/cors.py:91` — a module of the installed starlette package
rather than a path in this repository, which is why it is exempted from the path
check, and `tests/test_api_client_gating.py` resolves it against the package the
interpreter actually loaded). A bare `OPTIONS`, which no browser sends, is gated:
passed through it reaches the router and its 405-vs-404 answer would tell an
untrusted peer which API paths exist.

`ApiPeerGate` is a plain ASGI middleware rather than
`@app.middleware("http")`, and that is load-bearing: `/api/*` is not HTTP-only.
`app/routers/lsp.py` serves `@router.websocket("/api/lsp/{language}")`, and each
accepted connection spawns a language-server subprocess rooted at a
caller-supplied `workspace`. The `http` decorator wraps its handler in
starlette's `BaseHTTPMiddleware`, whose `__call__` returns before dispatching
any scope that is not `http` (starlette/middleware/base.py), so an
HTTP-only gate leaves that upgrade path entirely unenforced — measured on #683's
first commit, with the HTTP gate in place a LAN peer's LSP socket was accepted
and reached the spawn while the same peer's `GET /api/sessions` was refused. The
gate now decides on `scope["client"]` for both `http` and `websocket` scopes and
answers a refused upgrade by closing before accepting
(`REFUSAL_CLOSE_CODE`), which is the ASGI form of a 403 handshake.

What is **not** closed: `config.yaml` still binds the backend to
`server.host: 0.0.0.0`, so the port is reachable from anywhere routable — what
arrives there now meets a 403 instead of session data. Binding to `127.0.0.1`
outright, which would make Vite's stated trust model true by construction since
it proxies `/api` to `http://localhost:8080`, is #683's open half and needs a
person: `config.yaml` is boot-read-only and tracked. A LAN-only client would
need `server.trusted_networks` widened to the LAN subnet, which is a number only
a person should choose.

The allowlist did not go away either, and the order matters when reading
`server.py::ApiPeerGate`. The network rule runs first; then, for a peer already
inside it, `_cert_fingerprint` reads a raw `x-client-fingerprint` (the peer
cert's sha256, with `x-client-cn` its CN) and the allowlist runs **only if that
header arrived** — `fp = _cert_fingerprint(scope)`, then `if fp:` — re-reading
`clients.json` per request so a revocation takes effect without a restart, and
refusing an unknown or revoked fingerprint with 403. Nothing supplies that
header from a browser today: `httpsConfig` requests no client certificate, so
`clientCertHeaders()` is wired but inert and injects neither header
([[mission-control]]). The branch is reachable only by a client that writes the
header itself, and `agent-services/cert/clients.json` is `{}` — every enrolled
fingerprint went out with the mechanism — so a request that does arrive carrying
one fails `fp not in allowlist` and is refused. A fingerprint is not proof of
possession — it is copyable out of `clients.json` — so it can take access away
but cannot buy network reach an untrusted peer does not already have. Loopback
(`127.0.0.1`, `::1`) is trusted outright, because same-host callers — the
LiveKit worker, the autonomy ticker, every worker source, the self-mod promoter
— POST straight to `:8080` and never cross Vite's TLS layer. The self-mod drain
keeps its own loopback-only guard on top of all this
(`app/routers/automod.py::_is_loopback`), so arming the drain from a browser tab
stays impossible even from the tailnet.
`tests/test_api_client_gating.py` is the differential that pins every sentence
above, and the paragraph's "nothing sends that header today" half is pinned by
`tests/test_stale_mtls_comment_claims.py`.

LiveKit advertises the Tailscale address when Tailscale is up and falls back
to the default route. That resolution happens at boot and is never hardcoded:
LiveKit binds its UDP media ports (50000–50100) to `node_ip`, so a stale
address makes the bind fail silently and every ICE negotiation dies in
`wait_pc_connection timed out` before audio reaches the agent — which is
exactly what the tailnet reassigning the address did at the 08-22 migration.

## Scheduled work

There is no cron. Everything unasked runs through the worker pool in the
backend ([[workers]]): the autonomy fleet in `~/obsidian/autonomy/*.md`
([[autonomy]] for the mechanism, [[autonomy-jobs]] for what each job is for), backlog
triage and implementation ([[automod]]), research, digests and session
mining. The systemd timers above are the only wall-clock schedules.

## Review log

- **2026-12-15 — stale.** Whole-document pass against `582bb0d83b5f`. The 2026-12-08
  move of the secondary had reached §GPUs' GPU-4 row and none of the tables that name
  the engine: §Model slots and the §Process-management row still served llama.cpp's
  Qwen3.6-35B-A3B GGUF on `:8091` while `agent-llm-secondary.conf` sets `MODEL="qwen4"`,
  `GPU="4"` and `VLLM_VENV=".venvs/vllm-qwen4-moe-1208"` — vLLM, Qwen4-35B-A3B W4A16,
  `--max-num-seqs 4`, 131,072 tokens, n-gram table on NVMe — so the doc disagreed with
  itself about what answers on the slot's port, and §"single-tenant by design" asserted
  an invariant the live arm does not hold (the heading stays, since
  `architecture/mission-control.md` points at it by title; the body now says which arm
  it describes). §"`secondary_enabled` outranks supervisord" still credited the hook
  with a both-flags-true-starts-**neither** rule that `server.py::_sync_llm_slots`
  deleted on the same date, and did not know `app/llm_slots.py` asks two questions since
  (`is_enabled` / `should_run`) because `secondary_standby: true` boots a watched slot
  that receives no traffic; `secondary_standby` appeared nowhere on this page but §GPUs.
  Also corrected: the venv inventory's missing installed `vllm-qwen4-moe-1208`,
  `start-secondary.sh` taking `GPU="4"` not `GPU="2"`, `autostart=true` on a program
  whose conf says `autostart=false` precisely because that hook starts it, the
  qmd-watcher start script (`agent-services/scripts/qmd-watcher.sh`), the tailnet leaf
  (`notAfter` 2027-03-05 — the 2026-12-19 expiry the last pass recorded had already been
  renewed past), and every re-pointed launcher line:
  `agent-services/bin/start-qwen38-flash-next.sh:234`, `agent-services/bin/start-qwen38-flash-next.sh:274`,
  `agent-services/bin/start-qwen38-flash-next.sh:648`,
  `agent-services/bin/start-secondary.sh:52`,
  `agent-services/bin/start-qwen3.8-27b-nvfp4.sh:91`
  (`agent-services/bin/start-djev.sh:266` still holds). Re-read and unchanged: the
  four confs setting `CUDA_DEVICE_ORDER`, the five-card roster and both power
  declarations (275 W / 450 W), djev's `GPU="2"`/`GPU_UTIL=0.97`/8010+8011 with
  `djev.enabled: true`, `startsecs` 900/25/15, `policy.WATCHED`'s three programs, every
  timer's `OnCalendar` including the weekly Mondays, the alert fan-out and the ntfy phone
  channel, and `starlette/middleware/cors.py:91`. §Ports re-read against a live
  `ss -ltn` rather than changed: 8096, 8091, 8010/8011, 8080, 5173, 8093 and LiveKit's
  7880/7881 are all listening as the table says; the rows for Mission Control's 8021,
  heart-mula's 8500/8501 and LiveKit's 3005 media port name no listener, and the table
  does not say so the way it says it for 11434 and 8000 — noted, not chased (one filed
  item per review). Filed #5227, which also carries the stale
  `scripts/qmd-watcher.sh` path-citation exemption this doc correction exposes and the
  duplicate `engines` entry in `architecture/index.md`'s Retired section that already
  holds four `tests/test_architecture_coverage_doc_claims.py` nodes red at this commit.

- **2026-11-15 — stale.** Whole-document pass against `f9a6daa14d0d`. Wrong against the
  tree, and corrected here: §Model slots said the primary launcher's own `VLLM_VENV`
  fallback is the uninstalled `.venvs/vllm-qwen38-flash-next` and that a dropped
  `VLLM_VENV` exits 1 at the venv-exists guard — #3136 moved that fallback to the
  installed undated `vllm-flash-next-main` (`:224`), so the documented recovery now boots
  the 09-17 build instead of dying, and the two guards are at `:264-268` and `:611-619`
  rather than `:239-243`/`:578-581`; §GPUs named `start-qwen3-tts.sh` (retired 2026-11-10)
  as a live launcher and omitted `start-djev.sh`, which is the only pin for GPU 2's live
  tenant since its conf sets no `environment=` CUDA line; the unit paragraph still said
  five tracked units sit as plain copies when the installer re-ran on 2026-10-17 and all
  five plus `lloyd-graph-backup.*` are symlinks now (measured with `check_unit_file_links`
  and `ls -l ~/.config/systemd/user/`); the guardian row named two watched programs while
  `policy.WATCHED` is three since the TTS watch, disagreeing with the §Process-management
  sentence two pages up; `lloyd-persistence-window.timer` said `02:10` where its own
  sibling's row already credits #2754 with making both weekly Mondays. Re-read and
  unchanged: the five-card GPU roster and every power limit (`nvidia-smi` and the confs
  agree, `test_infrastructure_gpu_inventory.py` green at 22), the 12 `conf.d` programs and
  their serving ports against both tables, `startsecs` 900/25/15, the live listener set for
  every §Ports row, the 180/150 GiB ram-gate pair read from `ram-boot-gate.sh`, the
  275 W/450 W declaration, `memwatch.py`'s 15%/15 s/120/30 thresholds, the alert
  fan-out's six channels and `policy`'s 900 s/3600 s repeats, every timer's `OnCalendar`,
  the tailnet leaf valid to 2026-12-19, and `clients.json` still `{}`. Filed #4145, #4146.

- **2026-10-14 — current for the two tables that answer "what is running"
  (#2712, round SM_20261014_164921).** §Ports carried no `8501` row while
  §Process management credited that port to `lloyd-agent-worker`, so the tables
  disagreed in the one way a reader can act on: choosing an engine by port, the
  wake-miss rig could not be found at all. Fix: the row above, and both tables are
  now read against `agent-services/supervisor/conf.d/` by
  `tests/test_infrastructure_gpu_inventory.py` — the 14 `[program:…]` headers
  against the program table (`[group:lloyd-mc]` contributes no program, and its
  three members each have a conf of their own, which the test re-checks rather
  than assumes), and the `environment=…PORT=…` serving ports — 8010, 8011, 8012,
  8091, with `VLLM_PORT=`'s 5300/5310 excluded by key name and re-checked as ports
  no program is credited with — against §Ports, counting a cell that spells two
  ports as two ports, which the single-port shape this file used for its one
  §Ports lookup did not. The wider roster-owner question (the four prose copies
  #2698 named, [[vllm]] §2's Serves column) is left on #2712 for the owed-check
  pass, not decided here. Nothing else on this page was re-read on this pass:
  every other section still carries the dates below.

- **2026-10-14 — stale.** The later pass of the day: this one read the sections
  the #2697 entry below explicitly declined to re-read. Wrong against the tree:
  the venv inventory named `vllm-qwen38-flash-next` and `vllm-qwen3.8`, neither
  installed, and omitted `vllm-djev` and `vllm-omni`, both of which serve a
  program named elsewhere on this page; `_sync_secondary_llm_state` is
  `_sync_llm_slots` now, one hook for both GPU-2 slots holding the
  both-flags-true-start-neither rule; djev itself was in §GPUs and nowhere else,
  so the program and port tables still read as though `:8091` were GPU 2's only
  occupant; §Remote access said no tailnet leaf was on disk when
  `goliath…ts.net.crt` has been there since 2026-09-29 and is the cert Vite
  actually serves; four tracked timers (`vault-backup`, `cert-renew`,
  `persistence-window`, `egress-window`) were missing from the unit table, the
  "groundskeeper timer" named as a gap exists in neither the repo nor on disk,
  and "editing the repo copy is the deploy" is false for the five units that
  predate the installer's last run and sit as plain copies (#2714). Line-level
  citations corrected: the installer's line anchor, the qmd probe, the launcher's
  fp8 guard, and starlette's CORS module path (kept as the exempted span the path
  check knows, with what is actually installed said beside it). Re-read and unchanged: the §GPUs
  pin inventory and the five-conf count, `startsecs` 900/25/15, the
  OOM/memwatch/`lloyd.slice` history, the 180/150 GiB boot floors, the
  alert-fan-out and spoken-channel section, and the peer gate apart from the two
  sentences above. Filed #2712, #2713, #2714, #2715.

- **2026-10-14 — current for the GPU inventory and the tables that name the
  voice TTS (#2697).** §GPUs carried three rows against a five-card box: the two
  3090s landed on 2026-10-07 (`2e08e6d3`) and that commit updated [[vllm]] §2's
  clamp table but not this one; `agent-tts-omni` then took GPU 3 on 2026-10-09
  and appeared nowhere in this doc, so §Ports read as though voice spoke through
  `:8090`. Both rows, the program row, the port row and the
  `CUDA_DEVICE_ORDER` count are now pinned against the tree by
  `tests/test_infrastructure_gpu_inventory.py`. Nothing else on this page was
  re-read on this pass: every other section still carries the 2026-09-14 date
  below, and the access-boundary half the 2026-09-20 entry.

- **2026-09-20 — current for the access-boundary section.** #683 closed the
  hole the previous entry recorded as open, so the prose around it is rewritten
  instead of left describing a defect that no longer exists. Re-read, not
  inherited: `ApiPeerGate` — the gate is a plain-ASGI class since round 3, so
  the `@app.middleware("http")` handler `_require_client_cert` it replaced is
  gone from the tree — with `_cert_fingerprint`, `_is_trusted_peer`,
  `_trusted_networks`, `PRE_AUTH_PATHS` and `REFUSAL_CLOSE_CODE` in `server.py`;
  uvicorn 0.44.0 defaults
  `proxy_headers=True` with `forwarded_allow_ips="127.0.0.1"`, which is how
  Vite's `xfwd: true` reaches `request.client`; `config.yaml` still
  `server.host: 0.0.0.0`, so the bind half of #683 stays open and says so above.
  Every listener row and port table below is untouched by this round and still
  carries the 2026-09-14 date.

- **2026-09-14 — stale.** Checked every path, port, cadence, `startsecs`
  value and model/venv row against the tree and the live box; most held, and
  the corrections were small. Wrong: the fp8 fallback (a dropped `VLLM_VENV`
  now exits 1 at the launcher's QSA guard instead of booting BF16), the
  access boundary (the backend binds `0.0.0.0` and serves an unauthenticated
  `/api/*` to the LAN — #683), LiveKit's bind (signal is `0.0.0.0`;
  `rtc.node_ip` is only the *advertised* ICE address), the port table (no
   7881), and the unit-file exception list (four gaps, not two: untracked
   timers plus `thunderbird`/`voxtype` #1109 — now tracked and linked, so that
   one is closed — the installer linking the
   root-only power unit into the user manager #1108, and a dead tracked
  `agent-services/autonomy.service` #1110 — since removed). Recorded without changing: GPU 1
  at 450 W against a declared 400 W (#1107; the unit declares 450 W since
  2026-09-17).

## Related

[[vllm]], [[harness]], [[mission-control]], [[automod]], [[workers]],
[[voice]].
