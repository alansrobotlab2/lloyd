---
segment: architecture
tags: [architecture, lloyd, voice, livekit, tts, stt, asr, wakeword, speaker-id, vad, turn-detection]
type: reference
status: implemented
date: 2026-12-24
---

# Voice

Talking to Lloyd out loud, and Lloyd talking back. This is the whole round
trip in one place: the LiveKit transport, the hearing pipeline (VAD, wake word,
end-of-turn, ASR), the gate that decides whether an utterance becomes a turn,
the reply spoken while it streams, the cloned TTS voice, and the two
corrections applied to it on the way out. Where a piece has a setup story — a
model file on disk, a vendored upstream, a secret — that story is here too, and
[[infrastructure]] / `SETUP.md` carry only the pointer.

One agent worker (`lloyd-agent-worker`) sits in a LiveKit room with the
browser, turns what it hears into an ordinary user turn on a chat session, and
speaks the reply back — clause by clause as the model writes it — in a voice it
corrects client-side.

**The hearing and speaking halves were rebuilt on 2026-09-17** after a review
measured the old ones: the wake word had fired 5 times in 949 utterances, an
energy VAD was discarding normal-volume speech, Whisper `base.en` took longer
on shorter clips, and a reply was not spoken until it had been finished,
rewritten by a second model and found by a 500 ms transcript poll. "The
2026-09-17 rework" below is the account; the measurements that decided each
piece are in it, and `scripts/voice/` reproduces them.

## The round trip

Five processes, and the browser makes six. Only the hearing and shaping
stages share an address space; every hop between the boxes below is a socket,
which is why each half can be restarted, or break, on its own.

| Process | Port | Role | Launcher |
|---|---|---|---|
| `agent-livekit-server` | 7880 (+7881 TCP, 50000–50100 UDP) | the LiveKit SFU binary. Never reads TTS config | `agent-services/bin/start-livekit-server.sh` |
| `lloyd-agent-worker` | 8501 (loopback, diag only) | `agent-services/livekit_worker.py` + `agent-services/voice/` — hearing, the gate, streaming TTS | supervisord runs it directly |
| `agent-tts-omni` | 8093 | Qwen3-TTS 1.7B Base on vLLM-Omni, OpenAI-shaped `/v1/audio/speech` — the server voice uses since 2026-10-09 (GPU 3) | `agent-services/bin/start-qwen3-tts-omni.sh` |
| `lloyd-mc:lloyd-backend` | 8080 | `/api/voice/*`, `/api/livekit/token`, the turn itself | `server.py` |
| `lloyd-mc:lloyd-frontend` | 5173 | Vite: proxies `/api` to the backend and `/livekit` to the SFU | `npm --prefix web run dev` |

The worker is pinned to **GPU 0** (the desktop 3090) by `CUDA_VISIBLE_DEVICES`
in its supervisord program — the vendored TTS server (`agent-tts` on port `:8090`) shared
that card as the fallback until it was retired on 2026-11-10 — see
[[infrastructure]] for why the worker must stay off GPU 1 — and the TTS server
voice actually uses runs on **GPU 3**, one of the two 3090s added 2026-10-07,
pinned by UUID. Every model the
worker runs is CPU ONNX: Silero VAD, openWakeWord, turn-1-mini, Parakeet (via
sherpa-onnx) and the CAM++ speaker encoder (onnxruntime). The worker's VRAM is a dependency initialising a
CUDA context, not a model.

```mermaid
graph TB
    Browser["Browser mic<br/>VoiceRoom.tsx"] -->|"WebRTC"| SFU["agent-livekit-server<br/>:7880"]
    SFU --> Worker["lloyd-agent-worker"]

    subgraph "hearing thread, one per participant (voice/)"
        RS["StreamResampler → 16 kHz"] --> WW["ContinuousWakeWord<br/>(openWakeWord, fed every frame)"]
        RS --> VAD["SileroSegmenter"]
    end
    Worker --> RS
    WW -->|"wake event, mid-word"| Gate
    VAD -->|"utterance"| Gate["gate: Smart Turn → Parakeet →<br/>wake / text-wake / window"]

    WW -.->|"POST /api/voice/prewarm"| Backend
    Gate -->|"POST /api/voice/inject {stream:true}"| Backend["backend :8080"]
    Backend -->|"SSE: the turn's own events"| Clauses["ClauseStream<br/>(voice/speakable.py)"]
    Clauses -->|"POST /v1/audio/speech, per clause"| TTS["Qwen3-TTS :8093<br/>agent-tts-omni"]
    TTS -->|"s16le PCM"| Shaper["OutputShaper<br/>presence EQ + WSOLA"]
    Shaper -->|"100 ms frames"| SFU
    SFU --> Browser

    Guardian["guardian speak.py"] -->|"POST /v1/audio/speech"| TTS
    Guardian --> Speakers["local speakers<br/>(paplay/pw-play/aplay)"]
```

End to end, one utterance:

1. The browser mints a room-scoped JWT from `POST /api/livekit/token` and joins
   `lloyd-<session_id>` over WebRTC.
2. `WorkerManager` sees a room with a non-agent participant within 2 s and
   opens a `RoomBridge` on it. Each participant's audio gets its own
   `HearingThread`, which runs a `HearingPipeline` off the event loop.
3. Every frame is resampled once to 16 kHz and fed to the wake word and to
   Silero. The wake word fires **while the word is being said**; the worker
   opens the window, pushes `wake_state: listening` to the browser and asks the
   backend to prewarm the session's prompt, all before the sentence ends.
   Inside a conversation no wake word fires, so the onset of the locked
   speaker's speech asks for the same prewarm, and a keep-warm touch every
   15 s holds the prefix in the engine's cache while the conversation is open
   (2026-10-12, "Prewarm" below).
4. Silero closes the utterance after 380 ms of silence. The end-of-turn
   model (turn-1-mini, fed every frame) decides whether it is a finished
   thought (if not, it is held, and released the moment the model's score
   crosses or joined to what follows); Parakeet transcribes it in ~60 ms.
5. The gate decides: wake detected in it, or a transcript that opens with a
   wake phrase, or the locked speaker's continuation window. What survives is
   POSTed to `/api/voice/inject` with `stream: true`.
6. The backend enqueues an ordinary user turn — with a voice reminder in the
   prompt's tail and thinking off — and streams that turn's own events back.
7. The worker cuts the streamed text into clauses and sends each to TTS the
   moment it is complete; `OutputShaper` corrects the audio and 100 ms frames go
   out on the `lloyd-tts` track while the model is still writing.

## LiveKit: the transport

### Rooms are sessions

`WorkerManager` polls LiveKit's RoomService every `POLL_INTERVAL` (2 s) and
joins any room whose name starts with `livekit.room_prefix` (`lloyd-`) and
which has a non-agent participant. The room name *is* the routing key: a
`RoomBridge` strips the prefix and treats the remainder as the chat
`session_id`, so `lloyd-20260911_120001_abcd` bridges audio into that session
and nothing else. The browser gets a room-scoped JWT from
`POST /api/livekit/token`, which builds the same name from the same prefix —
the two halves agree because they read one config key, not because anybody
kept them in step.

A bridge is torn down only after `_IDLE_GRACE_SECONDS` (15 s) of zero remote
participants. A participant flickering off and on for a second would otherwise
force an immediate reconnect, and the reconnect is the expensive half.
LiveKit's own `room.empty_timeout` (300 s) then reaps the room itself.

`disconnect` waits up to 8 s on in-flight utterance handlers before dropping
the room, so the last thing said before someone closes the tab still lands in
the session.

### Two URLs, and only one of them is for browsers

`livekit.url` (`ws://127.0.0.1:7880`) is the **worker's** URL and is never
handed to a client. Browsers connect through Vite's `/livekit` proxy, which
terminates TLS and forwards plain ws to loopback — so
`_livekit_url_for_request` builds the client URL from the public host the
browser actually used, reading `X-Forwarded-Host` / `X-Forwarded-Proto` that
Vite sets (`xfwd: true`). An explicit `livekit.client_url` still wins for
setups that need it.

The proxy entry needs `ws: true` or the upgrade dies at the Vite layer with
nothing in the backend's log.

### The ICE address is resolved at boot, and must never be hardcoded

LiveKit binds its media ports to `rtc.node_ip`, and a stale value does not
error — the bind silently fails, no media sockets exist, every ICE negotiation
times out in `wait_pc_connection`, the agent never hears anything, and voice is
simply dead. That is exactly what the 08-22 box migration did: the tailnet
reassigned the host from `100.72.151.100` to `100.105.113.88` and LiveKit went
on advertising an address the machine no longer owned.

So `agent-services/conf/livekit.yaml` carries `node_ip: ${LIVEKIT_NODE_IP}` and
`start-livekit-server.sh` resolves it at every boot — `tailscale ip -4` first,
waited for up to `LIVEKIT_IP_WAIT_S` (120 s) because supervisord can start it before
the network is up (the 2026-12-09 reboot left it FATAL), and only then the
default-route source address as a fallback. Both lookups end in `|| true`: under
`set -euo pipefail` a failing `tailscale ip` failed the assignment itself, so
the wait added after 12-09 exited 1 on its first try, silently, and the
2026-12-14 reboot left LiveKit FATAL for seven hours
(`tests/test_start_livekit_server_node_ip.py` runs the launcher against stubs
for exactly that boot). The launcher then renders the template
through `envsubst` into `livekit.yaml.runtime` (chmod 600, gitignored) and
execs the binary against that. It downloads the binary itself on first run
(`LIVEKIT_VERSION`, currently 1.11.0, to `~/.local/bin/livekit-server`).

Pinning the candidate to the Tailscale address is what makes remote voice work
from anywhere on the tailnet. The accepted trade-off is that a LAN client with
no Tailscale cannot use voice at all.

### Tokens and secrets

`POST /api/livekit/token` takes a `session_id`, builds the room name, and mints
a JWT with `room_join`, `can_publish`, `can_subscribe` and `can_publish_data`
scoped to that one room — the data grant is what carries the interrupt button
and `client_info`. Identity defaults to a fresh uuid, and *one browser tab is
one identity*, which the continuation gate then leans on.

`LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET` live in `.env` (gitignored) and reach
config.yaml through `${VAR}` placeholders. The start script parses them out of
`.env` by hand rather than sourcing it — other entries contain spaces and would
not survive `source`. Rotate with `bash scripts/gen-livekit-secrets.sh`; the
backend answers 503 rather than minting an unsigned token when they are absent.

## Hearing

`agent-services/voice/` is the whole of it, and none of it imports LiveKit or
the worker — so every stage can be driven from a WAV. That is the point of the
split: the pipeline it replaced lived inline in `RoomBridge`, could not be
built without a room, and was observable only through its log, which is how
5 wake fires in 949 utterances went unnoticed for three weeks.

| Module | Stage |
|---|---|
| `resample.py` | `StreamResampler`: one stateful resample to 16 kHz, shared by every model |
| `wake.py` | `ContinuousWakeWord`, `WakeWordFactory`: openWakeWord fed continuously |
| `vad.py` | `SileroSegmenter`: speech, not energy |
| `turn.py` | `SmartTurn`, `Turn1Mini`: "was that a finished thought?" |
| `asr.py` | `SherpaOfflineRecognizer` (Parakeet), `WhisperRecognizer`, `SherpaStreamingRecognizer` |
| `pipeline.py` | `HearingPipeline`: owns one stream's clock and emits `HearingEvent`s |
| `runner.py` | `HearingThread`: one per participant, off the event loop |
| `speakable.py` | `ClauseStream`: the speaking half's text segmenter (below) |
| `conversation.py` | the open-microphone state machine and its three vocabularies |
| `addressee.py` | "is this for me?" — one frozen djev question per candidate |
| `thinking.py` | the thinking-tone frame generator |
| `timeline.py` | per-spoken-turn latency marks, and the row they are persisted as |

### One stream, one clock, one thread

Everything in the pipeline holds per-stream state — the resampler's filter
history, Silero's recurrent state, openWakeWord's feature window — so a
`HearingPipeline` is per participant and never shared. Every index it reports
is 16 kHz samples since the stream opened, which is how a wake detection
(stamped by a model that reads 1280-sample frames) is attached to an utterance
(closed by one that reads 512).

It runs on its own thread, fed by an unbounded queue, and posts events back
with `call_soon_threadsafe`. The pipeline costs ~6% of a core per participant
but arrives as a spike every eighth frame, on the loop that paces TTS frames
into LiveKit; and `asyncio.to_thread` per 10 ms frame would be a hundred
handoffs a second. The queue never drops audio, because a bounded one that did
would reintroduce the silent gaps this work removes.

**The resampler guards both edges.** `resample_poly` zero-pads each end of
whatever it is handed. The first cut only prepended history and still emitted
the tail — 6.7e-2 peak error against the one-shot result, audible, and
invisible to anything but `test_streaming_matches_one_shot`, which now pins it
to 1e-6. It holds the last filter-length of input back until it has right-hand
support: 2.7 ms of delay at 48 kHz.

### Segmentation: Silero, not an energy threshold

The energy VAD was the root cause of voice barely working. Its `speech_rms`
was 0.025 and every wake-word utterance in the diagnostic corpus measured
`rms_mean` 0.013–0.017 — normal speech at a normal distance sat below the
speech threshold, so only the loudest syllables crossed it and sentences
arrived as fragments with the quiet parts missing. No threshold could fix it:
loudness is the wrong quantity. Silero asks whether the sound is speech;
measured here its mean speech probability held at 0.87–0.89 across a 16×
attenuation, and it costs 0.14 ms per 32 ms frame.

`livekit.vad`: `threshold` 0.45 (a false positive is cheap now — the gate
decides — and a false negative is a sentence never heard), `min_silence_ms`
380, `speech_pad_ms` 220 of pre-roll, `min_utterance_ms` 250,
`max_utterance_ms` 30000. The old `min_voiced_ratio` is gone: Silero's
probability *is* the voicing measure, and a second one on top dropped 208
utterances. A capped utterance continues straight into the next rather than
waiting for a fresh onset, so the word after the cap survives; a participant
who leaves mid-sentence has it flushed.

**The 2026-09-24 bake-off kept Silero** (`scripts/voice/vad_eval.py`). FireRedVAD
(Stream-VAD, Apache-2.0, exported to ONNX with a numpy Kaldi fbank) and TEN VAD
were driven through this same state machine over 400 LibriSpeech utterances
with known boundaries on the corpus's own room tone, 64 min of ESC-50
non-speech, and the 500 corpus clips labelled by Parakeet. A lower threshold or
a shorter `min_silence_ms` always closes sooner and always splits more, so the
comparison is the close decision *at Silero's own split count*:

