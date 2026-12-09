# #5028 fact-extraction grounding: OLD vs NEW prompt replay (2026-12-09) — REJECTED

**Verdict: the NEW prompt is not shipped.** It removed every inferred user-trait fact the
OLD prompt produced, but it also dropped grounded, durable facts the OLD prompt found in 14
of 53 windows, and the item's rule is that the new prompt ships only if it loses none.
`app/secondary_models.py` `_FACT_EXTRACTION_PROMPT` is unchanged.

## What was compared

- **OLD**: the shipped prompt ("extract 3-5 durable facts", preferences first, no
  grounding rule).
- **NEW**: the same prompt with the quota replaced by "There is no quota: return each fact
  that qualifies, however many or few, and never pad the list", `NONE` kept, plus the
  grounding paragraph adapted from hermes-agent `agent/background_review.py`
  (`_MEMORY_ROUTING_BLOCK`, MIT): extract only facts grounded in a user message or a
  reported tool result; never infer traits, skill level, role, mood or preferences from
  topic, tone or tools; never turn a one-off request into a standing preference unless
  marked general ("always", "from now on", "remember") or a standing like/dislike; if
  unsure, leave it out.

## Method

- Call path: `app.secondary_models._sync_secondary_fact_extraction(transcript)`, the
  function `app/post_capture.py` runs in an executor, with only the module's
  `_FACT_EXTRACTION_PROMPT` swapped and `_record_manifest` stubbed. It returns parsed
  facts and writes nothing; no fact reached any store.
- Endpoint: job `facts` resolves to the `secondary` alias, which `secondary_enabled: false`
  routes to the primary: `http://127.0.0.1:8096/v1/chat/completions`, model
  `Qwen3.8-Flash-Next-nvfp4` (temperature 0.1, 400 max tokens, thinking off), under the
  shared engine lock.
- Corpus: the 45 most recent user sessions (`sessions_io.is_user_session`: 27 `browser`,
  18 `mission-control`) with at least 2 human user messages — the whole store holds only 34
  user sessions that clear the production gate of 3, so the floor was lowered to reach 40+. Each session was replayed the way
  `_extract_facts_past_watermark` walks it: `_build_fact_transcript` windows from the
  watermark, up to 3 windows per session — **53 windows**, 2026-10-01 .. 2026-12-08.
- Labels (hand-judged against the window text, strict): **grounded-durable** (a user
  statement, decision, convention, system state or gotcha the window states),
  **grounded-transient** (true but a record of this session: a file written, a byte count,
  a request made), **inferred/one-off** (a user trait or preference the window does not
  state, a one-off request recorded as a fact, or a claim the window does not support).

## Numbers

| | OLD | NEW |
|---|---|---|
| facts | 144 | 132 |
| facts per session (45) | 3.20 | 2.93 |
| facts per window (53) | 2.72 | 2.49 |
| windows answering `NONE` | 4 | 11 |
| inferred user-trait/preference facts | 8 (5.6%) | 0 (0%) |
| one-off requests recorded as facts | 0 | 3 (2.3%) |
| claims the window contradicts | ≥1 found | none found (not exhaustive) |

OLD's inferred preference facts, all framed as `[User]` habits the user never stated:
"prefers re-verification of transcript details before committing", "stores video summaries
under knowledge/video-summaries/", "uses a git-tracked vault for research notes", "prefers
extracting YouTube transcripts to identify highlights", "stores research notes with
metadata", "uses a knowledge vault at knowledge/papers/", "stores paper highlights in
knowledge/ai-agents/", "prefers verified numbers from paper text over spoken figures" — each
was the assistant's own behaviour in that session. OLD also asserted a package install that
the window shows only as a `sudo pacman` command proposed for Alan to run. NEW produced none
of these; its three one-off facts were "Requested YouTube transcript highlights", "Requested
capture of the analysis", "Requested and received a dossier PDF".

## The grounded facts NEW lost (why it is rejected)

Grounded-durable OLD facts with no equivalent in NEW's output for the same window (nor in an
earlier window of the same session), each checked against the window text:

1. Bash appends into the vault are refused; `vault_write` with `mode: append` is the
   sanctioned writer (two windows, NEW answered `NONE` in one).
2. The ArtCraft sync is done by `sync.sh`.
3. Skill-index descriptions are granted by 30-day use rank; the tail stays names-only.
4. The Raven project is C/C++20 with a Rust PE reader, built with CMake.
5. The Zoom download needs the "Select files to download" modal and a manual confirm of the
   system save dialog; the monthly RSSC recording links come from one named sender.
6. Zoom's file tree selects only with a keyboard grab (Space), not a click; the button reads
   "Download (1)", not "Download".
7. The transcript pipeline writes `.txt` + `.json` to `~/lloyd-data/_pipeline/tmp/`; video
   notes carry `video_id` front matter (NEW answered `NONE`).
8. `yt-dlp --skip-download --print duration` is how a video's length is verified.
9. Paper notes from videos are written by the `youtube-digest` worker with `digest: full`
   (NEW answered `NONE`).
10. A 0-hit grep needs a positive control before it is read as a gap.
11. The Strata engine benchmarks (~90-100 tok/s decode, ~2,500 tok/s prefill on one 4090)
    and the reviewer's do-not-install verdict.
12. Lloyd has two subagent profiles, and `read-only` names no tool list so it cannot drift
    from the deny list (NEW answered `NONE`).
13. The user's own statement that the angle is synthetic industrial datasets for testing an
    industrial assistant (NEW answered `NONE`).

The pattern: NEW kept literal, specific facts and dropped generalisations and gotchas a
window states once. Seven windows went from facts to `NONE`; five of them held a grounded,
durable fact found nowhere else in the session, which is where "if unsure, leave it out"
bites.

## A second sample: the noise floor, and a variant

The same 53 windows were replayed again with OLD (a second sample) and with a variant, V2:
the NEW text minus "if unsure, leave it out" and "never pad the list", plus one sentence —
"A system fact, convention or gotcha the transcript states is grounded and belongs in the
list."

| | OLD | OLD again | NEW | V2 |
|---|---|---|---|---|
| facts | 144 | 140 | 132 | 185 |
| windows answering `NONE` | 4 | 5 | 11 | 4 |

- **The rule cannot be met even by OLD against itself.** OLD's second sample dropped
  grounded facts its first sample found in at least five of the fourteen loss windows
  above (the Zoom save-dialog gotcha, the `youtube-digest` worker, the positive-control
  rule, the do-not-install verdict, and the user's synthetic-datasets statement, which
  went to `NONE`). At temperature 0.1 a per-fact "loses nothing" comparison measures
  sampling as much as the prompt; a future comparison needs several samples per prompt
  and a union, not one draw each.
- **V2 recovered most of NEW's losses** (the vault-writer rule, the skill-index rank rule,
  both Zoom gotchas, the `yt-dlp` check, the subagent profiles, the synthetic-datasets
  statement) and, like NEW, produced none of OLD's inferred `[User]` preferences on the
  three windows that carried them. It still missed five grounded facts OLD found (the
  `sync.sh` convention, Raven's C/C++20 + CMake, the `youtube-digest` worker, the
  positive-control rule, the Strata benchmarks), it recorded more one-off requests as
  facts ("Requested ...", five on the windows checked), and on one window it extracted a
  meeting recording's link and passcode as facts. It was not fully labelled, so it is a
  candidate, not a result.

## Follow-up worth a new item

V2 plus two Skip lines — "requests the user made in this session" and "credentials,
passcodes, tokens and share links" — measured with three samples per prompt and a union,
over the same windows with the same full labelling pass. The replay harness used here is
reusable for it.