| | offset p50/p90 at 126 splits (Silero's 380 ms) | at 220 splits (250 ms) | ESC false /h | corpus non-speech clips triggered | CPU per s of audio |
|---|---|---|---|---|---|
| Silero 0.45 | 411 / 471 ms | 283 / 343 | **29** | **48** / 190 | 3.2 ms |
| FireRed 0.7 | 401 / 499 | 296 / 394 | 340 | 52 | 17.6 ms |
| TEN 0.7 | 380 / 586 | 256 / 406 | 202 | 61 | 5.7 ms |
| TEN 0.8 | 437 / 508 | 316 / 389 | 106 | 31 | 5.7 ms |

At ~18 dB SNR (4× the room tone, closer to real speaking levels) Silero was
best or tied at equal splits (429/606 ms against TEN 443/810, FireRed 459/634);
only at ~11 dB did TEN 0.7 close sooner (383 vs 418 ms p50 at 156 splits) while
Silero's hangover grew and it merged 49 turns. No candidate won on both offset
and false segments, and both fire 4–12× as often on dogs, crows, pigs and
frogs. FireRed's recall edge is small (0 of 67 speech clips missed vs 1).
TEN's `libten_vad.so` also needs libc++, which this host does not have, and
sherpa-onnx's TEN binding returns a thresholded boolean the hysteresis cannot
use. The silero-vad 6.2.3 wheel's `silero_vad.onnx` is byte-identical to the
vendored 6.2.2 one.

**`min_silence_ms` is the lever, and it costs splits.** Silero at 0.45 on the
same 400 utterances (which hold 239 internal pauses ≥ 200 ms, 181 ≥ 250, 85 ≥
380): 380 ms → 126 extra splits in 94 utterances, close p50 411 ms; 250 ms →
220 in 155 (+94, +75%), 283 ms; 200 ms → 254 in 169 (+128), 251 ms. At ~18 dB:
106 / 197 / 222. On the 67 real-room clips Parakeet heard as speech: 3 / 8 / 8
extra splits (2 / 7 / 7 clips). So 250 ms buys ~128 ms and puts a pause-split
in about four of ten read utterances, each of which Smart Turn has to hold.

**Smart Turn does not hold them, so 250 ms does not ship** (`vad_eval.py gate`).
The same streams through the whole gate: the real `SileroSegmenter`, Smart
Turn v3.2 at 0.5 on the audio since the held turn began, an unfinished verdict
held and glued to the next utterance, and the 2.2 s hold timeout releasing it
(verdict cost fixed at 20 ms, the flush loop's mean 125 ms added to a timeout).
A *cutoff* is a committed turn that ends inside a ground-truth utterance;
Parakeet's punctuation of the committed audio splits those into ones at a
sentence end (a LibriSpeech utterance often holds several sentences) and
mid-sentence ones:

| `min_silence_ms` | mid-sentence cutoffs / 400 | all cutoffs inside an utterance | splits a hold rescued | true ends held to the timeout | end → commit p50 / p90 |
|---|---|---|---|---|---|
| 380 | **31 (7.8%)** | 125 (31%) | 1 | 36 | 439 / 546 ms |
| 250 | **70 (17.5%)** | 213 (53%) | 7 | 29 | 308 / 396 |
| 200 | 73 (18.2%) | 246 (62%) | 8 | 30 | 276 / 366 |
| 380, ~18 dB | 18 (4.5%) | 105 (26%) | 1 | 34 | 465 / 865 |
| 250, ~18 dB | 39 (9.8%) | 195 (49%) | 2 | 27 | 332 / 572 |

250 is 131 ms faster at the median and 5–10 points worse on mid-sentence
cutoffs, against a rule of no more than ~1 point. Smart Turn called almost
every read-speech pause "complete" — it glued 1–8 of 105–246 splits — and
called 7–9% of genuine ends "unfinished", which then wait out the 2.2 s
timeout. The timeout itself cut 6–15 turns whose speaker was still talking:
`_flush_held_loop` releases at the deadline without asking whether the VAD is
mid-utterance. Caveats: this is read speech, Smart Turn was trained on
conversation, and "mid-sentence" is Parakeet's punctuation; the 380 → 250
difference is the measurement, not the absolute rate.

**turn-1-mini measured against it (2026-10-09): the same cutoffs, a far
shorter tail — it ships.** p99lab's turn-1-mini (Apache-2.0, 5.3M
parameters, a streaming audio-only model with the 4 kHz low-pass and log-mel
inside its ONNX graph, ~2 ms per 160 ms step on one core) leads every
downloadable model on LiveKit's eot-bench — 22.6% false cut-offs at a 300 ms
budget against Smart Turn v3.2's 35.2%, on real human-to-agent conversation.
Two things had to be true of the integration before the number meant
anything here:

- **It must hear the stream, not the utterance.** Its answer depends on the
  ~7 s before the close: scored from a zero state over the utterance's own
  audio it disagrees with the continuous stream on 13–40% of closes, and
  only 8 s of real preceding audio brings that to 2 of 99. So the hearing
  pipeline feeds it every frame (`HearingPipeline(turn=…)`) and the gate
  reads `HearingEvent.turn_p`; `vad_eval.py gate --turn-backend turn-1-mini`
  streams it the same way.
- **A hold is released when the score crosses, not at the timeout.** The
  model keeps scoring the silence after a close; the worker's hold loop
  checks it every 250 ms and releases a held turn as soon as the speaker is
  quiet and the score has crossed (`hold_released`). Without this rule the
  model was only level with Smart Turn.

Its scores are not calibrated (eot-bench's 300 ms operating point is 0.06;
a finished question in the fixtures reads 0.16 after 380 ms of silence, the
cut phrase 0.001), so the gate was swept over the threshold. Two corpora:
the 400 read LibriSpeech utterances above, and **eot-bench's English split**
(`livekit/eot-bench-data`, CC-BY-4.0: 400 user turns from real calls, each
with word timestamps, 701 internal pauses ≥ 200 ms against the read set's
239), built into the same ten-stream shape with a turn's true end at its
last word (`~/.cache/lloyd-voice-eval/eot-gate/`). Smart Turn at the doc's
fixed 20 ms verdict cost, turn-1-mini at 5 ms, Parakeet splitting cutoffs
into sentence-end and mid-sentence as before:

| detector (hold policy) | corpus | `min_silence_ms` | mid-sentence cutoffs / 400 | true ends held to the timeout | end → commit p50 / p90 |
|---|---|---|---|---|---|
| Smart Turn 0.5 (2.2 s timeout) | read | 380 | 35 (8.8%) | 42 | 441 / 2275 ms |
| **turn-1-mini 0.06 (release on cross)** | read | 380 | **32 (8.0%)** | **29** | 475 / **1169** |
| turn-1-mini 0.04 (release on cross) | read | 380 | 33 (8.2%) | 17 | 454 / 979 |
| Smart Turn 0.5 | read | 250 | 72 (18.0%) | 36 | 311 / 405 |
| turn-1-mini 0.06 (release) | read | 250 | 60 (15.0%) | 28 | 356 / 1164 |
| Smart Turn 0.5 (2.2 s timeout) | conversation | 380 | 148 (37.0%) | 70 | 462 / 2758 |
| Smart Turn 0.5 (0.8 s timeout) | conversation | 380 | 186 (46.5%) | 63 | 455 / 1347 |
| **turn-1-mini 0.06 (release on cross)** | conversation | 380 | **146 (36.5%)** | **3** | 445 / **1048** |
| turn-1-mini 0.04 (release on cross) | conversation | 380 | 150 (37.5%) | 1 | 431 / 894 |
| turn-1-mini 0.06 (timeout only) | conversation | 380 | 146 (36.5%) | 67 | 443 / 2741 |
| Smart Turn 0.5 | conversation | 250 | 208 (52.0%) | 61 | 322 / 2612 |
| turn-1-mini 0.06 (release) | conversation | 250 | 203 (50.8%) | 3 | 306 / 981 |

Smart Turn's read-speech rows reproduce the September table within
ASR-punctuation noise. What the table says:

- **Cutoffs are a wash.** At 380 ms both detectors cut 8–9% of read
  utterances and ~37% of conversation turns mid-sentence (eot-bench is built
  from long deliberate pauses; that 37% is the same 35% its own harness
  reports for Smart Turn at 300 ms). turn-1-mini is 0.5–0.8 points better at
  0.06 and 0.5 worse at 0.04, inside the noise.
- **The tail is not.** Smart Turn calls 10–17% of genuine ends "unfinished"
  and every one of those waits out the 2.2 s timeout; shortening the timeout
  cuts people off instead (0.8 s: +9.5 points on conversation). turn-1-mini
  with release-on-cross holds 3 of 400 conversation ends and 29 of 400 read
  ends to the timeout, and the p90 end-to-commit drops from 2.76 s to 1.05 s
  on conversation and 2.28 s to 1.17 s on read speech, for ~30 ms at the
  median.
- **250 ms still does not ship**: it costs 7–14 points of mid-sentence
  cutoffs on either detector, on either corpus.

0.06 is the operating point (at or under Smart Turn's cutoffs on both
corpora); 0.04 is ~150 ms faster at the tail for half a point of cutoffs on
conversation; 0.10 and above hold more true ends than they rescue splits.
Caveats: "mid-sentence" is Parakeet's punctuation on disfluent real speech;
the read corpus is synthetic streams with room tone; and neither corpus is
this house's far-field audio, which `replay.py run` over `ww_diag` now
scores with the configured detector. Results, JSON per row:
`~/.cache/lloyd-voice-eval/turn-gate-2026-10-09/` (`eot-*` for the
conversation corpus).

### The acoustic wake word, fed continuously

The old `AcousticWakeWord` waited for the VAD to close an utterance, reset the
model and swept `predict()` across it. That gated the wake word on the very
component dropping the audio, and it shared one stateful `Model` across every
room from a thread pool. Now each stream owns a model fed every frame and
never reset, so the word is heard as it is said:

- **It fires as the word ends**, measured −60 to +20 ms from the last phoneme
  (`test_the_wake_fires_as_the_word_ends_…`). The window opens, the browser
  shows "Listening" and the backend starts prewarming before the sentence is
  finished — 1.8–1.9 s before its end in the end-to-end runs.
- **False accepts fell from 6 to 0** on the 496 non-wake utterances of real
  room audio in the diagnostic corpus, at the production threshold of 0.4
  (`scripts/voice/replay.py compare-wake`). A reset model sees an empty
  feature history, and on that the tail of a word ("…oyd", "go go") scores
  like the whole phrase.
- **Recall roughly doubled** on 48 synthetic wake phrases in six voices: 10
  for the sweep, 17–23 continuous depending on lead-in and level.

A note on what was *not* the problem, because the first version of this doc
claimed it was: `predict()` zeroes its first 5 outputs after a reset, but only
its outputs — the feature buffers keep filling — so a word that starts 200 ms
into a swept clip still scores 0.95. Measure before believing a mechanism.

`WakeWordFactory.validate()` runs at boot and a missing model file is a boot
error, not a warning: the old fallback to text matching is how the worker
stayed silently deaf. It also absorbs openwakeword's 0.4 → 0.6 constructor
change; 0.4.0 is installed and nothing here needs 0.6. `refractory_ms` 1500
stops one "hey Lloyd" opening the window three times (the score stays high for
several frames after the word). The running peak score is reset at each speech
onset, so the `wake_peak` on a drop line describes that utterance.

**The models were the weak link, so `Hey_Lloyd.onnx` was retrained** the same
evening. Even fed continuously, it and `Lloyd.onnx` caught fewer than half of
clean synthetic wake phrases — almost none of "Hi / Okay / Hello Lloyd" — and
scored "Floyd came over" at 0.59. Its replacement, `hey_lloyd.onnx`, is a
livekit-wakeword conv-attention classifier over the same `(16, 96)` embedding
window, so it loaded into the existing runtime with no code change (see
"Retraining the wake word" below). Held-out — ten Qwen3-TTS voices, a different
engine from the Piper voices it was trained on — through the worker's own
runtime (`scripts/voice/wake_eval.py`):

| model set | "hey / hi / okay / hello Lloyd" (60) | bare "Lloyd" (20) | near-misses (80) | real room (496 utts) | LibriSpeech (8 min) |
|---|---|---|---|---|---|
| `Hey_Lloyd` + `Lloyd` @ 0.4 (before) | 16 | 7 | 2 | 0 | 0 |
| `hey_lloyd` + `Lloyd` @ 0.7 (now) | **33** | 5 | **0** | 0 | 0 |

`Lloyd.onnx` stays, for bare "Lloyd…": at 0.7 it adds 5 of 20 of those and no
false accepts on any set, including 24 sentences that merely *mention* Lloyd.
Its training recipe was lost with the old disk; `hey_lloyd.onnx`'s is in the
repo. The threshold rose from 0.4 because the new model's scores sit higher
across the board — at 0.4–0.6 it fired once in the real-room corpus.

**A fire on a mention is not a request.** One mention in 24 fires either way:
"Did Lloyd finish the report?" scored 0.93 on the new model, because "did Lloyd"
sounds like "hi Lloyd". The gate used to inject any acoustically-woken sentence
whose transcript it could not match, trusting the acoustic model over Whisper's
spelling. Parakeet spells the name right, so `_mentions_wake_name` now drops a
woken utterance whose transcript names Lloyd *mid-sentence* ("did Lloyd…", "I
told Lloyd…", "Lloyd's car…") while keeping the name first or last as an
address ("what time is it, Lloyd?"). A transcript with no name in it at all is
still a mishearing, and the acoustic model still wins.

The transcript also carries recall on its own:

### The second wake path: the transcript

`livekit.wake.text_fallback`: an idle utterance the acoustic model did not
claim is transcribed, and wakes Lloyd if the transcript **opens** with a wake
phrase (`_strip_wake_word`, one leading "uh" / "um" / "oh" allowed, never two —
"so I told Lloyd" is the name, not an address). Measured on the same sets:

| wake path | 48 wake phrases, 6 voices | 48 near-misses | 496 real room utterances |
|---|---|---|---|
| acoustic, continuous | 17–23 | 0–1 | 0 |
| transcript opens with a wake phrase | **40** | **0** | **0** |

This was never viable before: it means transcribing every idle utterance, and
Whisper cost 2.76 s a clip. Parakeet costs ~60 ms. The acoustic path stays — it
fires mid-word, the transcript only at utterance end — so the two together are
what `text_fallback: true` means.

### End of turn: turn-1-mini, and Smart Turn before it

A VAD answers only "has the sound stopped", and every pause inside a sentence
looks like the end of one: the old 500 ms silence both cut people off and cost
every turn half a second. An end-of-turn model turns the trade into a
decision. In the window, an utterance it calls unfinished is **held** and
glued to what comes next, so the silence can be 380 ms without sending half a
question; `hold_timeout_ms` (2200) releases a held turn when the speaker
simply trails off, and `hold_max_seconds` (12) bounds how much can
accumulate. Both detectors fail open **at inference** — a `predict` that raises
is logged and answered as "complete", because answering early beats not
answering. Loading is the other case: a model file that is missing raises in
`voice/turn.py::build_turn_detector`, which `WorkerManager.__init__` does not
catch, so the worker dies at boot rather than running deaf. A tree whose
configured backend's `.onnx` is absent is therefore not startable (see
"What a rebuild has to restore"). `turn_detection.backend` picks the detector.

**Since 2026-10-09 the detector is turn-1-mini** (p99lab, Apache-2.0, 5.3M
parameters; `Turn1Mini`), a *streaming* model: the hearing pipeline feeds it
every frame with its state carried and reads its score at each close
(`HearingEvent.turn_p`), and because it keeps scoring through a hold, the
worker's hold loop releases a held turn the moment the speaker is quiet and
the score crosses (`_turn_score_crossed`, reason `hold_released`) instead of
waiting out the timeout. That release is the whole gain — the measurement is
under "Smart Turn does not hold them" below: the same mid-sentence cutoff
rate as Smart Turn on read speech and on real conversation, with held true
ends 70 → 3 of 400 and the end-to-commit p90 2.76 s → 1.05 s. The
threshold is 0.06 and is not comparable to Smart Turn's: its scores are
uncalibrated and low (a finished question ~0.16, a cut phrase 0.001). ~2 ms
per 160 ms step on one core, whatever the utterance length.

**Smart Turn v3.2** (`SmartTurn`; pipecat, BSD-2-Clause, 8 MB int8 ONNX: a
Whisper-tiny encoder with a linear head over the last 8 s) was the detector
from 2026-09-17 and stays selectable (`backend: smart-turn`). It is asked
once per close, on the joined audio. Its preprocessing must match pipecat's `inference.py` exactly, since the head
is a linear probe on a frozen encoder: keep the last 8 s, zero-pad to 128000
samples, zero-mean/unit-variance over the *real* samples only, re-zero the
padding, then Whisper's own log-mel — faster-whisper's `FeatureExtractor`,
which is that mel to the line, with `padding=0` for exactly 800 frames. The
check that it is right: a complete question scores 0.976 and the same voice
cut mid-phrase 0.019 (`test_a_finished_question_and_a_cut_phrase_are_told_apart`).
~75 ms on this CPU. It runs only on utterances that already passed the wake
gate or the window, never on idle room audio.

### ASR: Parakeet

`livekit.stt.backend: parakeet` — NeMo Parakeet TDT 0.6B v3, int8, through
sherpa-onnx on 4 CPU threads, no GPU. LibriSpeech validation.clean, 73 clips,
via `scripts/voice/asr_eval.py`:

| | WER clean | WER at 10 dB SNR | RTFx |
|---|---|---|---|
| parakeet | **3.83%** | **9.30%** | 24× |
| whisper base.en (fallback off) | 10.61% | 18.96% | 16× |

On utterance-length audio the gap is wider: a 1 s clip took `base.en` 2.76 s
in production and Parakeet 0.06 s. Whisper was *slower on shorter audio*
(0.57 s for clips over 8 s) because its temperature fallback re-decodes the
whole clip each time a tightened threshold fails, and short utterances are what
fail them. `backend: whisper` remains as the fallback, with
`temperature_fallback: false`, which alone took it from 2.75 s to 0.62 s.
Audio reaches sherpa already at 16 kHz: handed 48 kHz it builds a fresh
resampler per stream and logs a paragraph each time.

#### Names and terms: a second, biased decode

The first real session on Parakeet (2026-09-18) heard "how many items are in
our Lloyd backlog" as "back block". Whisper had been handed
`~/obsidian/hotwords.md` (the family and project names) and Parakeet never
was. Three things made the obvious fix the wrong one:

- **sherpa biases only in beam search, and beam search alone is worse here**:
  LibriSpeech 3.83% → 4.78% clean, and it changes 188 of 500 real-room
  transcripts — mostly silence turned into "Mm." or "Yeah.", which inside a
  follow-up window would be sent to Lloyd as a turn.
- **sherpa will not take hand-split pieces.** Handed `▁back log` it splits at
  the `▁`, logs `Cannot find ID`, skips the word and loads anyway. It needs
  `modeling_unit: bpe` and a sentencepiece vocab to encode words itself; the
  export ships only `tokens.txt`, so `bpe_vocab_from_tokens` rebuilds one
  (pieces in merge order, score `-id`). `test_every_configured_hotword_encodes…`
  fails on that log line.
- **Biasing toward the wake name wakes Lloyd.** With "Lloyd" on the list,
  "Floyd came over yesterday" came out "Lloyd came over yesterday" — a
  transcript that opens with the wake word. The worker excludes every wake-word
  token (`parakeet_hotwords(…, exclude=)`).

So `HotwordRecognizer` runs greedy and a biased beam decode side by side (the
biased one on its own thread) and keeps greedy's transcript unless the biased
one *gained* a word on the list (`prefer_biased`). Measured with
`scripts/voice/hotword_eval.py` on 132 held-out TTS sentences that contain a
hotword and 72 sound-alikes that do not (`synth_hotword_corpus.py`: "the back
lot", "Emily", "stomping", "Floyd"), plus LibriSpeech and the 500 real
utterances:

| the configured list (10 words) | hotword recall | false insertions | LibriSpeech clean / 10 dB | real changed |
|---|---|---|---|---|
| greedy (before) | 87/132 | 0/72 | 3.83% / 9.30% | — |
| beam + list @1.0 | 104/132 | 0/72 | 4.78% / 8.78% | 186/500 |
| **greedy, biased where it gains @1.0** | **106/132** | **0/72** | **3.83% / 9.30%** | **1/500** |

The one real change is "back block" → "backlog". Per word, greedy →
combined: LiveKit 0 → 6 of 6, Stompy 5 → 11 of 12, Alan 5 → 9 of 12, Lisa,
Inner Voice and backlog one more each. With a 13-word list at 1.5 recall
was 110/132 but "the back lot" became "the backlog" for four voices, so 1.0.
autotriage, autocode and Mission Control were tried and did not gain, so
`livekit.stt.hotwords` lists only backlog, LiveKit and Inner Voice; the vault
file is read as it is ("gr00t" does nothing either — the model hears
"group"). The price is
~+100 ms per utterance and a second copy of the model, ~1 GB. The
transcript's `backend` reads `parakeet+hw` when the biased decode was used,
so the diag line says which one spoke. `parakeet_hotwords: false` is the
switch.

`livekit.stt.streaming` (off) runs a cache-aware streaming model for live
partial transcripts on the data channel (`partial_transcript`). Nothing
consumes a partial at either end yet — `VoiceRoom`'s data handler returns on
any message type but `wake_state` — and the committed transcript is always the
offline recogniser's, so switching this on today buys a model load and no
visible change. Live captions and preemptive generation are the reasons to turn
it on. `SherpaStreamingRecognizer` takes either export layout, told apart by
the files in `model_dir`: `model.onnx` (FastConformer CTC, the
`nemo-streaming-480ms` default) or `encoder/decoder/joiner(.int8).onnx` (a
transducer); `precision: int8|fp32` picks which file, and `language` is the
per-stream hint the multilingual Nemotron 3.5 export needs (`en`).

#### Streaming bake-off (2026-09-24): nothing replaces the default yet

`scripts/voice/asr_stream_eval.py` measures what `asr_eval.py` cannot: each
clip fed in 20 ms frames on a simulated wall clock (a result exists when the
decode that consumed the frame returns, so a model slower than real time falls
behind as it would live), *partial lag* per word (first correct appearance in
the running hypothesis minus that word's end by Parakeet TDT's own timestamps,
on words the two agree on), `<EOU>` latency and false triggers against Smart
Turn, and CPU. LibriSpeech **test-clean**, every 13th row (202 clips, 1513 s);
lag and RTF from the first 60 of those. All CPU, streaming decode on 2
threads, while other jobs held the host at a load of ~50 on 32 cores, so RTF is
pessimistic in absolute terms and fair between rows.

| model (sherpa-onnx unless noted) | WER (202) | vs TDT | lag p50 / p90 | RTF @2t | `<EOU>` |
|---|---|---|---|---|---|
| **Parakeet TDT 0.6B v3** (offline, final) | **2.09%** | — | n/a | 0.06 @4t | — |
| parakeet_realtime_eou_120m-v1, fp32 | 3.43% | +64% | **131 / 293 ms** | 0.19 | yes |
| parakeet_realtime_eou_120m-v1, int8 (own quant) | 3.62% | +73% | 126 / 294 ms | 0.20 | yes |
| nemotron-speech-streaming-en-0.6b, 160 ms | 2.48% | +19% | 370 / 630 ms | 0.81 | — |
| nemotron-3.5-asr-streaming-0.6b, 160 ms, `en` | 3.50% | +67% | 402 / 661 ms | 0.74 | — |
| Moonshine v2 streaming medium (moonshine-voice SDK) | 2.48% | +19% | 862 / 1482 ms | 0.62 | — |
| FastConformer transducer, 80 ms | 2.81% | +34% | 372 / 534 ms | 0.23 | — |
| FastConformer CTC, 480 ms (`nemo-streaming-480ms`, on disk) | 3.20% | +53% | 700 / 944 ms | 0.08 | — |

The bar was a partials model within ~10% relative of TDT's WER at ≤200 ms lag
on CPU, and nothing clears both halves. The EOU 120M is the only one under
200 ms, at +64% WER; Nemotron 0.6B and Moonshine medium are the closest on WER
(+19%) at 370 and 862 ms, and Nemotron costs most of a core per stream.
Against Parakeet run fresh on the 33 room utterances where it hears 4+ words
(`~/lloyd-data/ww_diag`; far-field, mostly the TV), every streaming model disagrees
with it on 43–54% of words (EOU fp32 43%, Nemotron 47%, Moonshine 49%, CTC
480 ms 54%) — nothing here is close to replacing the final pass on room audio
either. `stt_text` in `scores.jsonl` is not a usable reference: it was written
at capture time by the recogniser and segmentation of the day, and often
describes different audio than the saved wav.

**End of utterance is not a Smart Turn replacement either.** Same 202 clips,
plus the 172 with 8+ words cut at the middle word boundary and a pause spliced
in (0.5 s and 1.0 s, room-floor noise):

| | end detected | latency p50 / p90 | fires mid-sentence |
|---|---|---|---|
| Smart Turn v3.2 after 380 ms VAD silence | 84% complete (else 2.2 s hold) | 460 ms / 2.2 s | 76% of cuts |
| EOU 120M `<EOU>`, fp32 | 79% within 1 s | 692 / 1091 ms | 50% of pauses |
| EOU 120M `<EOU>`, int8 | 68% within 1 s | 853 / 1165 ms | 40% of pauses |

Both fire at most mid-sentence cuts of *read* speech, whose prosody at a
phrase boundary sounds final; this set ranks them, it does not calibrate
either. The `<EOU>` token is later than Smart Turn's path at the median and
misses one clip in five. It could be a second opinion; it is not a better
first one.

Three things the bake-off found in the streaming path, fixed whatever model is
configured:

- **The first ~0.3 s of a stream is lost**, and the partials stream only
  opens once the VAD has heard speech, so every caption dropped its first
  word ("what is the weather" came out "the weather"; the EOU model then never
  called the remainder a finished question). `HearingPipeline` keeps the last
  `STREAM_PREROLL_S` (0.5 s) and hands it to a new stream with its first frame.
- **sherpa does not reset the prediction network after `<EOU>`**, and the EOU
  model then emits nothing for the rest of the stream: one 45-word clip came
  out "happy", and fp32 read 8.09% WER on 60 clips before the fix, 3.43% on
  202 after. The recogniser now commits the text at each `<EOU>` and resets
  the stream, as NeMo's own EOU loop does; `endpointed(stream)` stays true
  until `reset`.
- The only sherpa export of the EOU model
  (`huggingface.co/adityakalro/sherpa-onnx-parakeet-eou-120m`, fp32) ships a
  wrong `tokens.txt`: it lists `<eou> 1026` and `<blk> 1027`, but the joiner
  has 1027 outputs, so blank is 1026 and sherpa refuses to load it
  (`<blk> is not the last token`). Keep the first 1026 lines and append
  `<blk> 1026`. int8 is `onnxruntime.quantization.quantize_dynamic(…,
  QuantType.QUInt8)` per file, which needs the `onnx` package and so is done
  outside the lloyd venv.

Not measured: Kyutai stt-1b (CUDA only) and any GPU slice — every candidate
above has a CPU sherpa or SDK runtime, and none was close enough on WER for a
GPU run to change the answer. Moonshine needs `moonshine-voice` (its own
`libmoonshine.so`), which the lloyd venv does not have, so it could not ship
without a new dependency even had it won.

If captions land before a better model does, the EOU 120M in fp32 is the one
to configure (`model_dir: agent-services/models/parakeet-realtime-eou-120m`,
`precision: fp32`): it is the only candidate whose words appear while they are
still being said, and the committed transcript stays Parakeet TDT's. That is a
proposal for when something consumes partials, not a change made here.

### The gate

`RoomBridge._handle_utterance_event` decides what a closed utterance means.
The wake decision arrives *with* the utterance (`ev.wake`, the detection that
fell inside its span) — the inversion at the heart of the rework, since the
old gate had to ask openWakeWord here, after the VAD had already mangled the
audio.

1. Not woke, not in the window or the conversation: try the transcript path
   (above). If it does not wake, drop — logged with the VAD probability, the
   utterance's wake peak and the transcript.
2. **The turn verdict, Parakeet and the speaker embedding at once**
   (2026-09-24). They take the same audio and used to run one after another;
   now `asyncio.gather` runs them in threads and the gate joins them. With
   turn-1-mini the verdict is already on the event (the pipeline streamed
   it), so nothing runs for it here; Smart Turn is run in a thread. A held
   turn costs one wasted transcription (~60 ms CPU), and that transcript is
   also what tells a barge-in held mid-sentence from a cough. The verdict is
   skipped for a transcript wake, whose audio is already transcribed.
3. Unfinished: hold, and glue it to what comes next — or, with a streaming
   detector, release it as soon as the score crosses while the speaker is
   quiet (`hold_released`). A hold whose deadline
   passes while the speaker is still mid-utterance is not released — that cut
   them off (9–15 of the cutoffs `vad_eval.py gate` counted); it waits for the
   utterance to close, within `hold_max_seconds`.
4. **Lloyd's own voice**: a segment whose voiceprint is the
   `own_voice_profile` while he is speaking or within 2 s of stopping is his
   echo — dropped.
5. Woke: set the anchor, open the window **and a conversation**, publish.
6. **Managing the conversation**: a stop word while he talks (or while a
   spoken turn is still running tools) stops him and cancels that turn; a
   closer ("that's all", "never mind", "thanks, Lloyd") ends the
   conversation; a **backchannel** ("yeah", "mm", "okay", "yeah, that's
   great", "good, Lloyd, thank you") is not a turn — unless his last
   sentence was a question, when "yeah" is the answer. The check drops
   fillers and his name first ("that's", "really", "lloyd"), matches
   vocabulary phrases rather than words ("good thank you"), and never
   takes a question ("Is that right?") for one.
7. Continuation (not woke): the locked LiveKit identity, and — only when the
   wake-word utterance matched an *enrolled* profile — the voiceprint anchor.
   Past the short follow-up window (inside the conversation), also an enrolled
   speaker once anyone is enrolled, and the **addressee judge**.
8. Woke: strip the wake phrase; a bare wake opens the window and injects
   nothing; a short unmatched transcript on an acoustic wake is a misheard bare
   wake; a long one is injected as-is, since the acoustic model is the
   authority on whether the word was said.
9. Barge-in is on and Lloyd was speaking, **or a spoken turn is still
   running** (silently, in a tool call): a real interruption — stop him,
   record what was heard (if anything was), cancel the running spoken turn,
   then inject. Never a typed turn (below).

`WakeState` holds two windows now. The follow-up window is as before: a wake
opens `continuation_seconds` (6 s) for the locked participant, every
pass-through extends it, a finished reply reopens it — and a reply that ends in
a question holds it `question_window_s` (20 s). Around it sits the
conversation (below). `tests/test_voice_gate.py` drives the whole gate with a
scripted recogniser; `tests/test_voice_duplex.py` the conversation, barge-in
and backchannel rules.

### Conversation mode: the wake word opens, it does not gate

On 2026-09-24 one evening's session dropped 26 utterances as "not addressed",
and every one was 'Yeah.', 'Okay.', 'Mm.', 'Thank you.' or an echo fragment —
Alan reacting to a long answer being read aloud — while the one 'Yeah.' that
landed inside the 6 s window was injected and answered with 59 seconds of
speech. The window was both too short and too literal.

`livekit.conversation` (on): the wake word, a push-to-talk `wake` message or a
**typed message with the room open** opens a conversation that stays open
`idle_close_s` (90 s) after the last exchange, and closes on a closer, on the
speaker leaving the room, or on silence. Inside it:

- **the follow-up window is today's behaviour**, unchanged: no wake word, no
  judge;
- **past it**, an utterance reaches the model only if djev judges it addressed
  (`voice/addressee.py`: one frozen `noul` question over the utterance, Lloyd's
  last sentence, how long ago he said it, who is talking, whether the name is
  mentioned), and — once anyone is enrolled — it came from an enrolled
  speaker. Every shipped assistant that drops the wake word gates on
  directedness, not on a timer (Alexa's follow-up mode declines when unsure;
  Echo Show fuses gaze with audio). No open device-directed-speech classifier
  exists, so djev is it.

`addressee: enforce` at `addressee_threshold` 0.7, graded on 46 labelled cases
(`scripts/voice/addressee_eval.py` — follow-ups, answers and new requests with
no name, against speech to family, phone calls, TV, self-talk, mentions and
backchannels):

| threshold | addressed accepted | non-addressed accepted | precision | recall |
|---|---|---|---|---|
| 0.5 | 22 / 24 | 1 / 22 | 0.957 | 0.917 |
| **0.7** | **22 / 24** | **0 / 22** | **1.000** | **0.917** |
| 0.9 | 21 / 24 | 0 / 22 | 1.000 | 0.875 |

The one false accept at 0.5 was "Sorry, I was talking to my computer. What did
you say?". Every backchannel scored under 0.1. The misses ("Why so slow?",
"Try again in a minute.") land in the follow-up window in practice. djev
answered in **~630 ms p50** — not the ~40 ms `djev.md` quotes for short
states — which is paid only past the follow-up window. A djev that does not
answer is a drop there, which is exactly what the gate did before the mode
existed: an outage costs what the mode added and nothing it did not. Inside
the follow-up window the judge runs in **shadow** (logged beside the gate's
decision, `addressee shadow: p=…`), which is the data for revisiting the
threshold. `shadow` mode makes the whole judge advisory; `off` never asks.

The pill says so: the worker's `wake_state` carries `mode: "conversation"` and
`conversation_elapsed_s`, and `voiceIndicator` has a `conversation` state —
"In conversation · 1:12", or "Talking" when compact.

### Barge-in: full duplex

Barge-in was off, and the browser muted the mic while Lloyd spoke, on the
premise that there was no trustworthy echo cancellation. For this topology the
premise was wrong: Lloyd's voice reaches the browser as a LiveKit **remote
WebRTC track** played through an `<audio>` element — the playback path Chrome's
AEC3 takes as its echo reference (Web Audio output is the unreliable one) —
and `echoCancellation: true` is the capture default. Alan's desk output is
open-ear earbuds besides. So `barge_in.enabled` is on and half-duplex is a
per-device setting, off by default. What is left is guarded the way LiveKit
Agents and Unmute guard it:

- **sustained speech, not an edge**: `_on_speech_start` schedules a check
  `min_duration_s` (0.5 s) later and pauses only if the segmenter is still in
  speech — a cough is an edge;
- **a warm-up**: nothing in the first `warmup_s` (3 s) of each reply's audio,
  while AEC converges on it; and a 300 ms **pre-roll chime** on Lloyd's track
  when someone joins (`preroll_ms`), so the canceller has heard the track
  before the first reply;
- **pause, then decide** (LiveKit's false-interruption handling):
  `TTSStreamer.pause()` takes back every frame queued but not yet played and
  clears the source; the utterance that follows decides. An empty transcript,
  echo of his own voice, a different voice (anchor mismatch, not enrolled), or
  no words within `false_interruption_timeout_s` (2 s) of the speaker going
  quiet (the pipeline's new `silence` event) → `resume()`, which replays the taken-back
  frames first, so nothing is lost. (Until 2026-11-09 that sentence was not
  true: the replay went through the same paused-check as new audio, found the
  streamer still marked paused, and stashed the frames again — a false
  interruption lost the rest of the clause. The replay now bypasses the check,
  C1.) Words → `_commit_barge_in`. **Any words from the person he is talking
  with stop him, as "stop" does, also when they are not a turn** — a
  backchannel, a bare "Lloyd", speech judged not addressed, the name mentioned
  mid-sentence (`_barge_heard_words`, `barge_in.stop_on_words`, on since
  2026-11-09): resuming after being understood read as Lloyd ignoring the
  interruption;
- **his own voice rejected** by voiceprint (step 4 of the gate): enrol it with
  `scripts/voice/enroll_own_voice.py`, which renders eight sentences in the
  production voice and stores their mean as `lloyd-voice` (held-out renders
  score 0.80–0.90 against the 0.40 profile threshold; the highest room
  utterance scores 0.25 against it).

**The acoustic stop word** (`acoustic_wake.stop`, `lloyd_stop.onnx`, see
"Retraining the wake word") is the fast path: fed every frame beside the
wake word, armed only while Lloyd is speaking (`_sync_stop_arming`), it fires
inside "stop talking" / "Lloyd, stop" / "hold on" before the VAD has closed
anything, and `_on_stop_word` stops him and cancels the turn being spoken —
for the person he is talking with only. A bare "stop." is too short for it;
the transcript's stop words catch that one a beat later.

A real interruption stops the audio and records `heard` — the clauses whose
playout had finished **by the moment the reply paused**, not by the moment the
interruption is committed up to 2 s later (C3: asking at commit time told the
model the listener had heard words that never played), with the clause in
flight counted as unheard. When the interruption *is* the next request — the
common case — that note and the cancel ride the request itself: the inject's
`supersede` field (`app/routers/voice.py::_supersede_spoken_turn`) records the
note before the new turn reads it and cancels the running turn only if it is a
spoken one (`voice_tap.is_voice_turn`). Before 2026-11-09 the worker did a
`GET /queue` and two POSTs first, awaited, and on 2026-10-17 that put 0.9 s
between the words and the inject. A stop word, a closer, or words while held
still go through `_commit_barge_in`, which POSTs `/api/voice/interrupted` and
a **named** cancel (`{"turn_id": …}`): the backend no-ops a cancel for a turn
that is no longer running (C7 — a typed turn could start between the GET and
the POST and be the one stopped), and the worker never names a typed turn
(C8). The next turn, spoken or
typed, carries "The listener interrupted your previous spoken reply. They heard
only this much of it: …" in its prompt tail (`app/voice_tap.py`) — LiveKit
Agents truncates its chat context at the playout position; the transcript here
keeps the whole reply and the model is told which part was said.

**A new request supersedes the running spoken turn, speaking or silent
(2026-10-12).** Barge-in used to exist only while audio played: both triggers
checked `tts.is_speaking`. But most of a long spoken turn is silence — the
tool phase — and the session queue is strictly serial, with a user turn
preempting only a running *ambient* one (`sessions_io.enqueue_turn`). So a
request made during that silence queued behind the turn it superseded. The
morning it was noticed: "Yeah, that's great." over Lloyd was taken for a
request (the vocabulary lacked "great"), cut him off and became a turn; the
heard-note tail told that turn only what had been heard, so the model
finished the interrupted answer — 629 characters, 10 s of speech nobody asked
for; and "give me a full systems check", said 2 s later while that turn ran a
Bash call, waited 14.8 s behind it with "Still finishing the last thing."
Three fixes, one per cause:

- the inject site treats a new request as an interruption when a spoken turn
  is running (`_active_turn`), not only when audio plays; with nothing
  playing there is no heard note to send, just the cancel. `_cancel_turn`
  cancels the session's running turn when it is the one being spoken **or
  any turn this room injected from speech** (`_is_spoken_turn`:
  `_streamed_turns` minus `_tap_turns`) — the worker's `_active_turn` can lag
  the backend's current turn by one. **Never a typed turn**: someone
  mid-investigation in the chat is not interrupted by a word in the room;
  that request queues and says so. Since 2026-11-09 the cancel rides the
  inject (`supersede`, above) rather than preceding it; before that it was a
  `gather` of the cancel and the heard-note POST, and before *that* the cancel
  waited behind the note and reached the backend 1.7 s after the words. The
  harness races the model stream and every tool call against the event — and
  since 2026-11-09 so does Inner Voice's terminal review
  (`observer._judge_unless_cancelled`), which used to await its LLM judgment
  and only then look at the cancel: on 2026-10-31 a cancelled spoken turn
  stayed the running turn 6.6 s.
- **spoken turns still queued are superseded too** (2026-11-09). That same
  evening "Yeah, he found it." queued behind the turn being cancelled, ran its
  whole answer when it got the slot, and "so anyways…" — said 4 s later —
  waited 12.6 s behind it. The inject now drops every queued spoken turn
  (`sessions_io.drop_pending_user_turns`; queued typed turns are left alone),
  tells its reader `superseded` (the worker ends that reply quietly), and
  prepends its words to the new request, so nothing said is lost and the
  model answers the whole thing once.
- the backchannel vocabulary carries "great", "good", "perfect", "sounds
  good", "makes sense" and their kin, split the same way as before — a word
  that answers a question is in `ANSWERING_BACKCHANNELS`, one that never does
  in `PURE_BACKCHANNELS` — and the classifier drops fillers and the name,
  matches phrases, and refuses a question.
- the interruption note (`voice_tap.record_interruption`) says what to do, not
  only what was heard: answer what they just said, do not resume, repeat or
  finish the interrupted reply unless asked.

`/api/voice/inject` also stops counting a running turn whose cancel is
already requested as something to wait behind (`get_queue_state` reports
`cancelling`): the worker just cancelled it for this very request, and
"still finishing the last thing" would describe nothing. Inner Voice can
extend a spoken turn past its spoken answer (two observer injections on the
09:04 turn kept it running 10 s after Lloyd had stopped talking); that is
the observer's business, and since its terminal review stops waiting on a
cancel (above) it costs the listener nothing.

**A stop that is also a closer** ("Stop, that's all.") stops the reply *and*
closes the conversation (C5): `is_stopper`/`is_closer` accept a compound of
control phrases, and closing clears the locked speaker and the anchor, so the
next person is not held to the last one's voice. **Only a spoken turn's end
extends the window** (C6): the end of an ambient reply or a poll-spoken one no
longer reopens a conversation nobody was having, and `_last_agent_text` (what
the own-voice and echo checks compare against) is set when a clause is heard,
not when it is queued. **Lloyd's own voice is dropped before the hold
decision** (C9): an own-voice segment is never prepended to a held one.

Not yet measured: speakers instead of earbuds. If AEC3 leaks with the HDMI
monitor speakers, the second stage is server-side AEC3 (`pywebrtc-audio`)
fed the TTS frames as far-end; until then a device that leaks gets
half-duplex from Settings.

Note that a code default and the config still disagree in one place, and
config.yaml wins: `WakeState.continuation_seconds` defaults to 12.0 against the
configured 6.0. (`RoomBridge.anchor_threshold` used to be the second — 0.65
against a configured 0.4, in the Resemblyzer days — but `22d873a6` moved the
default to 0.25, which is what config.yaml now says, so the two agree.)

### Who is speaking: profiles and enrollment

`agent-services/speaker_id.py` embeds an utterance into a unit-norm vector —
cosine is a dot product — and does two different jobs with one encoder:

- **Enrolled recognition.** Profiles in `livekit.voiceprint.profiles_dir`
  (`~/lloyd-data/voice_profiles`). `identify()` returns the best profile above
  `profile_threshold` (0.40) or `unknown_label`. That name becomes the
  `[Alan]: …` prefix on the injected turn.
- **Anchor matching** for the continuation window above, against
  `anchor_threshold` (0.25) — a deliberately looser bar, because it is
  answering "same voice as ten seconds ago", not "who is this".

**The encoder is CAM++ since 2026-09-24** (`livekit.voiceprint.backend:
campplus`; `resemblyzer` is the other value). 3D-Speaker's
`speech_campplus_sv_en_voxceleb_16k`, the 28 MB ONNX export sherpa-onnx
publishes, run through onnxruntime on CPU with a numpy Kaldi fbank in front —
no new dependency. `eval/speaker_embed_eval.py` measured it against the old
Resemblyzer GE2E and ReDimNet-B2 (torch, scratch venv) on 1–4 s clips, the
lengths the worker embeds:

| | Resemblyzer | CAM++ | ReDimNet-B2 |
|---|---|---|---|
| clip-to-clip EER, LibriSpeech test-clean (40 spk × 10 crops) | 9.7% | **4.7%** | 4.5% |
| … when the shorter clip is 1 s / 2 s / 4 s | 13.0 / 4.5 / 0.3% | 6.3 / 1.2 / 0.05% | 6.3 / 1.3 / 0% |
| profile (mean of 3 clips) vs clip EER | 4.3% | 2.5% | 1.8% |
| same / different speaker cosine, p5–p95 | 0.57–0.86 / 0.37–0.64 | 0.27–0.76 / −0.07–0.26 | 0.25–0.75 / −0.10–0.23 |
| own voice: Lloyd clone p5 − room p95 (clean / through-the-room) | +0.07 / +0.07 | **+0.31 / +0.18** | +0.17 / +0.06 |
| room corpus pairwise cosine, p5 / p50 / p95 | 0.34 / 0.52 / 0.74 | −0.02 / 0.16 / 0.50 | −0.05 / 0.11 / 0.39 |
| embed, median ms at 1 s / 4 s (2 threads, busy box) | 16 / 39 | 21 / 62 | 26 / 73 |
| runs in the lloyd venv | yes | yes (onnxruntime) | no (torch + torchaudio) |

The plan's 0.65% / 0.57% are VoxCeleb1-O on whole utterances; short
cross-domain crops cost every model the same factor. ReDimNet-B2 is a hair
ahead on LibriSpeech and behind on own-voice separation, and would need an
ONNX export of its torchaudio front end, so CAM++ ships.

- **Own-voice rejection** (Phase 2): 12 renders of `clone:dave_cullen` from the
  live TTS server, a profile from the mean of 5, scored against 21 held-out
  1–4 s windows and the 194 room utterances ≥ 1 s. With CAM++ any threshold in
  0.26–0.44 rejects all 21 clean windows and keeps every room utterance
  (0.26–0.36 for band-limited copies at 15 dB SNR); ~0.30 is the middle of
  both. Resemblyzer's best single threshold rejected 95.2% and kept 95.4%.
  Enrol from several renders: the 5-render mean scores held-out windows at a
  median 0.75, a single render at 0.54.
  The highest room utterances against the clone are "Laughter", "Okay. Okay."
  and "What's the good word?" at 0.24–0.25 — nothing in that corpus is Lloyd.
  21 windows from 7 renders is thin; re-measure through the room before
  trusting the margin on a loudspeaker.
- **The room corpus** (`~/lloyd-data/ww_diag`, 500 clips, mostly Alan plus TV) is
  unlabelled, so it measures spread, not accuracy. CAM++ spreads it over
  −0.02–0.50 where Resemblyzer crowded it into 0.34–0.74 — which is why
  Resemblyzer's 0.4 anchor threshold let 89% of different-speaker LibriSpeech
  pairs through.
- **The published export is patched as it loads.** Its 52 `AveragePool`
  nodes carry `count_include_pad=1`, so the partial 100-frame segment at the
  end of every utterance is divided by 100 where PyTorch divides by what is
  there, and the embedding collapses each time an utterance crosses a 2 s
  boundary: 38% EER as published, the same through sherpa-onnx's own
  `SpeakerEmbeddingExtractor`. `_patch_count_include_pad` flips the attribute
  in the model bytes; the file on disk stays the published one, so the fetch
  script's size check holds. WeSpeaker's CAM++_LM export has the same
  collapse by another route and was not pursued.
- **Profiles are tagged by backend**: `<name>.<backend>.npy`. Another
  backend's profile is ignored and logged, never compared (512-d vs 256-d, and
  cosines across models mean nothing); an untagged `<name>.npy` is a legacy
  Resemblyzer profile. Deleting a name removes every backend's copy. A backend
  switch therefore means re-enrolling, and moving both thresholds —
  Resemblyzer's were 0.75 / 0.4, config.yaml has the measurement.
- **Resemblyzer loads through `speaker_id.import_webrtcvad()`** (#1926).
  `webrtcvad` 2.0.10 — the last release, and the distribution name Resemblyzer
  0.1.4 requires — opens with `import pkg_resources`, which setuptools 83
  removed, and `resemblyzer/audio.py` imports it at module level; without the
  helper the backend (and `tts_bakeoff.py`'s similarity score) dies with
  `No module named 'pkg_resources'`. The helper lends that one import a
  stand-in with the single function it calls (`get_distribution(...).version`,
  answered from `importlib.metadata`) and removes it again. The
  `webrtcvad-wheels` fork imports cleanly on its own but does not provide the
  `webrtcvad` name, so pinning it instead leaves `uv pip check` failing with
  `resemblyzer requires webrtcvad>=2.0.10, but it's not installed` — measured
  2026-10-01, and why the pin did not move. Measured in a clone of the venv on
  torch 2.13.0 / setuptools 83.0.0: the encoder loads and the four fixture
  clips embed at cosine 1.000000 to their torch 2.11 vectors.
- `enroll_reference(name, clips)` stores the renormalised mean of several
  clips — how Phase 2 enrols the clone as `lloyd-voice` — and `embed_many`
  embeds a list; `enroll` is the one-clip case.

One `SpeakerIdentifier` is shared across every room, so the encoder loads
once — at worker startup since 2026-09-17. Lazy, it cost 0.8 s on the first
wake of every worker lifetime, in the path between transcript and inject.

Its contract is **int16** at any rate (it resamples to 16 kHz itself). The
hearing pipeline produces float32 in [-1, 1], so `_embed_async` converts first;
under Resemblyzer a float passed straight through was a 90 dB attenuation ahead
of its silence trimming — invisible while no profile is enrolled, wrong the day
one is (`test_the_speaker_encoder_is_handed_int16`).

Enrollment is a UI action, not a script: **Settings → Voice profiles** records
a clip in the browser and POSTs it to `/api/voice/speakers/enroll`
(multipart, 16-bit PCM wav, ≥ 1 s, downmixed to mono server-side).
`GET /api/voice/speakers` lists and `DELETE /api/voice/speakers/{name}` removes.
The backend builds its own `SpeakerIdentifier` against the same config keys and
the same directory — it does not talk to the worker — so a new profile is a
file the worker picks up on `reload()`.

`profiles_dir` held nothing until 2026-09-24, when `scripts/voice/enroll_own_voice.py`
put Lloyd's own voice there as `lloyd-voice.campplus.npy`; as of 2026-11-24 that
clone is all it holds — no *person*. `_enrolled_speakers()` discards
`own_voice_profile` from the name set, so the behaviour is what an empty
directory used to give: every wake-word utterance is an unknown speaker, no name
prefix goes on the injected turn, and continuation is gated on LiveKit identity
alone. That is the intended degradation, not a fault. (Room speech never scores
near the clone anyway — 0.24–0.25 against a 0.55 threshold — so the clone changes
the echo check, not the identification.)

### The wake-miss capture rig

`WakeMissCapture` keeps a rolling raw-audio ring per room plus recent score
records, and an aiohttp server on `127.0.0.1:8501` exposes `/healthz`,
`/ww_miss` and `/ww_label`. The backend proxies `/api/voice/ww_miss` and
`/api/voice/ww_label` to it. A label is `said_wake_word` (grades the wake
word) and/or `addressed: yes | no | backchannel` (grades the conversation
gate — was it meant for Lloyd, not, or an acknowledgement while he spoke). It is for tuning the threshold against real misses
rather than synthetic audio: say the wake word, have it ignored, and flag it
while the audio is still in the ring.

Utterances are recorded at **16 kHz**, the rate every model in the pipeline
actually saw, so a replay reproduces the decision instead of approximating it
from the room's 48 kHz. `scripts/voice/replay.py run <wav>…` feeds any
recording — a miss dump, an utterance, a test clip — through the full pipeline
and prints each event with its transcript and Smart Turn verdict;
`replay.py compare-wake` is the false-accept comparison quoted above. The
corpus is room audio from the house and is never committed. On by default
(`livekit.acoustic_wake.diag.enabled`); a port it cannot bind disables the rig
and leaves the worker running.

## Speaking

### A spoken turn streams its reply

A voice turn's reply used to be spoken only once it existed in full: the
worker polled `GET /api/messages/<session>` every 500 ms, waited for the
assistant message, sent it to the **secondary** model to be rewritten for
speech (0.5–2 s, on a single-tenant engine every agent turn also queues
behind), and then synthesised the result. Now the first sentence goes to TTS
as soon as the model has written it.

**`/api/voice/inject` with `stream: true` returns the turn's own event
stream.** A `SessionTurn`'s `events` queue has exactly one reader; for a typed
turn it is `/api/message/stream`, and for a spoken turn there was none — the
events piled up unread while the worker polled. The caller that enqueued the
turn now owns that reader: a `voice_turn` frame with the turn id, then the same
`text_delta` / `tool_start` / `done` frames the chat gets. Without `stream` the
endpoint answers the JSON it always did, so an old worker keeps working
against a new backend and the reverse falls back to the poller.

**The rewrite moved to the source.** A reply that has not been written yet
cannot be rewritten, so the model is told it is being heard:
`VOICE_TURN_REMINDER` — plain spoken sentences, no markdown, lists, code,
URLs, paths or hashes; lead with the answer; put anything long after a line
of `---` and say it is in the chat. It is prepended to `prefetched_text` — the
user message the *model* sees — never to the text the chat shows, which stays
exactly what was said. That puts it in the prompt's tail, like the 20-turn
memory nudge, so the cached prefix is untouched, and it is recorded as that
turn's subliminal context like every other injection. `voice_turn.reminder`
switches it off.

**Thinking is off for spoken turns** (`voice_turn.thinking: off` →
`chat_template_kwargs.enable_thinking: false` via `RunOptions.extra_body`; the
Qwen template applies it to the generation prompt only, so the history and
the cached prefix are unchanged). Measured on the live primary with the real
77 k-character system prompt and the reminder, five conversational questions:

| thinking | median to first spoken word | max |
|---|---|---|
| on | 2.00 s | 2.67 s |
| off | **0.47 s** | 2.19 s |

The answers were equivalent. Thinking earns its keep on multi-step tool work;
if a spoken request that needs that goes wrong, `thinking: "on"` is the lever.
Typed turns are never affected.

### From deltas to clauses

`voice/speakable.py::ClauseStream` works on text that arrives a few characters
at a time, which is what makes it more than a regex:

- **Where to cut.** A clause goes to TTS as soon as it ends — a sentence end
  (abbreviations and decimals excepted) or a line break. The *first* clause may
  also be cut at a comma once it is `first_clause_chars` (20) long and the
  comma at least half that far in — stream2sentence's rule; it was 45 —
  because it is the one the listener is waiting on. Later clauses shorter than 24 characters are held
  and joined to the next; a string of three-word syntheses sounds like a list
  being read. Nothing is cut above 240 without a boundary.
- **What not to say.** Block constructs are classified at the start of a line
  and a partial line that *could* be one (a fence, a divider, a table row, a
  list marker) waits for its next character: fenced code is skipped whole,
  table rows dropped, headings and list markers stripped, and everything after
  a `---` line is the written part of the reply. Inline markdown is unwrapped,
  URLs removed. A partial line keeps its trailing space — the first cut
  stripped it and sent "Thebuild" to TTS.

### The worker's side

`RoomBridge._speak_voice_turn` runs one task per spoken turn, for the whole
turn (minutes, with tools), so the utterance handler returns at once and the
next thing the user says is still heard.

- **`voice_turn` registers the turn id before any text exists**, into
  `_streamed_turns`. Assistant rows now carry `turn_id`
  (`app/transcript_entries.py`, both writers), and the session poller — which
  still covers typed and ambient turns, rewrite included, though since
  2026-09-20's `secondary_enabled: false` that `/api/voice/summarize` call is
  **skipped while the secondary is absent** (#3038, #1445's ruling B): the route
  answers `used_summary: false` carrying a deterministic cleanup of the text,
  rather than paying the primary (the engine this rework moved off, and the one
  that just wrote that text) to rewrite its own answer — see #1445 — skips any
  row a streamed turn wrote. Registered first,
  the stream cannot race the poller for its own reply.
- **Text before a tool call is said before the tool runs** ("Let me check the
  calendar."): `tool_start` flushes the clause stream.
- **A filler covers silence, never an answer**: once per turn, after
  `filler.after_seconds` (2.5 s) of nothing, or at a tool call before any
  words. The end-to-end run's first, cold turn said "One moment." before
  "42"; with the prewarm it did not need to. The clock starts when the worker
  sends the question, not when the stream opens: the backend runs its context
  prefetch (a 300 ms budget, overrun on 2026-09-18) before it answers, and a
  clock started at the headers put "One moment." about four seconds into the
  silence it exists to fill. Each filler logs its cause and offset
  (`filler 'One moment.' at 2.50s (timer)` / `(tool)`).
- **A runaway reply is capped** at `max_spoken_chars` (1500) with "The rest is
  in the chat.", and skipped code gets "I've put the code in the chat."
- **An interrupt stops it**: `TTSStreamer.generation` is bumped by
  `interrupt()`, clauses queued before it are dropped, and the stream stops
  being spoken (the browser's button also cancels the turn server-side).
- **A backend without streaming** answers JSON; the worker leaves the turn to
  the poller.
- **Failures are spoken** (C11, 2026-11-09). The listener has no screen: an
  `error` frame, an inject that fails, or a stream that drops says
  `voice_turn.error_phrase` / `lost_phrase` instead of going silent; a reply
  that started and then hears nothing for `stall_after_seconds` (30) outside a
  tool call says `stall_phrase` and lets the turn go (it runs on into the
  chat). The read is bounded: the backend sends `: keepalive` every 15 s
  (`VOICE_STREAM_KEEPALIVE_S`) while a turn is quiet, and the worker gives up
  after 45 s with no line — it was `read=None`, which waited forever on a dead
  backend.
- **A TTS failure is not heard** (C4). A clause is logged as heard only when
  frames were pushed; the primary TTS gets `first_byte_timeout_s` (3 s) and a
  `chunk_gap_timeout_s` (5 s) between chunks, and a clause that produced no
  frames is retried once on `livekit.tts.fallback_url` when that key is set. It
  is empty in the current config: its only target, the vendored `:8090` server,
  was retired on 2026-11-10. Such a clause therefore fails directly to "not
  heard"; if a fallback is configured again, the same retry runs.
  Before, a hung `:8093` request held the whole reply for the 30 s read
  timeout and was then recorded as said.
- **A tool turn says what it is doing** (2026-09-24). The turn that prompted
  this said "One moment." at 2.5 s and then nothing for 44 s across twenty tool
  calls. `ReplySpeaker` now speaks, whenever nothing has been heard for
  `progress.every_seconds` (8 s) during tool work, the model's own caption for
  the latest tool (`voice/conversation.py::caption_to_speech`: "Checking
  supervisor status" → "Checking supervisor status now."; paths, hashes and
  snake_case identifiers come out, and a caption that no longer stands as a
  phrase gives way to a generic line). Contextual fillers raise rapport as well
  as perceived speed, generic ones only speed (ACM TAP 2026), so the caption
  goes first. Between them a quiet two-tone **thinking sound**
  (`voice/thinking.py`, RMS ~0.008 — under the browser's half-duplex
  threshold) plays on the track, LiveKit's `BackgroundAudioPlayer` pattern.
  `VOICE_TURN_REMINDER` also asks the model to say what it is about to do
  before tool work and to add a brief update now and then.
- **A turn stuck behind another says so.** The session queue is serial, so a
  spoken turn enqueued while a typed turn investigates waits; the
  `voice_turn` frame now carries `queued_behind`, and if the turn has not
  started (`session` frame) within 1.5 s it says "Still finishing the last
  thing." instead of a filler and silence.
- **Typed turns are spoken the same way** (`voice_turn.typed_turns: stream`).
  `_emit` hands a copy of every turn event to any **session tap**
  (`app/voice_tap.py`), and the worker holds one open per room
  (`GET /api/voice/listen`): a typed turn's `session` frame starts a
  `ReplySpeaker` with no fillers, and a typed message with the room open opens
  a conversation. The model is told in the prompt tail
  (`VOICE_ROOM_REMINDER`: open with a short spoken answer, formatting after
  `---`) so the chat answer keeps its formatting. Spoken turns never reach a
  tap (`mark_voice_turn`), so a reply is never said twice; the poller is now
  only the fallback for a backend without the tap. `summary` restores the old
  poll-and-rewrite path.
- **Every turn logs where its time went** — one `[latency]` line
  (`voice/timeline.py`), pipecat's `LatencyBreakdown` in Lloyd's seams:
  `speech_end` (VAD close minus its closing silence — for a held utterance,
  the end of the speech that was held, carried through `_release_held`) →
  `vad_close` → `turn_verdict` / `asr_done` / `embed_done` → `inject_sent` →
  `voice_turn` → `first_delta` → `first_clause` → `first_answer_byte` →
  `first_answer_pushed` → `first_answer_played` (push time plus audio already
  queued, from the streamer's audio clock), with `eos→answer` the total and
  `max_gap` the longest silence between audio the turn spoke. **The answer's
  marks are written only by the answer** (2026-11-09): a filler, a queued
  notice or a progress line is an *aside* and writes only the first-sound
  marks (`first_tts_byte`/`first_pushed`/`first_played`, row field `sound`,
  total `eos_to_audio`). Before, the filler wrote the answer's marks, so
  `eos→audio` measured the filler — 19 of the first 28 production rows had a
  negative `first_tts_byte` and a headline number that was the 2.5 s filler
  timer, not Lloyd. `scripts/voice/e2e_voice.py` prints them, and
  since `01c6f1f4` every *spoken* turn also writes one row to
  `<data root>/voice/turns.jsonl` (`app/voice_turns.py`), which
  `scripts/maintenance/voice_turn_trend.py` folds into a nightly stage p50/p90 —
  that file, not a log grep, is the witness for a latency claim about production.
  Rows are **schema 2** since 2026-11-09 (`SCHEMA_VERSION`): label `voice` (v1
  rows from the inject path were labelled by the speaker class and read as
  typed in the trend), the answer and sound stages above, `eos_to_answer`,
  `held_s` / `held_audio_s` (time the turn detector held the utterance, and
  how much audio it held), `asides`, and `engine` — the backend's facts for
  the first model request (`prompt_tokens`, `cached_tokens`, `ttft_ms`,
  `request_ms`, `queue_wait_s`, from a `turn_stats` frame), its `setup_ms`,
  and the session's last prewarm (`trigger`, `result`, `age_s`,
  `prefill_s`). The trend tool reads both versions and keeps v1 rows in their
  own `(v1)` population, since their totals measured something else.

### Prewarm: the prefill happens before the words arrive

A spoken turn's prefix is the session's system prompt, tools and history, and
after a break it is usually no longer in the engine's cache — the worker pool
runs 100–200 k-token turns around the clock. Through a real room
(2026-09-17), a cold session's first answer token came 4.16 s after inject and
the warm turn after it 0.45 s. The backend's `/api/voice/prewarm` runs one
completion of **one token** over the exact prefix the turn will send
(`_voice_turn_setup` builds both — one definition, so they cannot drift — with
the same history loader); skipped for a session over its compaction
threshold, whose turn will summarize (and whose prewarm would otherwise spend
a summarization call on what might be a false wake — it loads with
`mode_override="truncate"`, which never calls a model). `voice_turn.prewarm`
switches all of it off.

**Three triggers, all from the worker** (`PREWARM_TRIGGERS`, carried as the
request's `reason`). The wake word firing mid-sentence, ~3 s before the
utterance is injected, was the only one until 2026-10-12, and that morning's
session showed why it is not enough:

| Measured 2026-10-12, session `20261011_125039_iveef0` | |
|---|---|
| prompt the prewarm prefills | 88,304 tokens (60 k chars of system prompt, ~29 k tokens of tool schemas, 12 k of history) |
| prewarm on the 09:04 wake | 7.64 s — the inject came 4 s after the wake, so the turn paid the rest |
| prewarm after a backend restart, under worker load | 15.63 s |
| model first token with the prefix warm | 1.1 s (`[TIMING]` in `server.err`) |
| `first_delta` on turns with no tools, same session | 1.1 s to 4.6 s, depending on what the pool had evicted |

Follow-ups inside the conversation — most turns — fire no wake word and got
no prewarm at all. So now, beside the wake:

- **speech onset** (`speech`): the first VAD edge of the locked speaker inside
  the follow-up window or the conversation, from `_on_speech_start`, spaced
  `_PREWARM_POST_MIN_S` (2 s) apart in the worker because an edge comes
  several times a sentence;
- **keep-warm** (`keep-warm`, `voice_turn.keep_warm`): `_keep_warm_loop`
  touches the prefix every `every_seconds` (15) while someone is in the room
  with the conversation or follow-up window open and no spoken turn of this
  room is running (its own prefill keeps the prefix warm, and the history
  will differ once it lands) — `_keep_warm_due` is the whole rule. On a cache
  hit the touch costs the engine tens of milliseconds; on a miss it pays the
  prefill in advance instead of in front of the listener. The keep-warm waits
  `every_seconds` since this room's last prewarm of any kind.

The backend admits or refuses every trigger in `_prewarm_refusal`, answered
in the JSON and never raised: the switch; a prefill already in flight for the
session (`_PREWARM_INFLIGHT`, never two over one prefix); a turn running or
queued on the session (`busy` — it is prefilling the same prefix itself);
and the debounce, 20 s for a wake or a speech onset and 5 s for a keep-warm —
**which holds only while the session's history is the one the last prewarm
warmed** (2026-11-09; the fingerprint is the session file's mtime and size).
On the clock alone it refused the speech-onset prewarm of every follow-up
asked within 20 s of the previous answer — the turns a conversation is made
of — although the prefix it had warmed no longer matched once that answer
landed. A speech onset also builds the turn's setup (system prompt, options;
~130 ms warm, measured 2026-11-09) and the inject takes it once, if the
history has not moved since (`_SETUP_CACHE`, 30 s).
The log line is the measurement: `voice prewarm <session> (<trigger>):
prefilled in 0.04s` is a hit, seconds are a prefill the listener would have
waited through. Read it beside `first_delta` in `voice/turns.jsonl` to see
whether the follow-ups got faster.

What this is, in DuplexCascade's terms (arXiv 2603.09180, assessed
2026-10-12): the paper's conversational model has a small context that is
always resident, so its 600 ms micro-turns never pay a prefill. Ours is an
88 k-token agent prompt on an engine shared with the worker pool, and keeping
it resident is the one piece of that design that applies here without a
second model. The rest of the paper — the `listen` token, the backchannel
token, the micro-turn loop — maps onto things already in this tree
(turn-1-mini's threshold, fillers and progress captions) or onto a separate
duplex controller that was judged not worth building yet.

### First token: where the 3–18 s went (2026-11-09)

`first_delta` — inject to the model's first word — was the stage that varied:
p50 about 1 s, but 5–31 s on a quarter of the 28 spoken turns of 2026-10-11..31.
Joined to each turn's first-request stats in its session and to the worker runs
overlapping it, three causes separate:

- **Prefix misses are rare.** The engine's prefix cache works in 3,200-token
  pages (every cached count observed is a multiple), and 24 of 26 turns were
  warm, with 3.5–10 k uncached tokens — the turn's own user message, prefetch
  block and page remainder. Two were cold (68 k → 31.4 s, 84 k → 7.7 s). What a
  miss costs is now on every row (`engine.prompt_tokens`/`cached_tokens`).
  The prewarm's debounce no longer refuses a follow-up whose history moved
  (see "Prewarm").
- **Engine admission is most of the tail.** The slow turns (18.1, 18.5, 31.4,
  6.3, 5.2 s) start while worker sessions — autotriage above all — are
  prefilling 100 k-token prompts cold. Priority 0 orders only the *waiting*
  queue; vLLM's scheduler serves running requests first, so a running long
  prefill takes the whole 4,096-token step budget and a spoken turn's prefill
  waits behind it. `LONG_PREFILL_TOKEN_THRESHOLD` (the launcher's knob for
  `--long-prefill-token-threshold`) caps a long prefill's share of each step
  while another request is eligible. **On since 2026-11-09 at 2048**: an
  8k spoken prompt beside a 100k cold prefill now gets its first token in
  1.62 s instead of 8.13 s (median of four), for about 1.2 s more on a cold
  prefill that shares its steps (`architecture/vllm.md` §5.2).
- **Session queueing**: 3 of 28 turns waited 6–12.6 s behind another turn on
  their own session — never a typed one: the spoken turn before, kept running
  by a cancel that took 6.6 s (Inner Voice's terminal review) or queued itself.
  Both are fixed (see "Barge-in").

What remained on the path before the model was a few hundred milliseconds of
backend work after the inject arrives: the turn's setup (~130 ms warm, now
built at speech onset) and the prefetch (a 300 ms budget, which needs the
transcript and so cannot move earlier). The barge-in round trips that used to
precede the inject (up to 0.9 s) now ride it.

### Clauses play back to back

`TTSStreamer` POSTs each clause to Qwen3-TTS (`stream: true`,
`response_format: pcm`) and pushes 100 ms frames (`FRAME_MS`; the SDK requires
a 10 ms multiple) onto one `lloyd-tts` track per room, serially, so the voice
never overlaps itself. What changed is where a *reply* ends: tail silence, the
playout wait and `on_utterance_end` now happen in `_drain` only when the queue
is empty — and the playout wait gives way the moment another clause arrives.
Waiting for playout between clauses would put a synthesis latency (~250 ms)
of dead air after every sentence, and firing `on_utterance_end` per clause
would re-extend the wake window mid-reply
(`test_clauses_of_one_reply_run_together_and_end_once`).

Before a clause is sent, `speakable.py` decides what not to say (markdown,
URLs, code) and, with `livekit.tts.normalise_text` — **on** in config.yaml,
off as a code default — `agent-services/tts_text.py::for_speech` expands what
the vocoder would otherwise guess at: a small pronunciation lexicon, emails,
phone numbers, ISO dates, ratios, approximate counts and home paths. Every rule
is anchored on something a plain sentence does not contain, so a plain sentence
passes byte-identical. It was switched on from `eval/run_tts_fidelity_eval.py`:
tokens heard 90.9 % vs 81.2 % raw, the control identical at 98.6 %, paths the
one bucket that dipped. `speakable` no longer treats "no" as an abbreviation
(2026-11-09): a clause "No." was held waiting for the "No. 5" that never came.

`close()` cancels the drain and waits at most 2 s for it (C2: a drain cancelled
mid-clause used to swallow its own cancellation as "the utterance was
interrupted" and loop on, so a room's teardown hung).

### The TTS server

**Since 2026-10-09 voice speaks through `agent-tts-omni`: the same
Qwen3-TTS-12Hz-1.7B-Base and the same ICL clone, served by vLLM-Omni on
GPU 3** (`agent-services/bin/start-qwen3-tts-omni.sh`, `.venvs/vllm-omni`:
vllm-omni 0.30.0 with the matching vllm 0.30.0; SETUP.md "vllm-omni"). The
engine is what changed — CUDA graphs on both stages, async codec chunking
with a one-frame first chunk, a shared-memory hand-off from the talker to the
codec decoder — and the measurement is in "TTS serving bake-off 2026-10-09"
below: first byte p50 **0.09 s against 0.26 s**, RTF **0.19 against 0.49**,
speaker similarity equal at 0.91, presence a shade better, WER within noise.
Three things about the switch are easy to get wrong:

- **The clone is an uploaded voice, registered once.** vLLM-Omni keeps
  uploaded voices under `SPEAKER_SAMPLES_DIR` (`~/lloyd-data/tts/speakers`,
  runtime data); `scripts/voice/register_tts_voice.py` posts the profile
  directory's `ref.wav` and `ref_text` and round-trips a sentence. The name is
  `clone:dave_cullen` — the exact string the worker and the guardian already
  send — so the switch changed `livekit.tts.api_url` and nothing else. A
  server booted with an empty speakers dir answers 4xx for the voice until
  the script is run; the profile directory stays the one asset.
- **Streaming must ask for raw bytes.** With `stream: true` alone vLLM-Omni
  answers `text/event-stream` (SSE); the worker and `speak.py` now send
  `stream_format: "audio"`, which the vendored server ignores. The output is
  s16le at 24 kHz on both.
- **The first chunk must fill a LiveKit frame.** Upstream's deploy config
  emits one codec frame (~83 ms of audio) first and then a full 25-frame
  (~2 s) window: measured through the worker, a first byte at 88 ms and then
  nothing until 422 ms, so with the 100 ms frame pump `first_pushed` waited
  ~330 ms and a reply started *later* than on the old server. The tracked
  `agent-services/conf/qwen3-tts-omni.deploy.yaml` (what the launcher loads)
  turns the codec chunk ramp on, `[2, 4, 8, 16, 25]`: 100 ms of audio is in
  hand at 115–132 ms, the next chunks land 50 ms later, and playout never
  underruns (stock config 423 ms, old server 256 ms).
- **Boot is ~2.5 min and `/health` answers only at the end**, so a request in
  that window is a connection refusal the worker logs and drops — not the
  120 s hang the old server's lazy load produced. `ninja` must be on the
  child's PATH (the venv's `bin`; the launcher puts it there) or the talker's
  compile dies with `FileNotFoundError`.

`agent-tts` on :8090 was the fallback until 2026-11-10, when it was retired: its
conf moved to `agent-services/supervisor/retired/` (the note at the end of that
file says how to bring it back), `livekit.tts.fallback_url` was emptied, and the
guardian's voice watch moved to `agent-tts-omni` (`policy.TTS_PROGRAM`) — it had
been watching only the server that no longer spoke. No worker log from 2026-10-24
on shows a fallback retry. The rest of this section describes that server, for
the day it comes back.

`agent-tts` is a **vendored checkout** of
`github.com/groxaxo/Qwen3-TTS-Openai-Fastapi` at
`agent-services/services/tts/qwen3-tts/`, pinned by
`qwen3-tts-upstream-commit.txt` (783bf0e) with `qwen3-tts-local.patch` applied
on top. The subtree is its own git repo and **not** a submodule, so the patch is
what is tracked here, not the tree. Rebuild it with:

```bash
cd ~/lloyd/agent-services/services/tts
git clone https://github.com/groxaxo/Qwen3-TTS-Openai-Fastapi.git qwen3-tts
cd qwen3-tts && git checkout "$(cut -d' ' -f1 ../qwen3-tts-upstream-commit.txt)"
git apply ../qwen3-tts-local.patch
```

and re-export it after any local edit with
`git -C qwen3-tts diff > qwen3-tts-local.patch`. The patch is small and does two
things: it retries `torch.cuda.is_available()` once and logs loudly when it
falls through to CPU (a silent CPU load is a server that works and is
unusably slow), and it pads 200 ms of silence onto the **non-streaming** encode
path. Voice mode never takes that path, which is precisely why
`tail_silence_ms` exists client-side.

It runs from its own venv (`.venvs/qwen3-tts`) under
`TTS_BACKEND=optimized`, with `TTS_CONFIG` pointing at the tree's own
`config.yaml`. `start-qwen3-tts.sh` waits for :8090 to be free rather than
killing whatever holds it — supervisord owns process lifecycle.

**Eager loading is the launcher's default, and it is what makes a restart
survivable.** The backend defaults to lazy, and this tree's
`compile_mode: max-autotune` makes the first synthesis request pay the inductor
autotune: measured 2026-09-19, the stack restarted at 19:54, the first voice
turn arrived at 20:04:42 and audio came out at 20:08:48 — 4 min 6 s, of which
"Warmup 1/3 streaming" alone was 2 min 59 s. `TTS_LAZY_LOAD=false` loads and
compiles inside uvicorn's lifespan instead, which means the `:8090` port does not answer
`/health` for ~4 min after every restart — the right place to spend it, and the
reason that window is *warming*, not down. The cost of the lazy path is not only
latency: `TTSStreamer._http` is one serial client with `read=120.0`, so an
utterance that waits longer than that is discarded rather than delayed — that
same incident lost "One moment." and "Honestly?" exactly 120 s apart.
Since #1446 the launcher itself carries that default and the reason for it:
`start-qwen3-tts.sh` exports `${TTS_LAZY_LOAD:-false}`, so the script a person
runs by hand boots the same engine `agent-tts` boots. The `:-` form is what
keeps `agent-tts.conf`'s `environment=` line the operator's override — a hard
export in the launcher would clobber a value supervisor injected, and the conf's
`environment=` is still where a deliberate return to lazy belongs.

**Two models, and which one is default is a latency decision.**
`0.6B-CustomVoice` serves the built-in speakers (Vivian, Ryan);
`1.7B-Base` is the only one that can serve a `clone:` request. `default_model`
is `1.7B-Base` because voice mode always clones — leaving it on CustomVoice made
the first cloned utterance after every restart pay an unload+load+warmup cycle
(~20 s measured, against a normal ~5 s) and churned two 3–4 GB models through
VRAM whenever a built-in voice was requested. **There is no swap to trigger:** the
vendored server carries no second-model key (`_customvoice_model_key` appears nowhere
in `api/backends/optimized_backend.py`) and both generation paths load
`self._base_model_key()` from inside `generate_voice_clone`
(`api/backends/optimized_backend.py:543`) and `generate_voice_clone_streaming`
(`api/backends/optimized_backend.py:609`), so with the default Base model a built-in
voice is not served — as of #2300 the server refuses a non-`clone:` voice with HTTP
400 and a reason naming the loaded model type, ahead of both the streaming and the
non-streaming route, and `GET /v1/voices` lists only the `clone:` profiles it can
actually speak. Serving `Vivian` or `Ryan` means running a CustomVoice model as the
default, which is the trade this paragraph is about — a ruling to make, not a
behaviour to document as if it were live. Two ordering rules in
that file are load-bearing and commented there: `1.7B-Base` must stay the first
`type: base` entry because `_base_model_key()` returns the first it finds, and
its `hf_id` is an **absolute local path** because the HF cache holds only the
0.6B — a hub id there would pull ~4 GB mid-request on the first cloned
utterance.

The clone protocol is a prefix. `voice: "clone:<profile>"` resolves against
`voice_library/profiles/<profile>/`, and the server switches to the Base model
and answers 404 for a missing profile, 400 for a backend that cannot clone.

### The cloned voice

The voice is **Dave Cullen** (`clone:dave_cullen`), zero-shot ICL cloning on
Qwen3-TTS-12Hz-1.7B-Base. A profile is four files:

| File | What it is |
|---|---|
| `ref.wav` | the reference clip — 17.4 s, 44.1 kHz mono s16le, faded in/out, silence-bounded |
| `ref.lab` | its transcript |
| `meta.json` | `kind`, `ref_text`, `x_vector_only_mode`, language, the source line |
| `provenance.json` | channel, video id, clip offsets, the tool that pulled it |

`x_vector_only_mode: false` means ICL, and **ICL requires `ref_text`** — a
profile with a clip and no transcript is a 400 at synthesis time, not a quiet
degradation.

Provenance, the source clip, and every measurement below live in
`~/obsidian/projects/lloyd/voice/voice-source-dave-cullen.md`. That vault note
is the source of truth for the assets: the profile directory is **untracked and
not reproducible** — the 2026-08-22 rebuild destroyed the original clone because
it lived only in a gitignored tree, and nothing written down at the time even
named the channel. Back it up with the tree; a lost profile means TTS starts
happily and every synthesis request 404s.

A built-in voice is **not** an escape hatch on this tree. The serving model is
Base, so asking for `Ryan` is refused with `invalid_voice` and HTTP 400 (#2300,
and verified against port `:8090` on 2026-10-24), and a clone profile that is not
there is a 404 — which means a bare HTTP 200 with bytes in it is now genuine
evidence that an engine can speak a name, where the older advice here said a bad
name "still returns HTTP 200". **Ask the engine voice actually uses**:
`livekit.tts.api_url` is `:8093`, whose list route is `/v1/audio/voices`, while
the vendored `:8090` port answers `/v1/voices` — and the two keep separate voice
stores (omni's `SPEAKER_SAMPLES_DIR` versus the profile directory), so a voice
proven on one says nothing about the other. `scripts/voice/register_tts_voice.py`
is the round trip that proves it on the room's engine.

```bash
curl -s localhost:8093/v1/audio/voices | jq -r '.voices[]'   # what the room can speak
curl -s localhost:8090/v1/voices | jq -r '.voices[].id'      # what the fallback can
curl -s localhost:8093/v1/audio/speech -H 'content-type: application/json' \
  -d '{"model":"qwen3-tts","voice":"clone:dave_cullen","input":"test"}' \
  -o /tmp/v.wav -w '%{http_code} %{size_download}\n'
```

### The two corrections the voice needs

Both live in `agent-services/tts_shaping.py`, are pure numpy/scipy with no
LiveKit dependency, and are applied **client-side in the worker** — not in the
TTS server, whose tree is gitignored and which a rebuild would silently revert.

#### Presence: the top is missing, not the bottom

The 12 Hz speech tokenizer rolls off above ~1.5 kHz. Measured against the
clone's own reference clip, with a frame gate keyed on **sub-1 kHz energy**:

| band | output vs the real speaker |
|---|---|
| 100 Hz – 1.5 kHz | within 0.5 dB — already correct |
| 1.5–2.5 kHz | −1.8 dB |
| 2.5–3.5 kHz | −3.2 dB |
| 3.5–5 kHz | −3.9 dB |
| 5–9 kHz | −3.4 to −4.4 dB |
| above 9 kHz | −6.2 dB |

That missing presence band is the "he's in a broom closet" sound — it carries
proximity and consonant detail. Two high shelves put it back, fitted over three
utterances against both reference clips, residual under 1 dB from 300 Hz to
9 kHz:

```yaml
shaping:
  presence_eq: true
  shelves:
    - {freq: 1800, gain_db: 2.75, q: 1.0}
    - {freq: 8000, gain_db: 4.0,  q: 0.7}
```

Three things about this are easy to get wrong, and each was got wrong once:

- **It is the vocoder, not the reference clip.** Every output lands at BOX
  2.6–4.1 whatever the reference, the mode (ICL vs x-vector), the speed or the
  streaming setting; every input reference sits at 1.7–1.8. Re-cutting from a
  second source video made openness *worse*. So the correction belongs on the
  output and there is nothing to fix in the profile.
- **Do not "fix" it by cutting 300 Hz.** The 200–500 Hz over 2–6 kHz *ratio*
  looks wrong, but that band's absolute shape already matches the reference to
  0.1 dB — the ratio is off only because the top is missing. Cutting the
  low-mid fixes the ratio by trading hollow for thin.
- **The metric is the trap.** Gate frames on total RMS and raising the highs
  swaps vowel frames for fricatives inside your own measurement, which reads a
  +9 dB shelf as +24 dB. Gate on sub-1 kHz energy, which the correction cannot
  move.

Measured end to end through the real worker path: BOX 9.22–9.26 → **5.34–5.52**
against the references' 4.01/4.49, and spectral centroid 606–672 Hz →
**769–856 Hz** against 899/788 Hz. Peak grows 0.6–1.6 dB (0.56 → 0.63 full
scale) with zero clipped samples across 360 k. `OutputShaper` counts clipping
rather than letting int16 wrap — a wrapped sample is a full-scale sample of the
opposite sign, i.e. a click — and warns above 0.1% that the shelf gains are too
hot for whatever the server is now sending.

`PresenceEQ.reset` seeds the filter with **zeros, not `sosfilt_zi`**: an
utterance begins from silence, and the steady-state initial condition would
open it with a step transient.

#### A neural bandwidth extender was measured and did not win

LavaSR v2 (Apache-2.0, ~100× realtime on CPU) was tried on 2026-09-17 as an
alternative to the shelves, on three sentences in the cloned voice, measured
the same way (frames gated on sub-1 kHz energy, bands normalised to
100–1500 Hz, difference from the reference clip):

| variant | 1.5–2.5k | 2.5–3.5k | 3.5–5k | 5–9k | 9–12k | 12–20k |
|---|---|---|---|---|---|---|
| raw TTS | −0.4 | −1.8 | −3.1 | −4.6 | −4.5 | — |
| **shelves (shipped)** | +1.3 | +1.1 | −0.1 | −0.7 | +2.1 | — |
| LavaSR 48 kHz | −0.4 | −1.8 | −3.9 | −8.8 | −7.2 | −4.1 |
| LavaSR + shelves | +1.3 | +1.1 | −0.7 | −5.0 | −1.3 | +2.5 |

It cannot fix this defect: its pipeline resamples to 16 kHz first, discarding
the 8–12 kHz the TTS *does* produce, and regenerates that band weaker. What it
adds is air above 12 kHz, which the 24 kHz output has none of — an ear
question, not a measurement one; the renders are in
`~/.cache/lloyd-voice-eval/tts-ab/`. Note its `enhance()` hard-codes a
16 → 48 kHz resample, so audio loaded at any other rate comes out time-stretched
— the first measurement of it was wrong for exactly that reason. The candidate
not yet tried is a 48 kHz decoder for the 12 Hz tokenizer itself (a community
fine-tune, licence unstated), which would keep the model's own content.

#### Speed: the server drops it, so the worker applies it

`generate_voice_clone_streaming` takes no `speed` parameter while the
non-streaming path applies `librosa.effects.time_stretch`. Voice mode always
streams, so the configured `speed` did nothing at all until 2026-09-06 —
re-confirmed before fixing: same text, streaming, 5.12 s at 1.0, 5.04 s at 0.7,
5.12 s at 0.5, while non-streaming went 5.52 s → 8.23 s.

`WsolaStretch` restores it client-side, and **WSOLA rather than a phase
vocoder** because a phase vocoder adds exactly the smeared, hollow quality the
shelves exist to remove. Time-domain, so pitch survives (180 Hz in → 179.9 Hz
out at 0.7×); the rate error is a fixed ~34 ms tail rather than drift, because
the analysis pointer advances by a fixed hop and the waveform-similarity search
only perturbs *where* each frame is read from. The search radius must exceed
one pitch period of the voice (192 samples at 125 Hz, 24 kHz) or the search
cannot align consecutive frames and WSOLA degrades into plain overlap-add.
TTFB is unchanged within noise (0.24–0.27 s) — it needs ~62 ms of lookahead.

The worker sends `speed: 1.0` on the wire regardless, so the day the server
grows streaming speed support it cannot stretch twice.
`tests/test_tts_output_shaping.py::test_speed_is_not_asked_of_the_server` pins
that.

**Pace is set by ear, and the words-per-second target was wrong.** Dave speaks
2.06 w/s; matching it puts `speed` at 0.70, and hearing it, Alan's verdict was
too slow. The metric misleads because his reference is one deliberate segment
and the model distributes its pauses differently, so equal w/s is not equal
perceived pace. One synthesis stretched to each setting — the honest
comparison, since separate syntheses vary enough that sampling noise reads as
the effect of the knob:

| speed | 0.70 | 0.80 | 0.85 | 0.90 | 1.00 |
|---|---|---|---|---|---|
| w/s | 2.70 | 3.09 | 3.28 | 3.47 | 3.87 |

Every one of those is already faster than 2.06 by that measure, including the
one that sounded too slow. Shipped at 0.85, then raised again on 2026-09-09 in
two +20% steps judged the same way — 0.85 (2.86 w/s) → 1.02 (3.69) →
**1.22 (4.41)**, which is where it sits. Above 1.0 the stretch is
*compressing* the model's own output rather than expanding it, which is the
cheaper direction — no invented material, just a shorter analysis hop — so
there is no quality reason to stop at 1.0. The ceiling is where the similarity
search starts dropping whole pitch periods and consonants smear; 1.22 is well
short of it. **Do not re-derive this number from a w/s match.**

#### Both stages hold state, so both are reset per utterance

Filter state and overlap-add state carry across chunk boundaries — that is what
makes chunking inaudible — which means a missed drain opens the *next*
utterance with the tail of the one the user talked over. `_stream_utterance`
therefore flushes the shaper in a `finally`, because an interrupt cancels that
coroutine mid-stream and the normal drain never runs.
`test_interrupt_does_not_leak_shaper_state_into_the_next_utterance` pins it by
comparing an interrupted shaper against a fresh one.

#### The end of an utterance was being cut off

`_stream_utterance` returns once audio is *queued* at the `AudioSource`, not
played. So `on_utterance_end` fired early, `is_speaking` lied, and anything
calling `interrupt()` → `clear_queue()` discarded speech that had not come out
yet — the last syllable, reliably. Two fixes, and they are complementary:

- **`tail_silence_ms`** (250 ms) appends silence to the end of every reply
  (not every clause — see "Clauses play back to back"), so the audio occupying
  that discarded position is silence rather than the end of a word.
- **`_await_playout()`** waits on `AudioSource.wait_for_playout()`, bounded at
  the queue's own duration + 2 s and best-effort, so `is_speaking` and the
  wake-word continuation window describe audio the user has actually heard. A
  room with no subscriber must not wedge the drain loop, and an older SDK
  without the method must not break it.

### Speculative generation: not built, and why (2026-09-24)

The plan's last bake-off row was LiveKit's `preemptive_generation`: fire the
turn on the first end-of-turn hint and cancel it if the transcript changes.
The `[latency]` breakdown says there is no window for it here. After the VAD
closes, the only wait before inject is the slowest of three parallel stages
(Parakeet ~60 ms idle), and the transcript that wait produces is what the turn
needs — firing earlier would need streaming partials good enough to trust, and
the ASR bake-off above found none (every streaming model ≥19% worse WER, the
one under 200 ms lag 64% worse). The seams worth attacking are elsewhere in
the breakdown: the model's first token (~600 ms), the first TTS byte
(~350 ms), and Qwen3-TTS text-input streaming (~0.33 s, a voice decision —
see the TTS bake-off). Revisit if a streaming ASR clears the bar.

### TTS bake-off 2026-09-24

Phase 5's TTS rows, run as proposals: nothing here changed production, and the
voice is Alan's call by ear. Harness: `scripts/voice/tts_bakeoff.py` —
`synth` in whatever venv runs the candidate (an OpenAI-style
`/v1/audio/speech` runner, or a local runner module), `score` in the lloyd venv.
Ten short replies (the first five are the listen set); TTFB is request → first
non-silent PCM; *clause TTFA* is today's path with text paced like the LLM
(45 tok/s, BPE-sized pieces): the first clause `ClauseStream` would cut
arrives, then it is synthesised; *live TTFA* feeds the same paced tokens to a
runner that takes text incrementally. Presence is the sub-1 kHz-gated method
above, bands normalised to 100–1500 Hz, minus `ref.wav`; WER is Parakeet greedy
with no hotwords (#1165's rater); similarity is Resemblyzer cosine to `ref.wav`
(the worker's own speaker encoder). `tests/test_tts_bakeoff.py` pins the pacing,
the clause cut and that the gate ignores loud high-only frames.

| candidate | TTFB p50/p90 | RTF | clause TTFA p50 | live TTFA p50 | WER | sim | presence 1.5–9k (2.5–3.5k / 5–9k) | VRAM |
|---|---|---|---|---|---|---|---|---|
| production Qwen3-TTS 1.7B ICL, raw | 0.27/0.31 s | 0.52 | 0.63 s | — | 0.7% | 0.88 | −3.4 (−2.7 / −4.7) | 7.4 GB (server) |
| same, worker-shaped (what is heard) | — | — | — | — | 1.5% | 0.85 | −0.9 (+0.0 / −1.8) | — |
| Qwen3-TTS 1.7B, keless fork, x-vector clone, whole text | 1.42/2.00 s ‡ | 3.3 ‡ | 1.63 s ‡ | — | 1.5% | 0.90 | −2.4 (−1.5 / −3.1) | 4.3 GB |
| same, **live text** | — | — | — | 1.69 s ‡ | 1.5% | 0.89 | −3.2 (−2.3 / −3.7) | 4.3 GB |
| Fun-CosyVoice3-0.5B-2512, zero-shot clone, whole text | 4.58/5.22 s ‡ | 0.93 ‡ | 3.70 s ‡ | — | 0.0% | 0.91 | −2.8 (−2.4 / −4.8) | 4.0 GB |
| same, bistream (text generator) | — | — | — | 5.86 s ‡ | 104% | — | — | 4.0 GB |
| Pocket TTS, CPU ×2, stock voice `alba` (not a clone) | 0.45/0.84 s ‡ | 1.21 ‡ | 0.64 s ‡ | — | 1.5% | 0.62 | not comparable † | 0 |

‡ In-process candidates ran at `nice 19` beside a load average of 50–65 (gate
workers, a wake-word training job) and shared GPU 0 with the live TTS; the
production row is the only uncontended one. Their absolute latencies are
upper bounds, and only comparisons *within* one runner mean anything.
† A different speaker; presence is speaker-dependent. Its 0.62 similarity is
the metric's floor for "not Dave" — the clone rows sit at 0.85–0.91.

What each row says:

- **Streaming text into Qwen3-TTS works only without ICL.** The `keless`
  fork's live-text loop is CustomVoice-only; patched to take a Base-model clone
  (`keless-clone-live-text.patch` beside the results), the **x-vector** clone
  streams cleanly: in the same runtime the live TTFA from the first token
  (p50 1.69 s) is whole-text TTFB (1.42 s) plus priming, i.e. the wait for the
  clause disappears. At production speed that wait is the whole gain: p50
  **0.33 s** (max 0.47) of the 0.63 s clause TTFA at 45 tok/s. **ICL — the
  voice production ships — does not stream.** Its prompt sums the *whole*
  target text onto the reference clip's 218 codec frames; given text a token at
  a time it speaks only the words already inside that block and stops ("Sure.",
  "The build finished cleanly."), also when the first 4 or 8 words are held
  back to seed the block, and with the target right-aligned in the block it
  says nothing. Resemblyzer rates the x-vector clone as close to `ref.wav` as
  ICL (0.90 vs 0.88) but it is a different rendering of Dave; that is the
  listen question (C/D against A/B).
- **Decided 2026-09-25: text-input streaming is not worth building.** Alan
  judged the x-vector clone indistinguishable from ICL by ear (listen set
  `listen/decide/`, all three shaped as production is), so the voice was not
  the obstacle — the gain was. On the production server the x-vector clone is
  no faster by itself (TTFB p50 237 vs 239 ms, RTF 0.47 vs 0.48, `clone:
  dave_cullen_xvec` beside `clone:dave_cullen`). And the 0.33 s above was
  measured against the old 45-character first-clause cut: at production's 20
  the clause wait is p50 211 ms (max 444), before subtracting live text's own
  priming cost — ~0.1–0.2 s of a ~1.7–2 s turn, for a port of the live-text
  loop into the compiled production model plus a new server protocol and
  worker client. Revisit only if the model's first token (~600 ms) and the
  TTS first byte (~240–350 ms) have been cut and this is what remains.
- **CosyVoice3's 25 Hz codec does not bring the top back**: raw it is −2.8 dB
  over 1.5–9 kHz against Qwen3's −3.4, better only at 1.5–2.5 kHz (+0.2 vs
  −1.3); the presence shelves would still be needed. Best WER (0/10) and
  similarity (0.91) of the set. Two claims from the plan did not hold here:
  **speed is refused in streaming** (`token2wav` asserts `speed change only
  support non-stream inference mode`), so WSOLA stays; and its `stream=True`
  delivered each short reply as one chunk (TTFB ≈ wall, ~4.6 s fp32 without
  TRT/vLLM). Its bistream input with a zero-shot prompt spoke the tail of the
  *reference transcript* before every reply (WER 104%) — unusable as run.
- **Pocket TTS could not clone**: its cloning weights are gated on Hugging
  Face and there is no token on this box, so it fell back to the stock-voice
  model. On 2 CPU threads under this load it ran at RTF 1.2 — not real time.
  Re-run once Alan accepts the terms (`kyutai/pocket-tts`) and exports
  `HF_TOKEN`.
- **VoxCPM2 was not run**: ~8 GB against the ~4–6 GB GPU 0 leaves beside the
  live TTS, qmd and the desktop.

Nothing measured beats production on the numbers, so nothing changes.
Listen files: `~/.cache/lloyd-voice-eval/tts-bake-2026-09-24/listen/`
(`00_REFERENCE…` is the clip; `sN_A…` production raw, `B` production shaped,
`C`/`D` x-vector whole/live, `E`/`F` CosyVoice3 whole/bistream, `G` Pocket
stock voice); per-sentence JSON, runners and the fork patch are in
`…/results/`.

### TTS serving bake-off 2026-10-09

The same model and the same clone on two engines, `scripts/voice/tts_bakeoff.py`
(ten sentences, pool paused, the first warm-up excluded), the production
server on GPU 0 beside the desktop and vLLM-Omni on an otherwise idle GPU 3:

| server | TTFB p50/p90 | RTF | clause TTFA p50 | WER | spk sim | presence 1.5–9k (2.5–3.5k / 5–9k) | VRAM |
|---|---|---|---|---|---|---|---|
| `agent-tts` (vendored, `max-autotune`, GPU 0) | 0.26 / 0.27 s | 0.49 | 0.58 s | 0.0% | 0.91 | −3.6 (−3.2 / −4.4) | 7.4 GB |
| **`agent-tts-omni` (vLLM-Omni 0.30, GPU 3)** | **0.09 / 0.10 s** | **0.19** | **0.42 s** | 1.5% | 0.91 | −3.0 (−2.8 / −3.4) | 9.2 GB |

The 1.5% WER is one word in 135 (the September production rows ranged
0.7–1.5%); similarity is identical, so this is the same voice from the same
reference, faster. In the worker's own breakdown the stage this moves is
`first_tts_byte` (247 ms p50 on 2026-10-09 against the old server) — about
150 ms off every spoken reply — and the lower RTF means a long reply no
longer races its own playout. Listen set: `~/.cache/lloyd-voice-eval/
tts-omni-2026-10-09/listen/` (`A` old server, `B` vLLM-Omni, both
worker-shaped). The rows above ran the stock `qwen3_tts.yaml`; production
runs the tracked copy with the chunk ramp on (see "The TTS server"), which
moves the first *frame*, not the first byte. `enable_prefix_caching` on the
talker stage, which the config suggests when the reference audio repeats, is
untried.

### Voice review experiments, 2026-11-09

The 2026-11-09 review's experiments, run as proposals (a change ships only on a
measured gain):

| # | experiment | verdict |
|---|---|---|
| 1 | speculative turn start | **shadow** — on, records evidence, changes nothing |
| 2 | prerendered asides (phrase cache) | **shipped** (`livekit.tts.phrase_cache`, on) |
| 3 | barge-in classifier | **not yet** — the corpus is too small to train or judge one |
| 4 | acoustic echo measurement | **not run** — needs a loudspeaker in the room |
| 5 | dots.tts (Apache-2.0) as the voice | **rejected** — first byte 3× production's |
| 6 | a replacement turn detector | **rejected** — neither candidate beats turn-1-mini |
| 7 | emotion2vec on the user's audio | **not run** — lowest priority, no consumer yet |

- **Speculative start, stage one in shadow.** The segmenter reports a
  *tentative* close after `livekit.vad.tentative_silence_ms` (200) of silence,
  once per pause (`agent-services/voice/vad.py` `take_tentatives`, emitted by the pipeline as a
  `tentative` hearing event). Inside the follow-up window or an open
  conversation the worker transcribes that audio off the loop
  (`_on_tentative` → `_spec_asr`); when the turn really closes,
  `_spec_verdict` records on the latency row `spec = {match, same_audio,
  asr_saved_ms}` — whether the guess's transcript was the turn's, and how much
  ASR time starting then would have saved. Nothing about what is injected or
  when changes. `voice_turn_trend.py` prints `speculative start (shadow): X of
  N guesses matched`; stage one (inject on the guess, supersede it if the
  speaker goes on) is worth building only on a high hit rate, and the cost of a
  miss is a superseded turn, which the barge-in path already handles.
- **Prerendered asides.** The filler, the progress notices, the "queued"
  notice and the three spoken-failure apologies are rendered once per room at
  connect (`TTSStreamer.prerender`, its own `OutputShaper`, a 15 s budget) and
  played from memory by `_stream_utterance`; a phrase that fails to render is
  spoken live as before. An aside is the first thing heard on a slow turn, so
  its synthesis time was paid exactly when the listener was already waiting.
  Both stream calls build one body (`_speech_body`,
  `tests/test_tts_head_silence.py` pins it).
- **Barge-in classifier.** The worker's own pause log held 8 pause events, about
  one a real interruption — nothing to fit or score a classifier on. Revisit
  when `voice_turn_trend.py` shows a few dozen pauses; candidate models are in
  `~/.cache/bargein-eval/`.
- **Turn detector.** LiveKit's turn detector is under the LiveKit Model License
  (use inside LiveKit Agents only), and Lloyd runs its own pipeline. Alkove Cue
  reports on its own card 35.4 % of pauses cut off at 300 ms, level with Smart
  Turn and behind turn-1-mini's 22.6 %; it also needs `alkove` 0.4.0, nine days
  old against the 14-day install hold.
- **dots.tts** (`dots-studio/dots.tts-mf`, continuation clone from `ref.wav` +
  `ref.lab`, `optimize=True`, bf16, alone on GPU 4) against production on the
  same day, `scripts/voice/tts_bakeoff.py`, ten sentences, raw (unshaped):

  | candidate | TTFB p50/p90 | RTF | clause TTFA p50 | WER | spk sim | presence 1.5–9k (2.5–3.5k / 5–9k) | VRAM |
  |---|---|---|---|---|---|---|---|
  | production (`agent-tts-omni`, GPU 3) | 0.10 / 0.12 s | 0.17 | 0.43 s | 0.0 % | 0.90 | −3.6 (−3.4 / −4.0) | — |
  | dots.tts-mf (GPU 4, idle) | 0.32 / 0.39 s | 0.34 | 0.68 s | 3.0 % | 0.90 | −1.6 (−1.1 / −3.3) | 6.5 GB |

  The same similarity, 2 dB more presence (the shelves would have less to do),
  and a quarter of a second later on every first clause; it also speaks
  slower (the same ten sentences ran 58.6 s against 45.6 s). Rejected on
  latency. Listen set and runner: `~/.cache/lloyd-voice-eval/dots-tts-2026-11-09/`.
- **Echo measurement and emotion2vec** were not run. The first needs a
  loudspeaker playing a known signal into the room's mic, which the bench
  cannot do; the second has no consumer until something reads the user's
  affect.

## The browser half

`web/src/components/VoiceRoom.tsx`, mounted by `VoiceModeContext` when voice
mode is engaged for a session. It publishes the mic, subscribes to the agent's
`lloyd-tts` track, and renders the wake state the worker pushes over the data
channel (`{type: "wake_state", state, remaining_s, continuation_s, speaker}`),
ticking the remaining seconds down locally between pushes.

Half-duplex — muting the mic while the agent track is above
`AGENT_SPEAKING_THRESHOLD` (0.02) — is a **per-device setting, off by default**
since 2026-09-24 (`web/src/lib/halfDuplex.ts`, Settings → Microphone tuning,
`?half_duplex=1|0`). On, barge-in is impossible: the mic is off exactly while
Lloyd talks. See "Barge-in: full duplex" for why AEC is trusted now and what
guards the rest; a device whose speakers leak past AEC turns it back on.
Switched off mid-reply, the mic comes straight back.

The mic is not published straight from `getUserMedia`. The capture chain is
built by hand so a per-client `GainNode` can sit between the microphone and
LiveKit, with the processed stream wrapped back into a `LocalAudioTrack` tagged
`Track.Source.Microphone` — so `setMicrophoneEnabled(false)` and the
half-duplex mute still find it. The gain is per-device, persisted to
`localStorage` (`web/src/lib/micGain.ts`, 0–4.0, default 1.0) and driven live
from the Settings slider through a subscription, ramped over 50 ms so a drag
does not click. It runs *in series with* the browser's own AEC/NS/AGC rather
than replacing them.

`?raw_audio=1` is a diagnostic that disables the browser's WebRTC APM entirely
(EC/NS/AGC off) and is sticky in `localStorage`. It exists for one open
question: phone audio scores ~0.001 on openWakeWord with APM on, and this is
how you A/B whether browser-side processing is responsible. `?raw_audio=0`
clears it.

On connect it also sends a `client_info` message carrying the browser's UA,
mobile flag, the audio constraints actually in force and the mic gain, so the
wake-miss rig can correlate misses with a device's DSP configuration.

**A mic that never starts is said, on both ends.** On 2026-09-18 a session sat
four minutes with nothing heard: the page joined the room and never published
its mic — the SFU's log showed Lloyd's track and no other — while the pill
read "Say 'Lloyd'" and the worker logged "connected" and then nothing. The
error `VoiceRoom` recorded for a failed mic was rendered nowhere; the sidebar
drew its own error slot and not the room's. Now:

- `VoiceRoom` carries `micState` (`off` → `starting` → `live` | `failed`).
  `getUserMedia` and `publishTrack` have no timeout of their own, and an
  unanswered permission prompt neither resolves nor rejects, so after
  `MIC_SLOW_MS` (8 s) in `starting` the page says to check the mic permission;
  a rejection is named (`micErrorMessage`: denied, no device, busy).
- `web/src/lib/voiceIndicator.ts` is the one definition of what the pill and
  the collapsed-bar dot say, and the mic ranks below Lloyd's own activity and
  above the wake state: "No mic" or "Starting mic…", never "Say 'Lloyd'"
  while nothing can hear it. `RightChatSidebar` renders the room's error.
- The worker logs, once per participant, anyone in the room
  `NO_AUDIO_WARN_S` (15 s) with no audio track (`… no audio has arrived —
  their browser never published a microphone`), and when late audio does
  arrive, how late. Grep for `no audio has arrived` before reading the SFU
  log.

## The spoken alert channel is separate, deliberately

The guardian says alerts aloud in the same cloned voice —
`agent-services/guardian/speak.py`. [[infrastructure]] covers the six-channel
fan-out it is one of; what matters here is that it is a *different consumer of
the same voice*, and the two must not be coupled.

- **It lives in `agent-services/guardian/`** because `guardian-stage.sh` stages
  `guardian/*.py` and nothing else into the pinned snapshot. A module the
  guardian imports must be in that directory or it will not exist at runtime,
  and the failure would only appear in production.
- **It reports dispatched, not heard.** The unit watchdogs the loop at
  `WatchdogSec=90` against a 5 s tick, so synthesis and playback happen in a
  detached child (`start_new_session=True`) and `dispatch` returns in
  milliseconds. What came out of the speaker is in `voice.log` in the guardian
  state dir.
- **Shaping is a soft dependency that degrades in tiers, and says which tier
  ran.** `speak.shape` imports `tts_shaping.py` *by absolute path* — the worker
  runs with the snapshot dir on `sys.path` and the repo lives elsewhere, and
  putting the whole repo on `sys.path` to reach one module is a bigger door
  than this needs. The EQ needs scipy and the WSOLA speed needs only numpy, so
  a fallback to the system interpreter still fixes the pace. The tier is logged
  because the first cut of this module called `OutputShaper.enabled()` — it is
  a `@property` — and shipped unshaped audio while looking perfectly healthy. A
  silent downgrade is indistinguishable from success.
- **It speaks through the local speakers**, not LiveKit: `paplay`, `pw-play`,
  `aplay` or `ffplay`, whichever exists.
- **What it says is rewritten first.** `speakable()` strips commit hashes,
  paths, arrows and backticks — "Rolled back 1a2b3c4d → 5e6f7a8b" read aloud is
  sixteen letters of noise, and the hash is in the toast, the ledger and the
  journal for anyone who needs it. Removing a hash leaves the preposition that
  pointed at it, so the dangling "Rolled back to" is trimmed too. The hash
  pattern requires at least one `a-f`, or `SM_20260906_a1b2` loses its date and
  every 7-digit number in a body is silently eaten.

### Quiet hours are under `guardian.voice`, not `livekit.tts`

```yaml
guardian:
  voice:
    quiet_hours:
      enabled: true
      start: 23
      end: 7
      allow_critical: false
```

**The split is load-bearing.** `livekit_worker` reads `livekit.tts`, and a
voice conversation that went mute at 23:00 because an alert policy leaked into
it would be a real bug. Only alerts are gated by the hour. `sync-voice-config.py`
reads the quiet-hours block from `guardian.voice` specifically, and
`tests/test_guardian_speak.py::test_sync_pushes_quiet_hours_from_the_guardian_block_not_livekit`
pins that it never comes from the TTS block.

Inside the window only the *sound* is withheld — toast, journal, ledger, vault
note and backlog task all still fire, so nothing is lost, it is waiting in the
morning. That is what makes it safe to default on. `allow_critical: true` lets
a rollback wake you anyway.

The window is checked **before** the repeat suppression, which records as it
decides. Recording a quiet-hours drop would spend the hourly slot on an
utterance nobody heard, and the 08:00 repeat of an 03:00 alert would then stay
silent for the wrong reason. A window that wraps midnight is the normal shape
(`start > end` is handled), and `start == end` means *no* window rather than a
full day of silence.

### Two suppression windows, and `LLOYD_VOICE_ALERTS`

`policy.VOICE_REPEAT_SECONDS` is **3600 s** against
`policy.ALERT_REPEAT_SECONDS`' 900 s, and voice suppression lives **on disk**
(`voice_spoken.json`, under `flock`) rather than in memory. The two producers
are different processes — the guardian daemon and the `lloyd-guardian-nag`
oneshot that fires every 15 minutes — so `guardian.py`'s in-memory
`_alert_seen` cannot see the nag. A toast you have already seen costs a glance;
a sentence you have already heard costs the whole sentence, and at 900 s an
unresolved incident would say the same thing aloud four times an hour
indefinitely. A broken suppression file must not mute the channel, so the
failure path returns True.

`LLOYD_VOICE_ALERTS=0` keeps every other channel and drops only speech.
`tests/conftest.py` sets it for every test — otherwise `pytest tests/` talks to
the room from a process that outlives the test. Voice also sits **below the
`external` gate**, like the vault note and the backlog task: the rollback drill
runs a real guardian against a throwaway repo, and a rehearsal that announces a
rollback out loud is indistinguishable from a production incident to anyone in
the room.

### One source for the voice, pushed rather than pulled

`config.yaml`'s `livekit.tts` is the single source. The guardian runs on the
system interpreter with no yaml module and must not read the repo on a critical
path, so `agent-services/bin/sync-voice-config.py` *pushes* the settings across
at stage time (from `guardian-stage.sh`, best-effort, never blocking staging)
into `voice.json` in the guardian state dir. It copies `api_url`, `model`,
`voice`, `speed`, `sample_rate`, `tail_silence_ms`, the `shaping` block, and
quiet hours from `guardian.voice`.

`speak.py`'s `DEFAULTS` mirror those values so a guardian whose `voice.json`
was never synced still sounds right; the sync only stops the two drifting after
a voice *change*. `load_config` merges one level deep, so a `voice.json` that
moves only `quiet_hours.start` does not silently drop `enabled` and `end`.

## Retraining the wake word

`scripts/voice/wakeword/` is the recipe for `hey_lloyd.onnx`: `hey_lloyd.yaml`
(livekit-wakeword config: target phrases, the adversarial negatives, 25 000
samples per class, a medium conv-attention head, 100 000 steps) and
`train.py`, which drives the six stages. On a 3090 it took about 80 minutes:
17 of Piper synthesis, 11 of augmentation, 25 of feature extraction on CPU,
~25 of training.

Everything runs outside `.venvs/lloyd`, on purpose (SETUP.md has the incident):

```bash
export WW_ROOT=~/.cache/lloyd-wakeword
git clone https://github.com/livekit/livekit-wakeword $WW_ROOT/livekit-wakeword
(cd $WW_ROOT/livekit-wakeword && uv sync --extra train --extra eval --extra export)
# espeak-ng without root: unpack Arch's package into a private prefix
mkdir -p $WW_ROOT/espeak/pkgs $WW_ROOT/espeak/root && cd $WW_ROOT/espeak/pkgs
for u in $(pacman -Sp espeak-ng); do curl -fsSLO "$u"; done
for f in *.pkg.tar.zst; do tar --zstd -xf "$f" -C $WW_ROOT/espeak/root; done
# …and a bin/espeak-ng wrapper setting LD_LIBRARY_PATH and ESPEAK_DATA_PATH
# (or just `sudo pacman -S espeak-ng`)
sed "s#\${WW_ROOT}#$WW_ROOT#g" scripts/voice/wakeword/hey_lloyd.yaml > $WW_ROOT/hey_lloyd.yaml
$WW_ROOT/livekit-wakeword/.venv/bin/livekit-wakeword setup --config $WW_ROOT/hey_lloyd.yaml  # ~18 GB
systemd-run --user --unit=lloyd-wakeword-train --collect \
    -p MemoryHigh=24G -p Nice=10 -p CPUWeight=20 \
    --setenv=WW_ROOT=$WW_ROOT --setenv=CUDA_DEVICE_ORDER=PCI_BUS_ID \
    --setenv=CUDA_VISIBLE_DEVICES=0 --setenv=PATH=$WW_ROOT/espeak/bin:/usr/bin:/bin \
    $WW_ROOT/livekit-wakeword/.venv/bin/python $PWD/scripts/voice/wakeword/train.py \
    $PWD/scripts/voice/wakeword/hey_lloyd.yaml
```

Three things that bit the first run:

- **GPU 0 is shared with the TTS server and the qmd embedder.** Synthesis at
  `tts_batch_size: 100` took 7.2 GB and left ~2 GB; at 25 it takes 1.6 GB and
  runs just as fast. Augmentation still peaks near 8.6 GB for ~11 minutes —
  voice mode works through it, with little headroom. Loading the TTS server's
  built-in voices (as the eval corpus does) grows it from 4.4 to 8.7 GB until
  it restarts.
- **Upstream's `run` command crashes after augmentation** (`run_extraction()`
  lost a default in 95448a7). `train.py` calls the stages directly; the one-line
  fix is `livekit-wakeword-sess-options.patch`. `--from <stage>` resumes, since
  every stage's output is on disk.
- **The package's own evaluation is optimistic** — its validation voices come
  from the same Piper engine as training (86% recall, 0.08 false accepts an
  hour, at 0.75). Ship only on `scripts/voice/wake_eval.py`, whose voices do
  not: old model set vs new, same thresholds, recall and every false-accept
  set side by side.

### The 2026-09-24 round: a stop word, and a v2 that did not ship

`train.py` grew a `lloyd:` block the package never sees (`--to` stops at a
stage). The package's `run` is still not used:

- **`shuffle_speakers`** — Piper's generator walks speaker pairs in order,
  so 25 000 clips blend speakers 0–27 with the rest; shuffled, each clip draws
  a random pair from all 904.
- **`extras`** — clips from other engines (`synth_extras.py`: Kokoro v1.0's 54
  voices and Piper-VCTK's 109 through sherpa-onnx, CPU, nothing installed),
  augmented like Piper's; and *negative streams* — the even half of the
  non-wake room utterances and 60 of Lloyd's own replies in `clone:dave_cullen`
  (from the live TTS, `stop_eval.py build --train-out`) — concatenated and cut
  into every window the runtime sees. Cut one file at a time, most room
  utterances are shorter than the 1.28 s window and give nothing (253 windows
  against 2274).
- **`LLOYD_WW_GPU_MEM_GB`** caps the process's CUDA cache. Uncapped, Piper
  synthesis at batch 8 grew to **7.3 GB** of GPU 0 over 30 000 clips (a clip
  needs ~1 GB); at 0.9 it held 1.15–1.2 GB and ran as fast. Augmentation and
  extraction are CPU (`CUDA_VISIBLE_DEVICES=`); training a medium head is
  ~0.7 GB and 22 minutes on the GPU, 4.5 hours on 8 CPU threads.

**`lloyd_stop.onnx`** (`lloyd_stop.yaml`) is the interrupt word, armed only
while Lloyd is speaking (`voice.wake.build_stop_factory`, config
`livekit.acoustic_wake.stop`). It is **on** — `enabled: true` shipped in
`888845f9`, and `_sync_stop_arming` arms each stream's detector while
`tts.is_speaking` and disarms it otherwise, so the wake gate is never fed
through Lloyd's own voice. Phrases: "stop", "Lloyd stop", "stop talking", "stop
stop", "okay stop", "hold on", "wait", "wait wait", "Lloyd wait". Measured by
`scripts/voice/stop_eval.py` through the detector the worker runs: held-out
positives and near-misses
are Qwen3-TTS x-vector clones (the ten wake_eval voices, LibriSpeech 1272 and
Alan from the room corpus — an engine no training clip came from); Lloyd's own
voice is 30 replies disjoint from the 60 trained on, most saying "stop",
"wait" or "hold on" mid-sentence; the room is the ODD half (244 utterances).

| run | threshold | recall (88) | near-miss (88) | Lloyd's voice (30) | room | LibriSpeech |
|---|---|---|---|---|---|---|
| A: v1 weights (neg 3000, pos 50/batch) | 0.5 | 38 | 1 | 0 | 0 | 0 |
| A | 0.6 | 30 | 0 | 0 | 0 | 0 |
| **B: neg 1500, pos 100/batch (shipped)** | 0.5 | 47 | 1 | 0 | 2 | 0 |
| **B** | **0.6** | **42** | **0** | **0** | **0** | **0** |
| B | 0.7 | 35 | 0 | 0 | 0 | 0 |

Lloyd's voice never scores above 0.03 on either model, so the risk the task
was built around is closed. Recall is the weak side and it is uneven by phrase
(B @ 0.6): "stop talking" 10/11, "Lloyd, stop" / "hold on" / "wait, wait" 7/11,
"okay, stop" 6/11, a bare "stop." 2/11 and a bare "wait." 1/11 — one syllable
is too little for a 1.28 s window. Say "stop talking". The transcript closer
vocabulary stays the backstop for the rest.

**`hey_lloyd_v2` did not ship.** Same recipe plus shuffled speakers, 30 000
samples, Kokoro/VCTK positives (5700 windows) and negatives, the room and
Lloyd's-voice streams, seven more mention negatives ("did lloyd finish", "tell
lloyd"…). Held-out, same set as above, room = odd half:

| model set | threshold | hey/hi/okay/hello (60) | bare (20) | near-miss (80) | room | LibriSpeech |
|---|---|---|---|---|---|---|
| `hey_lloyd` + `Lloyd` (live) | 0.7 | 33 | 5 | 0 | 0 | 0 |
| `hey_lloyd_v2` + `Lloyd` | 0.7 | 34 | 5 | 0 | 0 | 0 |
| `hey_lloyd` alone | 0.6 | 35 | 0 | 0 | 0 | 0 |
| `hey_lloyd_v2` alone | 0.6 | 34 | 0 | 0 | 0 | 0 |

One clip either way is noise. The misses are largely the same clips in both —
Eric, Ono_Anna, Ryan, Serena and Sohee saying "hi"/"okay Lloyd" — so more voices from the same synthetic engines did not reach them. The next
lever is not more Piper-like data; it is real recordings of the household or
a Qwen3-TTS-cloned positive set (which would spend the held-out engine).

Wake models are now **named** (`livekit.acoustic_wake.models`) rather than
globbed, and new models live in subdirectories (`stop/`), so a candidate or a
stop word dropped next to the wake models can never become a wake word — not
even under a worker still running the old glob.

## Operating it

### Restarting the right thing for a voice change

Getting this wrong is quiet: the config looks correct, the TTS endpoint happily
clones, and voice mode keeps speaking the old voice.

| Changed | Restart |
|---|---|
| `livekit.tts.voice` / `.speed` / `.shaping` | `lloyd-agent-worker` — it reads `livekit.tts` once, at `TTSStreamer.__init__` |
| the same, for spoken alerts | `systemctl --user restart lloyd-guardian` — re-stages, which re-runs `sync-voice-config.py` |
| TTS model path / deploy config | `agent-tts-omni` — `$TTS_OMNI_MODEL` and `agent-services/conf/qwen3-tts-omni.deploy.yaml` are both read at exec. `livekit.tts.default_model` is the *worker's* copy, so it wants `lloyd-agent-worker` too. (This row used to name `agent-tts`, retired 2026-11-10 to `supervisor/retired/agent-tts.conf`; supervisord no longer runs it.) |
| `livekit.stt` / `.vad` / `.wake` / `.acoustic_wake` / `.voiceprint` / `.turn_detection` / `.barge_in` / `.conversation` | `lloyd-agent-worker` |
| `livekit.voice_turn` | **both**: the backend reads `reminder`, `thinking`, `prewarm` and `typed_turns` (`round restart --only lloyd-backend`); the worker reads `stream_replies`, `typed_turns`, `filler`, `progress`, `queued_notice`, `thinking_sound`, `first_clause_chars`, `max_spoken_chars`, `prewarm`, `keep_warm`, `stall_after_seconds` and the `error_phrase`/`stall_phrase`/`lost_phrase` apologies (`lloyd-agent-worker`) |
| `livekit.tts.fallback_url` / `.first_byte_timeout_s` / `.chunk_gap_timeout_s` / `.normalise_text` | `lloyd-agent-worker` |
| `livekit.tts.voice`, or the voiceprint backend | also re-run `scripts/voice/enroll_own_voice.py` — the own-voice profile is of the old voice / model |
| `livekit.yaml`, or the host's tailnet address | `agent-livekit-server` — it resolves `node_ip` at boot |

`agent-livekit-server` is the SFU binary and never reads TTS config —
restarting it does nothing for voice. Neither the worker nor the guardian
restart is needed for voice to *work*, only for a change to reach that
consumer.

### Timers

Every clock in a spoken turn, with the key that moves it. Worker keys are read
at room start (`lloyd-agent-worker`), backend keys at boot.

| Timer | Default | Key | Where |
|---|---|---|---|
| closing silence of an utterance | 380 ms | `livekit.vad.min_silence_ms` | worker |
| hold while the turn detector says "unfinished" | 2.2 s per wait, 12 s total | `turn_detection.hold_timeout_ms`, `.hold_max_seconds` | worker |
| follow-up window after a reply | 6 s (code 12 s) | `wake.continuation_seconds` | worker |
| conversation idle close / question window | 90 s / 20 s | `conversation.idle_close_s`, `.question_window_s` | worker |
| barge-in: sustained speech, warm-up, false-interruption, max pause | 0.5 s, 3 s, 2 s, 8 s | `barge_in.min_duration_s`, `.warmup_s`, `.false_interruption_timeout_s`, `.max_pause_s` | worker |
| barge-in: words over a paused reply stop it | on | `barge_in.stop_on_words` | worker |
| filler / queued notice / progress line | 2.5 s / 1.5 s / every 8 s | `voice_turn.filler.after_seconds`, `.queued_notice.after_seconds`, `.progress.every_seconds` | worker |
| stall apology (no event outside a tool) | 30 s | `voice_turn.stall_after_seconds` | worker |
| keep-warm touch | 15 s | `voice_turn.keep_warm.every_seconds` | worker |
| speech-onset prewarm spacing | 2 s | `_PREWARM_POST_MIN_S` | worker |
| prewarm debounce (same history) | 20 s wake/speech, 5 s keep-warm | `_PREWARM_DEBOUNCE_S`, `_KEEP_WARM_DEBOUNCE_S` | backend |
| prebuilt turn setup kept | 30 s | `_SETUP_CACHE_TTL_S` | backend |
| inject stream keepalive / worker read bound | 15 s / 45 s | `VOICE_STREAM_KEEPALIVE_S` / `_speak_voice_turn` | backend / worker |
| TTS first byte / gap between chunks | 3 s / 5 s, then one retry if `fallback_url` is set | `livekit.tts.first_byte_timeout_s`, `.chunk_gap_timeout_s`, `.fallback_url` | worker |
| tail silence after a reply | 250 ms | `livekit.tts.tail_silence_ms` | worker |
| no-audio warning | 15 s | `NO_AUDIO_WARN_S` | worker |
| heard note kept for the next turn | 600 s | `HEARD_NOTE_TTL_S` | backend (`app/voice_tap.py`) |

### What a rebuild has to restore

`SETUP.md` is the authority for the whole machine; these are the voice-specific
assets, and the two untracked ones are the reason the 08-22 rebuild lost the
voice. Since 2026-10-09 there is a third that no clone restores: the uploaded
voice under `SPEAKER_SAMPLES_DIR`, which the room's engine needs before
`clone:dave_cullen` answers at all.

| Asset | Tracked? |
|---|---|
| `agent-services/models/{wakeword,wakeword/stop,openwakeword,silero-vad}/*.onnx` | **yes**, force-added past `models/` |
| `agent-services/models/{smart-turn,parakeet-tdt-v3,nemo-streaming-480ms}/` (~1.1 GB) | **no** — `bash agent-services/setup/fetch-voice-models.sh`, size-checked |
| `agent-services/models/turn-1-mini/onnx/turn-1-mini.step.onnx` (21,825,125 bytes; its `LICENSE` + `NOTICE` too) | **yes**, force-added past `models/` (#3252), the way the wake models arrive. `turn_detection.backend` has been `turn-1-mini` since `fed5ad3f` (2026-10-09), so this is the file the shipped config boots and it comes out of the clone — no re-imaging step, no backend downgrade. Deliberately not a `fetch-voice-models.sh` row: the upstream URL is unverified, and a model the script cannot fetch would let `--check` pass on a tree that cannot boot. The 6 MB int8 sibling is untracked — no config key reads it |
| `agent-services/models/parakeet-realtime-eou-120m/` (optional, not configured; ~480 MB fp32) | **no** — `encoder.onnx`, `decoder.onnx`, `joiner.onnx`, `tokens.txt` from `huggingface.co/adityakalro/sherpa-onnx-parakeet-eou-120m`, then the `tokens.txt` repair under "Streaming bake-off". Only the bake-off and `tests/test_voice_streaming_asr.py` (which skips without it) read it |
| `agent-services/services/tts/qwen3-tts-local.patch` + `-upstream-commit.txt` | **yes** |
| `agent-services/conf/livekit.yaml` (template) | **yes** |
| `voice_library/profiles/dave_cullen/` | **no** — back up; not reproducible |
| `qwen3-tts/models/` (4.3 GB of Base weights) | **no** — re-downloadable, slowly |
| `.env` (`LIVEKIT_API_*`) | **no** — regenerate with `gen-livekit-secrets.sh` |
| `agent-services/models/campplus/` (CAM++, 28 MB) | **no** — `bash agent-services/setup/fetch-voice-models.sh` (from sherpa-onnx's `speaker-recongition-models` release, size-checked) |
| `~/lloyd-data/voice_profiles/*.<backend>.npy` | **no** — re-enroll from Settings |

### Tests and tools

- `tests/test_voice_hearing.py` — the resampler equals a one-shot resample to
  1e-6; segmentation keeps quiet speech, bridges a breath, keeps its pre-roll,
  labels each utterance at the stream position its audio came from,
  continues across the length cap and flushes a half-sentence; a wake inside or
  just after an utterance attaches to it and a stale one does not; the wake is
  reported before the utterance closes; the reported peak belongs to the
  dropped utterance; the numpy Silero equals the package's output; the VAD
  imports no torch.
- `tests/test_voice_streaming_asr.py` — control tokens never reach a caption;
  `precision`/`language` reach the recogniser; a new partials stream is handed
  the pre-roll; on the EOU model (skipped when absent): partials grow and the
  end is reported, a cut phrase is not ended mid-phrase, the pre-roll restores
  the first word, and words after an `<EOU>` are still transcribed.
- `scripts/voice/asr_stream_eval.py` — the streaming bake-off above.
- `tests/test_voice_wake_and_turn.py` — the refractory window, near-miss
  peaks, a model that raises; on the real model: a detection in a continuous
  stream, through a 16× attenuation, per-stream isolation, and the fire landing
  within 200 ms of the word's end; Smart Turn told a finished question from a
  cut phrase, padding and the 8 s window, failing open.
- `tests/test_voice_gate.py` — the transcript wake path and its near-misses,
  its kill switch, a bare wake and the follow-up, the window's owner, a held
  sentence sent as one turn, a woken mention dropped while a trailing
  address is kept, the one-filler matcher, the speaker encoder
  handed int16, the prewarm request.
- `tests/test_speaker_id_backend.py` — backend selection, `<name>.<backend>.npy`
  tagging, legacy and other-backend profiles ignored, `enroll_reference`
  averaging, the numpy fbank against a stored torchaudio reference, the
  `count_include_pad` byte patch; on the real CAM++ model (skipped unfetched):
  same speaker over different on LibriSpeech fixture clips, no drift across a
  2 s segment boundary, identify end to end.
- `eval/speaker_embed_eval.py` — the encoder bake-off (`prepare` / `embed` /
  `score`); inputs are downloaded, not tracked.
- `tests/test_voice_duplex.py` — the latency breakdown and its gap figure;
  the backchannel, closer, stopper and caption vocabularies; a backchannel is
  not a turn but is the answer after a question; the conversation past the
  follow-up window (judge enforce / shadow / unreachable, the owner, the
  enrolled-speaker rule), a closer, the speaker leaving, the question window;
  Lloyd's own voice dropped; the three post-VAD stages overlapping; pause
  taking back unplayed frames and resume replaying them first, a push held by
  a pause and released by an interrupt, heard text; barge-in pausing on
  sustained speech, the warm-up, silence and an empty transcript resuming, a
  backchannel (or any words) stopping him unless `stop_on_words` is off, real words
  stopping him with `interrupted` + a cancel of that turn only; a new request
  during a spoken turn's silent tool phase cancelling it (whichever spoken
  turn is running, never a typed one, nothing with barge-in off), an
  acknowledgement there cancelling nothing, the cancel not waiting behind the
  heard note, the note telling the model not to finish the reply; the prefix
  kept warm (a speech onset in the conversation prewarms, a stranger's does
  not, onsets are spaced, the wake still prewarms, the keep-warm touches only
  while the window is open with someone in the room and no spoken turn
  running, and waits for the last prewarm of any kind, the switches); progress
  captions and the thinking sound, the queued notice, a typed turn through the
  tap; the tap carrying typed turns and never spoken ones, `_emit` fanning out,
  the interruption note used once, the typed-turn reminder only with a
  listener, the `addressed` label.
- `scripts/voice/addressee_eval.py` — the addressee judge over 46 labelled
  cases, with a threshold sweep (needs djev).
- `scripts/voice/enroll_own_voice.py` — renders the production voice and
  enrols it as `own_voice_profile`; `--dry-run` scores held-out renders.
- `tests/test_voice_speakable.py` — clauses whatever the slicing, the early
  first clause, abbreviations and decimals, code, dividers, lists, tables,
  inline markdown, short-clause joining, the ceiling.
- `tests/test_voice_reply_stream.py` — the worker's consumer against a fake
  SSE stream: order, registration, text before a tool, the filler rules
  (including a stream that opens late), an interrupt, the cap, skipped code,
  an old backend, the SSE parser.
- `tests/test_voice_asr_hotwords.py` — the hotwords file parsed, the cased
  variants, the rebuilt vocab, the wake name excluded, the biased decode used
  only for a gained hotword, every configured word encoding against the real
  vocab (sherpa's stderr), and on the real model a synthetic "LiveKit" clip
  greedy misses and the combination gets.
- `tests/test_voice_no_audio.py` — a participant with no audio reported once
  after the grace, never when audio arrived, timed from the join, and judged
  afresh after a rejoin.
- `web/src/lib/voiceIndicator.test.ts` (vitest) — the pill never says "Say
  'Lloyd'" while the mic is not live, the precedence, and the named mic
  errors.
- `tests/test_voice_inject_stream.py` — the endpoint's stream and its JSON
  fallback, the reminder in the model's text and not the chat's, thinking
  config, and the prewarm's prefix, debounce, switch and summarization skip,
  the three triggers and the admission rules (in flight, busy, per-trigger
  debounce).
- `tests/test_tts_output_shaping.py` — the shelves, WSOLA, and the drain loop:
  tail silence and playout wait at the end of a reply, clauses back to back
  with one end, a clause from before an interrupt never spoken.
- `tests/test_transcript_entries.py` — assistant rows carry their `turn_id`,
  in both writers.
- `tests/test_guardian_speak.py` — the spoken alert channel (unchanged).
- `tests/test_tts_bakeoff.py` — the bake-off harness: lossless LLM-paced
  tokens, the first-clause cut, and presence gated on sub-1 kHz energy.
- `tests/test_voice_stop_word.py` — the stop detector's arming contract, which is
  what keeps `_sync_stop_arming` from feeding the wake gate through Lloyd's voice.
- `tests/test_voice_turn_trend.py` — the latency row and its nightly p50/p90.

`scripts/voice/`: `replay.py` (the pipeline over WAVs; `compare-wake`) —
which replaces `scripts/ww_replay.py`, a replay of the retired per-utterance
sweep that would now measure an algorithm nothing runs —
`asr_eval.py` (WER and speed per backend on LibriSpeech, `--snr` for noise),
`vad_eval.py` (the VAD bake-off above: `build` the streams, `run` Silero,
FireRed and TEN through the segmenter, `gate` the cutoffs through Smart Turn
and the hold, `export-firered` from a scratch venv),
`tts_bakeoff.py` (TTS candidates: TTFB, live-text TTFA, RTF, presence, WER,
speaker similarity — see "TTS bake-off 2026-09-24"),
`hotword_eval.py` with its corpus builder `synth_hotword_corpus.py` (the
Parakeet hotword measurements above; re-run it before adding a word — only
terms that measure a gain belong in `livekit.stt.hotwords`)
and `e2e_voice.py` — a real LiveKit room, a canary backend on 18180/18600
under a scratch HOME, a second worker on the `e2e-` prefix, and a synthetic
participant that talks and times the replies. Nothing it runs touches live
sessions, but its turns run on the live primary: pause the pool first, and do
not run it beside a primary benchmark. Since 2026-09-24 it also talks OVER
Lloyd — a barge-in mid-reply (the counting must stop within 1.5 s and the new
question be answered) and a "Yeah." mid-reply (the reply must carry on) — its
third line is a remark to nobody inside the open conversation (the addressee
judge must reject it), and it prints the worker's `[latency]` breakdowns.

## History

**2026-10-12 — the interruption that queued, and the prefix that was cold.**
One morning's exchange: "Yeah, that's great." over Lloyd was taken for a
request, cut him off and became a turn; that turn finished the interrupted
answer (629 characters) because its note said only what had been heard; and
"give me a full systems check", said 2 s later while that turn ran a tool in
silence, queued behind it for 14.8 s — barge-in existed only while audio
played. Landed as one commit: a new spoken request cancels the running spoken
turn, audible or silent, never a typed one; the backchannel vocabulary
widened and made phrase-aware; the interruption note tells the model not to
finish the reply; `get_queue_state` reports `cancelling` ("Barge-in"). Then,
from reading DuplexCascade against this loop: the prewarm fired only on a
wake, so follow-ups inside the conversation paid the pool's eviction (an
88 k-token prefill, 7.6–15.6 s) in front of the listener; the worker now
prewarms on speech onset and keeps the prefix warm while the conversation is
open ("Prewarm"). Full duplex itself was assessed and not built: the paper's
own latencies are not better than this loop's, and its one applicable idea is
the resident prefix.

**2026-09-24 — a conversation, not a command line.** Measured seams
(`[latency]`), parallel post-VAD stages, an earlier first clause, progress
lines and a thinking sound for tool turns, a notice for a queued turn, typed
turns spoken through a session tap, backchannels that are not turns, full
duplex (half-duplex off, barge-in on: pause, decide, resume or stop, own voice
rejected, what was heard told to the next turn), conversation mode with a djev
addressee judge, and CAM++ in place of Resemblyzer. The plan and the research
behind it are the sections above: "Conversation mode", "Barge-in", "Prewarm".

**2026-09-17 — the rework.** A review measured what the pipeline did and found
it barely working: 5 wake fires in 949 utterances since 2026-08-22, no spoken
follow-up ever injected, STT at 2.76 s on sub-second clips, and replies
spoken only after a full rewrite and a poll. The hearing half moved into
`agent-services/voice/` (Silero, the wake word fed continuously, Smart Turn,
Parakeet, the transcript wake path) and the speaking half became a stream
(`/api/voice/inject` SSE, clause segmentation, the reminder, thinking off,
prewarm). Measured end to end through a real room afterwards: 5 of 5 scripted
exchanges right, 1.5–2.3 s from the end of speech to the first sound of the
answer on a warm session, the "Listening" state shown ~1.9 s *before* the
sentence ended, and a cold first turn cut from 4.5 s to 1.8 s by the prewarm
and an eagerly loaded speaker encoder. Two lessons worth keeping: the wake-word
models were the weak link all along (the transcript path now carries recall,
40 of 48 against 17–23), and installing `silero-vad` into `.venvs/lloyd`
silently replaced its torch (see `SETUP.md`).

**Until 2026-09-06 the pace and the presence band were both wrong**, and only
one of them was known. `speed` had been configured since the clone shipped and
was inert on the only path voice mode uses; the hollowness was assumed to be a
bad reference clip until it was measured against built-in voices and a second
source video and turned out to be the vocoder.

**Until roughly 2026-08 this was a different system entirely**, and the retired
design is worth recording because its parts still turn up in logs and old
notes. A standalone pipeline lived outside the repo at
`~/Projects/lloyd-services/`: `voice_pipeline.py` (openWakeWord, Silero VAD,
Whisper via onnxruntime-gpu, Resemblyzer speaker ID) and `voice_mode.py` (an
HTTP API on `:8092` with `/v1/status`, `/v1/say`, `/v1/voice/toggle`), plus
`voice_services.py`, a FastMCP server on `:8094` running as `lloyd-voice-mcp`
inside a distrobox. Audio arrived either from a local microphone via
`sounddevice` or from a browser over a `WebSocketAudioServer` on `:8095`, and
recognised transcripts were POSTed to the OpenClaw gateway's `/hooks/wake`
webhook. The frontend was `VoicePanel.tsx` + `useVoiceStream.ts`.

None of that exists now. The gateway and the distrobox are gone; phase 8b
retired the `voice_mode` daemon path — the `:8092` proxy, the
`_VOICE_ACTIVE_SESSION` override, the `_TTS_ENABLED` flag and the
`/api/voice/{status,toggle,say,…}` routes — in favour of the worker calling
`/api/voice/inject` with an explicit session key and publishing TTS as a
LiveKit track. Two pieces survived the move rather than being rewritten:
openWakeWord (as `AcousticWakeWord` in the worker until the 2026-09-17 rework
moved it to `voice/wake.py`), and the Resemblyzer speaker identifier, ported to
`agent-services/speaker_id.py` and still carrying the legacy anchor-matching
heuristic. Silero VAD did not survive that move — the segmenter was
energy-based from then until 2026-09-17, which is what the rework undid. The
retired design also left stale references: `agent-services/docs/services.md`
still lists the old port 8092 and port 8094 services and their `voice_mode.py` /
`voice_services.py` scripts, and `agent-services/docs/voice-mode-integration.md`
describes the OpenClaw bridge. The current voice pipeline is the LiveKit worker
described above; both documents are history, not operating reference.

## Review log

- 2026-12-24 — **stale**, corrected in place. Verified the configured LiveKit,
  TTS, VAD, turn-detection, conversation, barge-in and voiceprint values and
  the cited worker constants against the checkout; `VoiceRoom` still handles
  only `wake_state` data messages. Corrected the TTS failure path and Timers
  row to state that fallback retry is conditional on the currently empty
  `livekit.tts.fallback_url`, and replaced the claim that only one stale voice
  reference remains with the two stale documentation files actually present.
- 2026-10-12 — a targeted pass, not a full one: the sections touched today
  ("Barge-in", "Prewarm", the gate's steps 6 and 9, the round trip's step 3,
  the config table, the tests list) were rewritten against the tree as
  landed, and the numbers in them are from that morning's `server.err`,
  worker log and `voice/turns.jsonl`. Re-measured in passing and left as
  stated elsewhere in the doc: the prompt is now 88 k tokens for a long voice
  session (the thinking section's "77 k chars, prefix warm" is the
  2026-09-17 system prompt alone), and the warm first token was 1.1 s on
  2026-10-12 against the ~600 ms the speculative-generation section quotes
  from 2026-09-24 — a shared engine under four worker turns, not a regression
  to chase in this doc. The 2026-09-24 entry below remains the last full
  check of every path and constant.
- 2026-09-24 — **current.** Checked every path, config key, constant, test name
  and named symbol in the doc against the tree (all 76 backticked filenames, the
  whole `livekit:` and `guardian.voice:` blocks, `POLL_INTERVAL`/`_IDLE_GRACE_SECONDS`/
  `NO_AUDIO_WARN_S`/8501/`_PREWARM_DEBOUNCE_S`, the nine tests it cites, and the
  live routes). Corrected: the two launcher paths in the process table (they are
  `agent-services/bin/…`; there is no repo-root `bin/`), "Display only" for
  streaming partials (no consumer exists at either end — `VoiceRoom` handles
  only `wake_state`), and "the secondary rewrite" on the surviving poller path
  (it resolves to the primary while `secondary_enabled: false`). Added the
  `TTS_LAZY_LOAD` boot behaviour and the 120 s serial-read consequence, which
  the TTS-server section predated. Filed #1444 (wake-miss corpus writes to
  `~/.lloyd/ww_diag`, outside the data root), #1445 (the spoken rewrite now runs
  on the primary), #1446 (the eager-load knob lives only in `agent-tts.conf`),
  #1447 (GPU placement comments contradict their own pins).
- 2026-09-24 — #1446 landed the same day it was filed. `start-qwen3-tts.sh` now
  defaults `TTS_LAZY_LOAD` to `false` through `${TTS_LAZY_LOAD:-false}` and
  carries the reason in its own comments, so the launcher is the definition and
  the conf's `environment=` is the override; "lives only in `agent-tts.conf`"
  above describes the tree before that fix. Pinned by
  `tests/test_qwen3_tts_launcher.py` and `tests/test_voice_doc_claims.py`.
- 2026-09-24 — #1444 landed: the wake-miss corpus is now `<data root>/ww_diag/`
  (live: `~/lloyd-data/ww_diag/`), resolved by `app.ww_diag` for the worker that
  writes it and for all four scripts that read it, so the hourly data snapshot
  covers it, `protected_paths` refuses an `rm -r` over it the way it refuses one
  over `voice_profiles`, and a gate round writes its own copy instead of
  appending through its home's dot-directory into the live one. Pinned by
  `tests/test_data_home.py` and `tests/test_protected_paths.py`.
- 2026-10-24 — reviewed against `281fe0ee`: **stale**, corrected in place. The
  acoustic stop word is wired and on (`888845f9`, `_sync_stop_arming`), not
  "`enabled: false` until the worker wires it"; `RoomBridge.anchor_threshold`'s
  default is 0.25, so only `continuation_seconds` still disagrees with config;
  the room corpus paths are `~/lloyd-data/ww_diag`, not `~/.lloyd/`; a built-in
  voice is no escape hatch (`invalid_voice`/400, verified on port `:8090`), and the
  room's engine lists voices at `/v1/audio/voices`; a missing end-of-turn model
  is a boot error rather than a fail-open, and turn-1-mini — the configured
  detector — has no restore route, so it is in the rebuild table now. Module
  table, latency-row destination and a doubled test bullet also fixed.
