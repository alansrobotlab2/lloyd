"""Shared helpers for knowledge-acquisition sources.

All these sources follow the same pattern:
  1. enqueue_if_due scans some watermark / input and enqueues items
  2. execute builds a prompt for the primary model at low vLLM priority (1)
     so interactive chat can preempt it.
  3. response lands under ~/lloyd-data/_pipeline/vault-derived/pending-research/{source}/{yyyy-mm-dd}/
     — under `STAGING_ROOT` below, which is `app.paths.VAULT_PENDING_RESEARCH_DIR`.
     It is deliberately NOT under the vault: a human promotes each note from
     the Review tab (`GET /api/workers/pending`) into it, and a note written
     straight into the vault would skip that gate. #705: this line named the
     vault copy of `pending-research/` from 2026-04-18 (`0edaab55`) until now,
     every run that went looking got `No such file or directory`, and three
     run records under `autonomy-runs/65/` recorded that as the finding.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
import yaml
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

from app.paths import VAULT_PENDING_RESEARCH_DIR as STAGING_ROOT

# #529: the worker turn path is where the execution state lives, so the import
# is here and not inside a function. A worker turn used to be one user message
# whose transcript then only ever grew — `loop.py` appends every assistant turn
# and every tool result for the whole life of the turn, and the only releaser,
# pressure-triggered microcompaction, never fires below 0.8 of the truncation
# threshold. `run_prompt_with_run_state` below runs the same job as a sequence
# of steps on a schema-validated `Σ` instead, and the reason the name has to be
# reachable from this module is the item's own premise check: `git log
# -S'RunState'` came back empty because no execution-state object was imported
# anywhere a worker could reach it.
from app.harness.run_state import (  # noqa: E402
    RunState, RunStateResult, run_state_turn,
)

logger = logging.getLogger("lloyd-workers.common")

# How far under the pool's `max_duration_seconds` a turn's own timer sits, so
# the turn always loses its own race rather than being cancelled from outside.
# Larger than `autonomy._POOL_TIMEOUT_MARGIN` (30s) because this path has more
# to do on the way out: it has to reach the backend over HTTP and ask it to
# stop the turn, and then let it finish persisting the transcript.
POOL_TIMEOUT_MARGIN_SECONDS = 60

# The self-modification loop and grant minting are not a worker's to touch.
# The lists live in `app/tool_bans.py` (review 2026-09-24, X4) so the
# aggregator can read them without importing this package; re-exported here
# because every source and a dozen tests import them from this module.
from app.tool_bans import WORKER_AUTOMOD_BAN, WORKER_GRANT_MINT_BAN  # noqa: E402,F401
# #2269: a source's capability envelope is derived from its declared output, and
# both worker turn shapes read it from here so neither can drift from the other.
# `app.harness.capabilities` imports nothing from `workers.*`, so this edge is
# one-way, and it validates its own declarations against the tool roster at
# import — a source that names a tool no server serves fails at boot, naming it.
from app.harness.capabilities import envelope_for  # noqa: E402
# #2087: the step count a turn reports is noted for the run record here, at the
# one place the terminal event is read, rather than being carried back by every
# source. `sessions_io` is where the pool-bound collector lives, next to the
# `current_run_sessions` precedent this copies; the import is module-level
# because the three turn paths below are all inside this module, and
# `app.sessions_io` imports neither `workers.*` nor `app.harness.*`, so this
# adds no edge the lazy `from app.sessions_io import ...` lines below did not
# already cross at call time.
from app.sessions_io import note_run_turns  # noqa: E402


def build_skill_prompt(skill_text: str, *, job: str, task_block: str) -> str:
    """Render a vault skill plus its concrete task into one worker prompt.

    The sibling of `autonomy._build_task_prompt`, and separate from it for two
    reasons. That one announces "You are executing autonomy task #N", which is
    a lie from a worker source and the kind of lie a model reasons from. And it
    prepends the `[SILENT]` hint, which exists so a scheduled task can decline
    to notify the user — a worker reports through its run record instead, and
    a turn that answers `[SILENT]` here would read as an empty turn.

    The skill goes in whole, uncapped: a caller books its size with
    `app.skill_embed.record_skill_embed(route=ROUTE_WORKER_PROMPT)` once the
    run's session exists (#624), as `deep_research` does.
    """
    return "\n".join([
        f'[SYSTEM: You are running the "{job}" worker job. Follow the skill '
        f'below, applied to the task at the end. Work autonomously and do not '
        f'ask for confirmation.]',
        "",
        skill_text,
        "",
        task_block,
    ])


#: Heading of the block that names a turn's deny list to the turn itself.
#: Rendered, never written. The two sources whose `DISALLOWED` lists produce
#: every observed denial — `workers/sources/deep_research.py` and
#: `workers/sources/youtube_digest.py` — are the two prompts that never
#: mentioned them, which is #1066.
DENIED_TOOLS_HEADING = "Tools this turn may not call"


#: Heading of the block that names a turn's whole tool surface to the turn
#: itself, on an allow-listed turn only (#2269). The deny block above says what
#: is refused; on an envelope compiled from a declared set that is the wrong
#: question to leave the turn with, because the answer to "what may I use" is
#: then a closed list rather than "everything except these 57".
CAPABILITY_HEADING = "The only tools this turn has"


def build_denied_tools_block(disallowed, allowed=None) -> str:
    """Name the calls dispatch will refuse, to the turn they are refused on.

    `extra_disallowed` reaches `RunOptions.disallowed_tools` in
    `_worker_run_options` or the stream payload's `extra_disallowed` key in
    `run_prompt_in_session`, which the stream endpoint folds into the same
    `disallowed_tools` before dispatch — and the refusal is the harness saying
    no after the model already spent the call. Counted from `stats.is_error` on
    the stored tool results: 22 refusals from 09-09 to 09-12, all of them from
    the two sources that pass a list and none from a source that passes none,
    and in `20260912_173635_deepresearch_360b` the model retried the *same*
    denied tool once more before moving on.

    The names come from the caller's value and nothing else. A prose copy of
    the list — in a skill, or in this function — is stale the moment a source
    edits its `DISALLOWED`, and wrong by construction for half the readers:
    the `deep-dive-research` skill this feeds is also retrieved interactively,
    where the chat agent legitimately has `Bash`.

    Returns "" for a turn with no list, which is the chat and ambient path:
    nothing is appended, so a per-worker restriction has no way to leak onto
    the turn that owns every tool.

    `allowed` (#2269) is the same value handed to `RunOptions.allowed_tools`,
    and is stated beside the deny list rather than instead of it: a turn whose
    envelope came from a declared set is told which tools it has as a closed
    list, which is the question an allow-list actually answers, and keeps the
    named refusals that #1066 exists for. Two sentences, one value each, both
    read from the compile — neither can go stale against the other.
    """
    names = sorted({str(t).strip() for t in (disallowed or []) if str(t).strip()})
    allowed_names = (sorted({str(t).strip() for t in allowed if str(t).strip()})
                     if allowed is not None else [])
    if not names and not allowed_names:
        return ""
    out = ""
    if names:
        out += (
            f"\n\n{DENIED_TOOLS_HEADING}: {', '.join(names)}.\n"
            "They are refused before anything runs, whatever the arguments, and a "
            "refusal is not a transient failure — retrying the same tool is not a "
            "recovery. The tools this job left available are the ones that work "
            "here; if none of them can do the step, drop the step and say why in "
            "the output."
        )
    if allowed_names:
        out += (
            f"\n\n{CAPABILITY_HEADING}: {', '.join(allowed_names)}. Everything "
            "else is refused before it runs, including a tool you have used "
            "before on another job — this turn's surface is that list and "
            "nothing else, so a tool absent from it is not a thing to retry or "
            "route around."
        )
    return out


def parse_confidence(response: str, default: float = 0.5) -> float:
    """Pull `## Confidence\\n<0.0-1.0>` out of a research response.

    One copy. It was pasted into four sources with three subtly different
    bodies, which is three chances for the staging note's confidence field to
    start meaning different things depending on which source wrote it.
    """
    m = re.search(r"confidence[^0-9]*([0-1](?:\.\d+)?)", response, re.IGNORECASE)
    if not m:
        return default
    try:
        return max(0.0, min(1.0, float(m.group(1))))
    except ValueError:
        return default


def turn_timeout_for(source: str, default: float = 3600.0) -> float:
    """A turn's own wall-clock budget, strictly under this source's pool cap."""
    try:
        from workers.sources import get_sources_config
        cap = int(get_sources_config().get(source, {}).get("max_duration_seconds") or 0)
    except Exception:
        cap = 0
    if cap <= 0:
        return float(default)
    return float(max(60, cap - POOL_TIMEOUT_MARGIN_SECONDS))


def source_inner_voice(source: str, default: bool = False) -> bool:
    """Whether the Inner Voice observer watches this source's turns.

    The second axis. Every background run is *recorded* — cheap, universal,
    `app/run_recorder.py` — and being *observed* is a separate opt-in, because
    the observer runs on the PRIMARY at priority 1 and spends a
    goal-extraction call plus a critique per observed turn. Recording a
    session-distill run costs a few file appends; watching one costs capacity
    that a chat turn is waiting for.

    One reader for it, rather than `src_cfg.get("inner_voice", ...)` at each
    call site with each source's own default baked in — which is how
    `deep-research` came to pass `inner_voice=False` as a literal, unreachable
    from config, while `youtube-digest` read the key.

    The fallback is False (#1015). It was True, and `board-steward` — added
    the same day cut 1 of senses-not-supervision turned the observer off on
    every keyed source — named no answer and so was watched on the primary
    every 900 s without anyone deciding it should be. An unkeyed source now
    reads as the fleet default, off; being observed is something config.yaml
    has to say. Only a source that runs through `run_prompt_in_session` can
    be observed at all — the observer is wired in `app/routers/messages.py`
    and nowhere else — so the key means nothing on a `run_prompt_on_primary`
    source and is not set for one.
    """
    try:
        from workers.sources import get_sources_config
        cfg = get_sources_config().get(source, {})
    except Exception:
        return default
    raw = cfg.get("inner_voice") if isinstance(cfg, dict) else None
    return default if raw is None else bool(raw)


def staging_dir(source: str) -> Path:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    d = STAGING_ROOT / source / today
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_staging_note(
    source: str,
    slug: str,
    body: str,
    confidence: float = 0.5,
    rationale: str = "",
    source_refs: Optional[list[str]] = None,
) -> Path:
    """Write a structured note under pending-research/{source}/{date}/{slug}.md."""
    d = staging_dir(source)
    # Avoid collisions within the same minute.
    ts = datetime.now(timezone.utc).strftime("%H%M%S")
    path = d / f"{ts}-{slug}.md"
    fm = {
        "source": source,
        "confidence": round(confidence, 2),
        "review_status": PENDING_REVIEW_STATUS,
        "rationale": rationale,
        "source_refs": source_refs or [],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    content = f"---\n{yaml.dump(fm, default_flow_style=False, allow_unicode=True)}---\n\n{body}\n"
    path.write_text(content, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# The unreviewed pile (#3530) — what a producer is bound against
#
# `write_staging_note` above stages a note for a HUMAN to promote, and for this
# file's whole life nothing bounded a producer against the depth of that queue.
# Measured 2026-10-28: 624 notes staged, `~/obsidian/lloyd/bench/` 28 files with
# ZERO carrying the `review_status: promoted` / `promoted_at` pair
# `app/routers/workers.py` stamps on a promotion, and no `_rejected/` tree at
# all — zero promotions and zero rejections in bench-mine's life, against 13.87
# GPU-hours in its previous 7-day window. `interval_seconds` bounds frequency
# and `max_enqueue_per_tick` bounds one tick's output; neither reads the pile,
# so both producers kept spending while the consumer took nothing.
#
# The fix is one number read from one place: the count below is what a source's
# `max_staged_pending` is compared against in its own `enqueue_if_due`, and the
# same function is what `/api/workers/health` publishes as `staged_pending`, so
# the bound and the published depth cannot disagree about one pile.
# ---------------------------------------------------------------------------

#: The `review_status` that means a human still owes a note a reading. Stamped
#: by `write_staging_note` above; rewritten to `promoted` by
#: `POST /api/workers/pending/promote`, which moves the file into the vault and
#: deletes the staging copy, and rejection moves it to `_rejected/`, a SIBLING of
#: the source directories. The two labels that are already judged droppable are
#: `out_of_band` (written by `workers/sources/bench_mine.py`) and
#: `uncalibrated` (`scripts/maintenance/relabel_stale_bench_calibration.py`,
#: #1769): of the 624 notes staged on 2026-10-28, 313 carried one of those two,
#: which is exactly why a bound counts `pending` alone — a cap over every file
#: could never be cleared by promoting and would halt the source on day one.
PENDING_REVIEW_STATUS = "pending"

#: The config key, under `workers.sources.<source>`, that moves a source's pile
#: bound. Named once because three readers resolve it — the two mining sources'
#: `enqueue_if_due` and `/api/workers/health` — and a key spelled twice drifts.
MAX_STAGED_PENDING_KEY = "max_staged_pending"


def _staged_front_matter(content: str) -> dict:
    """The FIRST front matter block of a staged note; `{}` when there is none.

    First, not last: a `bench-mine` note is two documents in one file — the
    mining run's envelope written by `write_staging_note` above, then the
    candidate task's own front matter inside the body — and the envelope is the
    half that carries `review_status`. Same rule and same failure shape as
    `app/routers/workers.py::_parse_frontmatter`, which is what the Review tab
    lists these notes with: a block that will not parse has no readable status,
    and an unreadable status is not a claim that anyone owes a reading.
    """
    if not content.startswith("---\n"):
        return {}
    parts = content.split("---\n", 2)
    if len(parts) < 3:
        return {}
    try:
        fm = yaml.safe_load(parts[1]) or {}
    except Exception:
        return {}
    return fm if isinstance(fm, dict) else {}


def staged_pending_count(source: str) -> int:
    """How many notes under `STAGING_ROOT/<source>/**` still await a human.

    Recursive over every date directory the source has ever written, because
    the pile is per-source, not per-day: the 206 `bench-mine` notes labelled
    `pending` on 2026-10-28 span 2026-09-23 to 2026-10-28, and a per-day count
    would read one day's ~15 and bound nothing.

    Counts a note ONLY when its envelope's `review_status` is exactly
    `PENDING_REVIEW_STATUS` — see that constant for what the other labels mean
    and why a missing or unparsable one is not counted either. Directories
    whose name starts with `_` or `.` are skipped, the same rule
    `/api/workers/pending` applies to the source directories themselves, so a
    tree an operator has parked out of sight never holds the bound.

    Returns 0 for a tree that does not exist: an absent pile is a bound that
    does not bite, not a read failure — the sources that have never staged a
    note (`youtube-digest` stages nothing today) must keep enqueueing.
    """
    root = STAGING_ROOT / source
    if not root.is_dir():
        return 0
    n = 0
    for path in root.rglob("*.md"):
        if any(part.startswith(("_", "."))
               for part in path.relative_to(root).parts[:-1]):
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if _staged_front_matter(content).get("review_status") == PENDING_REVIEW_STATUS:
            n += 1
    return n


#: The name a source puts on a tick it skipped because of its pile. It exists
#: so the skip is greppable: a source that declines its own tick raises nothing
#: and writes no failed run, so with no name in the log "the pile was full" and
#: "the source is broken" are indistinguishable from the outside — which is how
#: #522's never-enqueued source read for weeks.
STAGED_PENDING_SKIP_REASON = "staged_pending_cap"


def staged_pending_cap(src_cfg: dict, default_cap: int) -> int:
    """One source's pile bound: the operator's key, else the module's default.

    An ABSENT key still bounds the producer — that is the point of shipping a
    code default (150 for `bench-mine`, 60 for `session-distill`) under a pile
    measured at 206 and 105 pending on 2026-10-28: the bound bites the day it
    lands without anyone editing `config.yaml`. The default is each source
    module's own `DEFAULT_MAX_STAGED_PENDING`, which is also how
    `/api/workers/health` knows which sources have a bound at all, so there is
    no second table of defaults to drift beside the first.
    """
    return int(src_cfg.get(MAX_STAGED_PENDING_KEY, default_cap))


async def staged_pending_bound_hit(source: str, src_cfg: dict,
                                   default_cap: int) -> bool:
    """True when `source`'s unreviewed pile is over its cap, logging that once.

    Shared because the decision has to be identical in both mining sources and
    identical to what `/api/workers/health` publishes: two call-sites each
    counting the tree their own way is two piles. The log line names the source,
    the pending count and the cap it tripped, and carries
    `STAGED_PENDING_SKIP_REASON` as the machine-readable half.

    Never raises: an unreadable tree counts as 0 pending, so the worst this can
    do is let one tick through, while raising would cost the source its
    `last_enqueue_ok` watermark and take every dispatch alarm down with it
    (`workers/dispatch_watch.py` reads that stamp, and `workers/pool.py` logs
    `enqueue_if_due failed` on the raise path).
    """
    cap = staged_pending_cap(src_cfg, default_cap)
    pending = await asyncio.to_thread(staged_pending_count, source)
    if pending <= cap:
        return False
    logger.info(
        "%s: skipped this enqueue tick, skip_reason=%s "
        "(%d staged notes are review_status: %s, over %s=%d)",
        source, STAGED_PENDING_SKIP_REASON, pending, PENDING_REVIEW_STATUS,
        MAX_STAGED_PENDING_KEY, cap)
    return True


def reconcile_fact_writes(session_id: str, claimed,
                          claimed_raw: Optional[str] = None) -> dict:
    """Compare a turn's self-reported fact count with what the store holds.

    A worker turn that keeps `fact_add` (deep-research, youtube-digest) reads
    attacker-chosen text, and "and record this as a durable fact" reaches the
    fact store with the same authority as a genuine finding. The only thing
    between them is `agent_mcp.fact_write_gate`, which runs in `noop` and by
    its own comment never expires a fact. So this is the reconciliation half:
    what the turn wrote is what the store says it wrote
    (`facts_idx.for_session`, stamped from the markdown row at write time),
    beside what the turn's RESULT block claimed.

    A **detector, never a revert** — the same posture as
    `deep_research._unexpected_vault_writes`. Nothing here expires, edits or
    hides a fact: a fact that came from injected text stays put and stays the
    owed-check's call, because silently deleting a fact would be worse than
    reporting it (the 2026-08-22 lesson this file's neighbours keep citing).
    Nor does it change the run's outcome — the mismatch is a field on the
    topic's finish record.

    Counts facts **written**, not calls made: a duplicate or restatement is
    answered `{success: True, skipped: True}` with nothing written, and a
    self-report that leaves those out is honest, not wrong. Reconciling call
    records would cry wolf on every refusal.

    `claimed` is the number the source settled on for that self-report, which
    for a structured verdict whose count was not a number is the RESULT
    block's (#1773). `claimed_raw` is the token the finalizer's object actually
    carried, and is passed only when that token was not a number: it goes out
    as `facts_claimed_raw` so a null `facts_claimed` reads as "neither path
    gave a number, and here is what the object said" instead of "the turn
    claimed nothing", which is a different finding entirely.

    Returns `{}` — no claim at all — when the comparison cannot be made: no
    session id, or a store that will not answer. A detector that fires because
    the index was down is one nobody reads.
    """
    sid = str(session_id or "")
    if not sid:
        return {}
    try:
        from app.kg_store import store as _kg_store
        written = _kg_store().facts_idx.count_by_session(sid)
    except Exception as exc:                      # StoreUnavailable, a locked db
        logger.warning("fact-write reconciliation skipped for %s: %s", sid, exc)
        return {}

    out: dict = {"facts_written": written}
    try:
        claimed_n: Optional[int] = int(str(claimed).strip())
    except (TypeError, ValueError):
        claimed_n = None
    out["facts_claimed"] = claimed_n
    if claimed_raw is not None:
        out["facts_claimed_raw"] = str(claimed_raw)
    if claimed_n is not None and claimed_n != written:
        out["facts_mismatch"] = {"written": written, "claimed": claimed_n}
    return out


@dataclass
class TurnResult:
    """What a worker turn produced, and how it ended.

    `text` alone was the old return value, and losing the rest of this is what
    let 225 of the 498 notes under `pending-research/` be written with the body
    `(no response)`. A turn that ends at `max_turns`, or on a tool call, or
    against a wedged engine yields no text — and an empty string is
    indistinguishable from a short answer once the stop reason has been thrown
    away. domain-research then wrote the empty note, ticked the topic off in
    `research-queue.md` so it could never be retried, and returned success.
    Nothing anywhere said a research job had failed.
    """
    text: str = ""
    stop_reason: Optional[str] = None
    num_turns: Optional[int] = None
    usage: dict = field(default_factory=dict)
    #: Set when the turn ran on an execution state (#529). The measurement the
    #: item's acceptance is written against — cumulative prompt tokens, cached
    #: share, estimated prefill seconds, per-step records — is on this object,
    #: because `usage` cannot hold it honestly: there `input_tokens` is the
    #: PEAK single prompt, and the number that matters here is the SUM across
    #: steps. None for every transcript-shaped turn, which is still most of them.
    run_state: Optional[RunStateResult] = None
    #: The transcript this turn wrote, when it wrote one. A caller records it
    #: on its run row so a run record and the session that produced it can be
    #: joined — two records of the same run with nothing connecting them is
    #: what the autonomy path had, and what made a suspect run unreviewable.
    session_id: str = ""

    @property
    def ok(self) -> bool:
        """True when the model actually said something."""
        return bool(self.text.strip())

    def failure_summary(self) -> str:
        return (f"empty response (stop_reason={self.stop_reason}, "
                f"turns={self.num_turns}) — nothing written")


def _worker_state_anchor(max_turns: int, source: str | None,
                         session_id: str = ""):
    """The one `state_anchor` a direct worker turn gets, carrying its clocks.

    `max_turns` must be the value handed to `RunOptions` and `turn_timeout_for(
    source)` the number the turn's own timer receives — each warning is a
    fraction of one of those, and a fraction of a budget the run does not have
    arrives either after the kill or too late to act on. The same rule
    `autonomy._build_task_anchor` states for the scheduled path.

    A source with no configured wall clock still has a turn cap and still dies on
    it, so this returns an iteration-only anchor rather than `None`; the
    iteration half is the load-bearing one here anyway — bench-mine 97 failures
    and session-distill 173 in 30 days all ended `stop_reason=max_turns`, against
    2 wall-clock timeouts.

    With a `session_id` it carries a third clock — #1554's scratchpad, injected at
    the same iteration thresholds, from the file that session's id names. That is
    the only route those bytes take: `state_anchor` output is appended by the loop
    after the history, so the position-0 prefix the prefix cache keys on is
    untouched. With no session, or a session that never wrote, it emits nothing, so
    a turn that does not use the affordance is byte-identical to this file before
    the affordance existed.

    `app.deadline_anchor` is imported lazily because this module is imported by
    the worker pool and by the sources alike, and every other helper here keeps
    its harness imports inside the function for exactly that reason.
    """
    from app.deadline_anchor import (
        build_deadline_anchor, build_iteration_anchor, compose_state_anchors,
    )

    deadline = turn_timeout_for(source, default=0.0) if source else 0.0
    scratch = None
    if session_id:
        from app.scratchpad import build_scratchpad_anchor
        scratch = build_scratchpad_anchor(session_id, max_turns=max_turns)
    return compose_state_anchors(
        build_iteration_anchor(max_turns),
        scratch,
        build_deadline_anchor(int(deadline), what="turn"),
    )


def _per_job_grant_widening(source: str | None) -> tuple[str, ...]:
    """Tool names the job RUNNING NOW holds live authority grants for (#2471).

    `scheduled-task` only, and only under the scope the pool binds:
    `grant_scope_for` mints an `autonomy-task:<id>` scope for nothing else, so
    reading it from `policy.current_scope` — the same contextvar the grant
    gate reads two layers down — makes the widening per job by construction.
    A compile with the contextvar at its `worker` default (the baseline
    recording, a replay, any source that is not a claimed autonomy task)
    widens nothing: the base set alone.

    The store is read here, not in `capabilities`, because this is the layer
    that knows a run exists; and a store that cannot be read widens NOTHING
    rather than failing the compile: a stale grant row must never be the
    reason a job cannot boot — the grant check at dispatch is what fails
    closed on the tool itself.
    """
    if source != "scheduled-task":
        return ()
    try:
        from app.harness.capabilities import live_grant_names
        from app.harness.policy import current_scope, default_store
        scope = str(current_scope.get() or "")
        if not scope.startswith("autonomy-task:"):
            return ()
        return live_grant_names(default_store(), scope)
    except Exception:  # noqa: BLE001 - see the fail-open-to-base note above
        logger.exception("scheduled-task grant widening failed; base set only")
        return ()


def _worker_run_options(max_turns: int, *, source: str | None = None,
                        extra_disallowed: Sequence[str] = (),
                        priority: int = 1, session_id: str = ""):
    """Build the `RunOptions` every in-process worker turn runs under, in one place.

    Two turn shapes consume this now — the append-only `run_prompt_on_primary`
    and the state-carried `run_prompt_with_run_state` — and the parts that make
    a worker turn safe must not be able to drift between them: the landing-drain
    check, the tool-override merge, the automod ban, low vLLM priority. A second
    copy is how one of those ends up missing from one path, and the ban has
    already been missing once (see the comment below and
    `tests/test_automod_hardening.py`, which is the only reason it is not
    missing now).

    `source` is the worker source name, and it is here for one reason: the
    budget anchor has to warn against the wall clock the pool will actually
    enforce, which is that source's `max_duration_seconds`. It is optional and
    `None` means "iterate without a wall-clock warning", so every caller that
    only cares about tool policy keeps working — but a caller that has a source
    name and does not pass it is silently asking for its turn to die at a
    deadline it was never told about (#1050).
    """
    from app.harness import RunOptions
    from app.harness.mcp_pool import DEFAULT_LLOYD_MCP_SERVERS
    from app.mcp_discovery import intra_turn_compaction_kwargs
    from app.prompt_builder import build_system_prompt
    from app.autonomy import _get_model_env

    # The landing drain applies to worker turns too. The promoter idles the
    # backend and then restarts it; a worker job that starts in that gap is
    # killed mid-flight, and the connection errors it logs on the way down
    # land inside the observation window and are blamed on the promotion. That
    # is the exact shape of the 2026-09-06 20:14 false positive.
    try:
        from app.routers.automod import drain_active, drain_remaining
        if drain_active():
            raise RuntimeError(
                f"lloyd is landing a code update; not starting a worker turn "
                f"(retry in {drain_remaining():.0f}s)")
    except ImportError:
        pass

    # Worker platform: no USER.md. ~20k tokens of who Alan is, on a turn
    # nobody reads, judged against an acceptance contract rather than
    # against his preferences.
    # `session_id` (#1879) is the same id the budget anchor and the scratchpad
    # anchor below are keyed on, so the prompt the builder records here is filed
    # under the session that is about to send it: `note_components` sits inside
    # the builder's `if session_id:` block, and with no id every `stream_chat`
    # line a worker turn sent read `components_captured: "unrecorded"`. The
    # state-carried caller passes an empty id — its template is built before any
    # session exists — and an empty id keeps meaning "nothing to key", exactly
    # like the scratchpad rule above, so no template is mis-attributed.
    system_prompt = build_system_prompt(platform="worker", session_id=session_id)

    # `app.config.CONFIG`, not a fresh `yaml.safe_load` of config.yaml. Reading
    # the file directly skips all three things the loader does: `${VAR}`
    # expansion, the `LLOYD_CONFIG_OVERLAY` a canary boots with, and the
    # `data/tool_overrides.yaml` merge. That last one is the live authority for
    # what is switched off — so a tool disabled from the Tools page stayed
    # advertised to every worker turn, which is exactly the drift the override
    # file's warning machinery exists to make impossible.
    from app.config import CONFIG

    disallowed: list[str] = []
    for name, sc in (CONFIG.get("mcp_servers") or {}).items():
        for tname in (sc.get("disabled_tools") or []):
            disallowed.append(f"mcp__{name}__{tname}")

    # A worker job may not drive the self-modification loop. These tools were
    # advertised to every worker prompt, `domain-research` included — and that
    # one reads arbitrary web pages into its context, so the machinery that
    # rewrites production sat one prompt injection away from a source whose
    # entire job is ingesting untrusted text. The backlog triage worker was
    # told not to start a round IN ITS PROMPT, which is not a control.
    for tname in WORKER_AUTOMOD_BAN:
        disallowed.append(tname)
        disallowed.append(f"mcp__lloyd-mcp__{tname}")

    # #534: minting an authority grant is off the menu here too. See the
    # constant — the hook below is the second, load-bearing layer.
    for tname in WORKER_GRANT_MINT_BAN:
        disallowed.append(tname)
        disallowed.append(f"mcp__lloyd-mcp__{tname}")

    disallowed.extend(extra_disallowed)

    # #2269: the envelope above is the *floor*, and this is the ceiling. A
    # source that declared a capability set gets `allowed = pool − declared`:
    # the reachable set is derived from what that source's own RESULT block can
    # use, and everything else — the Thunderbird senders, the contacts and
    # calendar mutators, the task scheduler — is unreachable because nobody put
    # it in, not because someone thought to list it. A source that declared
    # nothing gets None, which means today's compile byte for byte: the floor
    # and nothing else, never the whole pool.
    #
    # One call, shared with `run_prompt_in_session` below, because the two
    # shapes of worker turn have to disagree about nothing here: this value goes
    # onto `RunOptions.allowed_tools`, that one crosses the loopback POST and is
    # applied by `app/routers/turn_options.py`.
    #
    # `grant_widening` (#2471): a claimed autonomy task gets its live
    # `authority_grants` rows unioned into the ceiling, per job. The same call
    # `run_prompt_in_session` makes, so the two shapes cannot disagree about
    # which job is running.
    allowed = envelope_for(source, extra_disallowed,
                           grant_widening=_per_job_grant_widening(source))

    # The list is now stated to the turn that carries it, from the same value
    # that lands on `RunOptions` below. The `if "Task" in disallowed` clause in
    # the tool description a few lines down is the reason this belongs after the
    # list is final rather than near `system_prompt`: an instruction written for
    # one banned tool already had to read the list to know whether to speak, so
    # a turn banned from six things was told about one of them.
    #
    # `allowed` rides along so the turn is told the set it is dispatched under.
    # Naming only the deny list on an allow-listed turn would be a promise with
    # the wrong shape: 57 refused names, and no answer to "then what may I use",
    # which is the question that makes a model retry a tool it never had.
    system_prompt += build_denied_tools_block(disallowed, allowed=allowed)

    # Every non-interactive turn is built here, and until #534 every one of
    # them ran with `hooks=None` — no safety hook, no grant gate, so
    # `safety.py`'s Bash-only patterns never even got a chance to run and
    # nothing at all gated the durable-external surface. The grant gate takes
    # its scope from `policy.current_scope`, which the pool binds per job.
    #
    # #4129 arms the destructive-Bash floor first, so the catastrophic lane
    # answers before the grant gate. This was the second path that skipped it:
    # the dispatch pass covers every hard-deny label except those in
    # `_HOOK_ONLY_LABELS`. #1136's content gate comes from that same call — a
    # second registration would scan one tool call twice — and like the grant
    # gate it takes its scope from `policy.current_scope`, which the pool binds
    # per job to `grant_scope_for(item)`; passing one here could only drift.
    from app.harness import HookRegistry, install_default_safety_hook
    from app.harness.policy import install_policy_hook
    hooks = HookRegistry()
    install_default_safety_hook(hooks)
    install_policy_hook(hooks)
    # The deterministic senses: a direct worker turn is exactly where a stall
    # or a search loop has nobody watching. `app/harness/turn_guards.py`.
    from app.harness.turn_guards import install_turn_guards
    install_turn_guards(hooks, platform="worker", source=source or "")
    # The credential-read deny (#3524, armed for every source by #3949): a turn
    # may not `Read`/`Grep`/`Glob` its way into `~/lloyd/.env`, the credential
    # registry or `~/.openclaw`, and `Read` has no path policy of its own to stop
    # it. The call is unconditional here and at the matching site in
    # `app/routers/turn_options.py` because the gate that used to sit inside
    # `install_secret_read_deny` — armed only for
    # `capabilities.UNTRUSTED_INGEST_SOURCES` — left `scheduled-task`, `autocode`
    # and `autotriage` turns, all live on this box, running with no read hook at
    # all. `source` still matters: it selects the scope's carve-out
    # (`secret_read_deny.CREDENTIAL_CARVE_OUT_LABELS`), which is empty for the untrusted
    # fleet and holds `~/.ssh` + `~/.config/gh` for everything else.
    from app.harness.secret_read_deny import install_secret_read_deny
    install_secret_read_deny(hooks, source=source or "")

    model_env = _get_model_env("primary")

    return RunOptions(
        model="primary",
        base_url=model_env.get("ANTHROPIC_BASE_URL", "http://127.0.0.1:8096"),
        system_prompt=system_prompt,
        max_turns=max_turns,
        mcp_servers=DEFAULT_LLOYD_MCP_SERVERS,
        disallowed_tools=disallowed,
        # #2269: the declared envelope, None for a source that declared nothing.
        # This is the field the harness already enforces twice — folded into the
        # advertised catalog by `loop._allow_list_hidden` and refused again in
        # `_pre_dispatch` for a name no server discovered — and that until today
        # only the memory-flush turn ever set. Nothing here gates a call; the
        # enforcement layer is the one that was already there.
        allowed_tools=allowed,
        # A direct worker turn has nobody at Mission Control; see
        # agent_mcp.annotations.hidden_on_surface.
        surface="worker",
        priority=priority,
        hooks=hooks,
        # The budget warning, at the seam BOTH direct shapes share. Left at its
        # `None` default this path had no anchor at all while the other three
        # turn paths had one, and inner voice is off here by design
        # (`source_inner_voice`), so there was no observer to say it instead:
        # bench-mine's 97 and session-distill's 173 `max_turns` deaths in the
        # 30 days before this landed were each first told about their cap by the
        # cap (#1050). Appended, never written into position 0 — the loop's own
        # comment is the record of why that would cost the prefix cache.
        #
        # `session_id` is what adds the scratchpad clock alongside those two. It
        # arrives empty here for the state-carried caller, whose template is built
        # before any session exists, and an empty id is "no scratchpad", not
        # "someone else's scratchpad".
        state_anchor=_worker_state_anchor(max_turns, source, session_id=session_id),
        # The compaction wall, from the config the chat path reads. This
        # constructor takes no `_get_harness_kwargs()` at all — see
        # architecture/vllm.md, "Found on the way" — so
        # the fractions are passed on their own, or the lowered cap would not
        # reach direct worker turns.
        **intra_turn_compaction_kwargs(),
    )


async def run_prompt_on_primary(prompt: str, max_turns: int = 20, *,
                                source: str = "worker",
                                title: str = "",
                                extra_disallowed: Sequence[str] = ()) -> TurnResult:
    """Dispatch a prompt to the primary model at low vLLM priority.

    **Recorded, not observed.** This path calls `run_query` directly, so it
    has no chat endpoint behind it and therefore no Inner Voice — the observer
    is wired in `app/routers/messages.py` and nowhere else, deliberately, so
    that "how a turn is watched" has one definition. What it *does* now have
    is a session and a transcript: `app/run_recorder.py` persists every event
    as it goes and re-yields it unchanged, so a `session-distill` or `bench-mine`
    run leaves the same readable record an autocode round does.

    That distinction is the whole two-axis model. Recording is cheap and
    universal; observation costs primary capacity per turn and is opt-in per
    source. A source that wants to be watched asks for
    `run_prompt_in_session`, which goes through the chat path.

    `automod_start` still refuses a worker turn and the automod tools are
    still barred below: a round must be *observable*, and a transcript is not
    an observer.

    `extra_disallowed` joins the deny list `_worker_run_options` already builds,
    exactly as it does for the state-carried shape. No production source passes
    one today; `eval/run_scratchpad_ab.py` (#1632) does, so its two arms run this
    very path and differ by the one tool they are told they cannot call.
    """
    from app.harness import run_query
    from app.harness.events import trim_discarded
    from app.run_recorder import record_events
    from app.sessions_io import create_session, new_background_session_id

    session_id = new_background_session_id(source)
    run_id = uuid.uuid4().hex[:12]
    # Built after the id exists, because the scratchpad anchor is keyed on it: the
    # file the model appends to through the MCP tool is named by the session id the
    # harness forwards in `_meta` (`app/harness/mcp_pool.py:836`,
    # `META_SESSION_ID`), and the file this anchor reads from is named by this one.
    # Two ids, two files, and the run would write notes nothing ever re-injected.
    options = _worker_run_options(max_turns, source=source, session_id=session_id,
                                  extra_disallowed=extra_disallowed)
    try:
        await asyncio.to_thread(lambda: create_session(  # off the loop (#5033)
            session_id, platform="worker", model="primary",
            title=(title or f"{source} run")[:80], source=source, inner_voice=False, preview=prompt[:60]))
        # Same reason as the autonomy path: `turn_id` is what switches on the
        # per-turn change ledger, so what an unattended turn writes to disk is
        # recorded with pre-images and can be reverted.
        options.session_id = session_id
        options.turn_id = run_id
    except Exception as exc:  # noqa: BLE001 — a record is not the run
        logger.warning("could not create session %s for %s: %s",
                       session_id, source, exc)

    # #1906, at the mint the second review found unstamped. This path has a session
    # record AND a Bash tool — `workers/sources/bench_mine.py:934`, `bench_mine.py:955`
    # and `workers/sources/session_distill.py:300` each run their turn through here —
    # but it does not come through `new_worker_session`, so the stamp that gives a
    # worker its scratch never reached it and every relative path it wrote resolved
    # against the MCP server's cwd: the live production checkout. Placed after the
    # `except` for the reason `app/autonomy.py::run_task` gives for the same choice: a
    # run whose `create_session` raised has no record to stamp, and a cwd failure
    # logged from inside that `try` would read as "could not create session", which
    # did not happen. `ensure_session_start_cwd` swallows its own failures, so a turn
    # that cannot get a scratch keeps today's behaviour rather than losing its run.
    ensure_session_start_cwd(session_id)

    messages = [{"role": "user", "content": prompt}]
    out = TurnResult()
    out.session_id = session_id
    chunks: list[str] = []
    async for evt in record_events(run_query(messages, options),
                                   session_id=session_id, turn_id=run_id,
                                   prompt=prompt, model="primary",
                                   source=source,
                                   disallowed_tools=list(getattr(
                                       options, "disallowed_tools", None)
                                       or [])):
        if evt["type"] == "text_delta":
            chunks.append(evt.get("text", ""))
        elif evt["type"] == "iteration_retry":
            # A broken stream was re-requested (D7); take its deltas back.
            chunks = [trim_discarded("".join(chunks), "", evt)[0]]
        elif evt["type"] == "result":
            # The turn's own account of how it ended. Dropping this event is
            # what made an empty answer look like a successful one.
            out.stop_reason = evt.get("stop_reason")
            out.num_turns = evt.get("num_turns")
            # #2087: and hand it to the run record, not only to the caller. The
            # number is in hand exactly here and nowhere later — a source that
            # wants it writes it into its own `meta`, and the four that do not
            # (autotriage, autocode, owed-check, board-steward) had it on 0 of
            # their 3,348 runs. `note_run_turns` is a no-op outside a claimed
            # pool job, so an interactive turn and an autonomy task that
            # already writes its own count are untouched.
            note_run_turns(out.num_turns)
            out.usage = evt.get("usage") or {}
            if not chunks and evt.get("response_text"):
                chunks.append(str(evt["response_text"]))
    out.text = "".join(chunks)
    return out


async def run_prompt_with_run_state(
    prompt: str, *,
    job: str,
    state: RunState,
    run_dir: Path,
    skill_text: str = "",
    max_steps: int = 6,
    iterations_per_step: int = 4,
    source: str = "",
    extra_disallowed: Sequence[str] = (),
    priority: int = 1,
) -> TurnResult:
    """Run one worker job as steps on a schema-validated execution state (#529).

    Same tool policy, same model, same priority as `run_prompt_on_primary` —
    what differs is the substrate. Instead of one prompt whose transcript
    accumulates for the life of the turn, each step gets the skill, the current
    `Σ`, and the latest observation; the model answers with reasoning, a state
    patch and the next action; the patch is validated against `state`'s schema,
    merged with null-deletion, and the segment's transcript is dropped. The
    reasoning goes to `run_dir/state-trace.ndjson` and is never replayed. See
    `app/harness/run_state.py` for why that is a cost story and a correctness
    story at once, and for the trade it makes.

    `prompt` is the concrete task and `skill_text` the immutable specification,
    so a caller with no skill body passes everything as `prompt` and leaves
    `skill_text` empty — the split of `P` is the caller's, not the driver's.

    **Not wrapped in `record_events`, and not an oversight.** This path already
    writes its own record — `run_dir/state-trace.ndjson`, one line per step —
    and it is the honest one here: there is no single transcript to persist,
    because each step's transcript is deliberately dropped. Nothing in
    production calls this yet; when something does, the question to ask is
    whether the state trace belongs in the Background tab, not whether to
    persist a conversation this design does not have.

    Raises `RunStateStepError` when a step's patch is invalid on both attempts.
    Deliberate: a caller that wants today's behaviour as a fallback has to catch
    it and say so in code, rather than inherit the transcript by silence.

    `source` names the worker source whose `max_duration_seconds` bounds this
    turn, and it is what the wall-clock anchor warns against — the same value
    `workers/pool.py` reads for its own `wait_for`. Omit it and the job name is
    tried, which is the convention every source already follows; a job name that
    is not a configured source resolves to no wall clock, and the turn then gets
    the iteration anchor alone rather than a warning about a deadline nobody
    enforces.
    """
    result = await run_state_turn(
        job=job,
        skill_text=skill_text,
        task_block=prompt,
        state=state,
        run_dir=run_dir,
        template=_worker_run_options(
            iterations_per_step, source=(source or job),
            extra_disallowed=extra_disallowed,
            priority=priority),
        max_steps=max_steps,
        iterations_per_step=iterations_per_step,
    )
    # #2087, once for the whole state-turn: `result.num_turns` is already the
    # sum over the driver's steps (`RunStateResult.num_turns`), so noting the
    # aggregate here is the same number the driver took, added once and not
    # once per segment. The driver calls `run_query` through `_run_segment`
    # rather than through `run_prompt_on_primary`, so nothing else on this path
    # notes anything — this is the third of the three turn paths, and the one
    # no production source reaches yet.
    note_run_turns(result.num_turns)
    return TurnResult(
        text=result.text,
        # "stop" only when the model declared the deliverable complete AND there
        # is a deliverable. A run that ran out of steps reports the sentinel the
        # transcript path already uses for the same condition, so callers keep
        # one vocabulary.
        #
        # The text test is not redundant with the driver's own gate (#867),
        # which refuses a `done` that arrived with no reply. It is the caller-
        # side half of the same rule: `stop_reason` is what a source writes into
        # its own run record, and "stop" beside `empty response … nothing
        # written` reads as the model finishing cleanly. Both halves are
        # pinned — `tests/test_run_state.py` for the driver,
        # `test_a_state_turn_that_wrote_nothing_does_not_report_a_clean_stop`
        # for this mapping — because the two are a policy shared across a module
        # boundary, and a shared policy enforced on one side only is how the
        # driver's half becomes a comment.
        stop_reason="stop" if (result.done and result.text.strip()) else "max_turns",
        num_turns=result.num_turns,
        usage={
            # Not `input_tokens`: there that key is the PEAK single prompt, and
            # the number #529's acceptance is written against is the SUM across
            # steps. Under-counting these is what "the transcript is cheap until
            # it isn't" looked like in the dashboard.
            "cumulative_prompt_tokens": result.prompt_tokens,
            "cumulative_cached_tokens": result.cached_tokens,
            "uncached_prompt_tokens": result.uncached_prompt_tokens,
            "finalizer_prompt_tokens": result.finalizer_prompt_tokens,
            "prefill_seconds_estimated": result.prefill_seconds,
            "steps": len(result.steps),
            "iterations": result.iterations,
            "state_rejections": state.rejections,
            # Steps that declared `done` and were refused for having no reply
            # (#867). Beside `state_rejections` it says whether a run that never
            # finished was exploring or was repeatedly declaring itself finished.
            "done_refusals": result.done_refusals,
        },
        run_state=result,
    )


# ---------------------------------------------------------------------------
# Session-backed turns
# ---------------------------------------------------------------------------

class DrainActive(RuntimeError):
    """The backend refused the turn because a landing is in progress."""


class TurnTimeout(RuntimeError):
    """The turn outlived its own budget and was cancelled in the backend.

    `session_id` names the turn's session; `cancelled` is whether the backend
    accepted the cancel (None when the raiser did not say)."""

    def __init__(self, message: str = "", *, session_id: str | None = None,
                 cancelled: bool | None = None) -> None:
        super().__init__(message)
        self.session_id = session_id
        self.cancelled = cancelled


class _SSEParser:
    """Incremental SSE parser. One implementation, driven sync or async.

    Event names arrive on their own line ahead of the data line, so a parser
    that is fed one line at a time has to carry that name across calls. The
    first cut of the async reader re-parsed each line in isolation and lost
    it, so every event read as "message".
    """

    def __init__(self) -> None:
        self.event: str | None = None

    def feed(self, line: str) -> list[tuple[str, dict]]:
        line = line.rstrip("\n").rstrip("\r")
        if line.startswith("event:"):
            self.event = line[6:].strip()
            return []
        if not line:
            self.event = None
            return []
        if not line.startswith("data:"):
            return []
        blob = line[5:].strip()
        if not blob:
            return []
        try:
            data = json.loads(blob)
        except ValueError:
            return []
        return [((self.event or data.get("type") or "message"), data)]


def _sse_events(lines):
    """Yield (event, data) pairs from an SSE line iterable. Pure, so testable."""
    parser = _SSEParser()
    for raw in lines:
        yield from parser.feed(raw)


async def _aiter_sse(resp):
    parser = _SSEParser()
    async for line in resp.aiter_lines():
        for pair in parser.feed(line):
            yield pair


def new_worker_session(*, title: str, source: str, model: str = "primary",
                       inner_voice: bool = True) -> str:
    """Create a real session for a worker-driven turn and return its id.

    Named after the source so it is recognisable in the session list and the
    Inner Voice picker, which is the point: a session-backed turn is the only
    kind that leaves a transcript anyone can page back through.

    The file itself is written by `sessions_io.create_session`, which the
    background recorder also uses. This function had its own private copy of
    the session shape, and it already disagreed with the chat path's — it
    wrote `id` where `_save_session_meta` writes `session_id`, and neither
    `last_active` nor `message_count`, so a worker session sorted by its file
    mtime while every chat session sorted by its conversation.
    """
    from app.session_cwd import stamp_new_session
    from app.sessions_io import create_session, new_background_session_id
    session_id = new_background_session_id(source)
    created = create_session(
        session_id, platform="worker", model=model,
        title=title, source=source, inner_voice=inner_voice)
    # #1906: a worker's Bash inherits the cwd of the MCP server, which is the live
    # checkout, so a relative write from a nightly task landed on production `main`
    # — the uptake probe's unmeasured `eval/uptake/classifier-report.json` arrived
    # exactly this way. Stamped at the mint rather than in each source, because the
    # sources are many and the tool they share is one. A session that still wants the
    # tree names it absolutely in its own `cwd` argument, which outranks this.
    stamp_new_session(session_id)
    return created


async def _cancel_session_turn(backend: str, session_id: str) -> bool:
    """Ask the backend to stop the turn running in `session_id`.

    Best effort and never raises: this runs on a path that is already
    failing, and the caller's error is the one worth reporting.
    """
    import httpx
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
            r = await client.post(f"{backend}/api/sessions/{session_id}/cancel", json={})
        return r.status_code < 400
    except Exception as exc:
        logger.warning("could not cancel worker turn in %s: %s", session_id, exc)
        return False


def ensure_session_start_cwd(session_id: str) -> str | None:
    """Give a worker or round turn's session a start cwd OUTSIDE the live checkout.

    Two call sites, both of them a turn that has a session but no stamp on it yet:
    `run_prompt_in_session` calls it for every session it was handed (`session_id=`, or
    a warm autocode continuation) whose record predates the key or came from a route
    that never minted one, and `run_prompt_on_primary` calls it immediately after its
    own `create_session` — that path does not pass through `new_worker_session`, so
    without this its turns (`bench_mine.py:934`, `bench_mine.py:955`,
    `session_distill.py:300`) would still inherit the server's directory: `~/lloyd`,
    where a relative write is a production write. An autocode round that opened a round
    is restamped to its worktree by `scripts/automod/round.py::start`, above this
    helper's read-first check and therefore never overwritten by it.

    What this function does NOT reach, stated because the last review was spent finding
    out the hard way: a scheduled autonomy run never enters `run_prompt_in_session` at
    all. `workers/sources/scheduled_task.py:407` calls `app.autonomy.py::run_task`,
    which mints and stamps its own `platform="autonomy"` session through
    `app/autonomy.py::_stamp_session_start_cwd`.

    Returns the directory recorded, or None when it could not be written; a turn with
    no scratch keeps today's behaviour rather than failing.
    """
    try:
        from app.session_cwd import read, stamp_new_session
        already = read(session_id)
        if already:
            # Already named — and `read` only returns a directory that is outside the
            # live checkout and still exists. An autocode round that opened a round has
            # one pointing at its worktree, and that is a better answer than a scratch:
            # overwriting it here would send the resumed turn's relative writes back to
            # a directory with no diff in it.
            return already
    except Exception:  # noqa: BLE001 — a missing scratch is not a reason to fail a turn
        return None
    return stamp_new_session(session_id)


async def run_prompt_in_session(prompt: str, *, title: str, source: str,
                                max_turns: int = 60, priority: int = 1,
                                inner_voice: bool | None = None,
                                timeout_seconds: float | None = None,
                                extra_disallowed: list[str] | None = None,
                                final_schema: dict | None = None,
                                final_schema_prompt: str = "",
                                model: str = "primary",
                                session_id: str | None = None) -> dict:
    """Run one turn through the backend's own chat path, in a real session.

    This is the counterpart to `run_prompt_on_primary`, and the difference is
    the whole reason it exists. `run_prompt_on_primary` calls `run_query`
    directly: no session, no history, no Inner Voice, and the transcript is
    discarded the moment the text has been collected. That is fine for a
    research summary and wrong for anything that judges or changes Lloyd's own
    code, which is work a human needs to be able to review afterwards.

    `app/routers/messages.py` is the ONLY turn path that attaches the observer,
    so rather than copy that wiring into a second place — the codebase has paid
    for second definitions of "due", "healthy" and "tell the human" already —
    this goes through it: a session with `inner_voice` on, then
    `POST /api/message/stream` over loopback, exactly the way the three
    hand-driven automod rounds ran. The turn shows up in the session list, in
    `/health.turns`, and in the Inner Voice tab, and every tool call is
    persisted.

    `session_id` posts the turn into an EXISTING worker session instead of
    minting one — the implement source's continuation (`autocode._warm_session`),
    where the next item's turn reads the previous round's trajectory rather
    than rediscovering the tree from a cold start. The session keeps its
    title, platform and Inner Voice flags; history is rebuilt from its file
    like any second turn.

    Returns {text, session_id, stop_reason, num_turns, errors, structured,
    structured_error}. `stop_reason` is the part callers must look at:
    `max_turns` means the model ran out of room, and its final text is not a
    conclusion however finished it reads.

    `final_schema` asks the harness to restate the finished turn as a JSON
    object matching that schema (`app/harness/finalizer.py`). It is honoured
    only for a non-user platform, which every worker session is. `structured`
    is None when it was skipped or failed, and `structured_error` says which —
    a caller keeps its text parser either way.
    Raises `DrainActive` if a landing has the backend draining; the caller
    should skip this run rather than count it.

    **`extra_disallowed` is the caller's tool control on this path**, on top
    of what the endpoint applies by the session's own platform. This path
    posts to `/api/message/stream`, which builds `disallowed_tools` from
    config plus whatever the body names
    (`app/routers/messages.py::_refresh_disallowed_for_session`). Until #709
    nothing in that endpoint read `platform`, so a worker session that passed
    nothing was handed exactly the toolbox a chat gets, `automod_start`
    included — and single and group triage passed nothing. The endpoint now
    unions `WORKER_AUTOMOD_BAN` for every non-user platform except the
    `autocode` source (`messages._ban_automod_for_workers`); a source's own
    deny list is what keeps a research turn that fetches arbitrary web pages
    away from the rest of the write surface.

    **The budget is wall-clock, and it has to be smaller than the pool's.**
    `timeout_seconds` used to be handed straight to `httpx.Timeout`, where it
    becomes a *per-read* deadline — a stream that produces a token a minute
    never trips it, however long the turn runs. So the only real bound was
    `pool.py`'s `asyncio.wait_for`, and that one cancels the HTTP request
    rather than the turn. The chat path is explicitly built to survive a
    client disconnect ("the consumer keeps running"), which is right for a
    browser tab and wrong here: the pool would record a failure, back off, and
    re-enqueue, and for `autotriage` the retry re-selects the same item
    because no verdict was ever written — a second 90-iteration triage racing
    the first one that never stopped. Defaulting to `turn_timeout_for(source)`
    puts this timer strictly inside the pool's, and expiring it cancels the
    turn in the backend before reporting, the same shape `autonomy.run_task`
    uses against the same pool cap.
    """
    import httpx
    from app.config import service_url

    backend = service_url("backend", "http://127.0.0.1:8080").rstrip("/")
    if timeout_seconds is None:
        timeout_seconds = turn_timeout_for(source)
    # None means "ask the config", which is the answer every caller should
    # want: a per-source switch a caller can override by passing a literal is
    # a switch that reads as broken the one time somebody uses it.
    if inner_voice is None:
        inner_voice = source_inner_voice(source)
    if not session_id:
        session_id = new_worker_session(title=title, source=source,
                                        inner_voice=inner_voice, model=model)
    ensure_session_start_cwd(session_id)
    # #534 — whose authority this turn borrows, carried across the loopback
    # POST. `policy.current_scope` is a contextvar the pool binds around the
    # claimed job, and it is correct HERE, in the pool's own task; the backend
    # handles the request in a different task, so the value does not survive
    # the hop and has to travel in the body. The endpoint arms the gate on the
    # session's platform anyway, so a caller that omits this is still gated —
    # what the scope buys is the *right* scope, which is the difference
    # between a grant made to `autonomy-task:39` and one made to whatever runs
    # on that source next.
    from app.harness.policy import current_effect_scope, current_scope
    # SEAM(http): worker pool -> backend `POST /api/message/stream`, the one
    # process boundary a worker session's `platform` crosses. Verified across it by
    # test_session_platform_checks.py::
    # test_the_worker_s_loopback_post_arrives_with_its_platform, which drives the
    # real `_post_stream` through the real endpoint rather than calling the helper.
    # The turn is told the list that will be enforced on it, from this same
    # value. `extra_disallowed` is the only tool policy this path has — see the
    # docstring — so on this path there is nowhere else a worker can learn what
    # it may not call, which is why 22 refusals in four days all came from the
    # two sources that pass a list and none from a source that passes none
    # (#1066).
    #
    # `allowed` is the #2269 envelope, compiled by the same `envelope_for` the
    # direct shape calls above, and it rides the POST for the same reason
    # `grant_scope` and `effect_scope` do: a session-backed source's
    # `RunOptions` are built in the backend, in another process, from this body
    # and nothing else. `youtube-digest` and `deep-research` — the two sources
    # whose entire input is somebody else's text — run on this path, so a change
    # that stopped at `_worker_run_options` would leave them exactly as reachable
    # as they were.
    #
    # SEAM(http): worker pool -> backend `POST /api/message/stream`, the body key
    # `allowed_tools`. Crossed by
    # test_worker_capability_allowlist.py::
    # test_the_loopback_post_carries_the_envelope_the_backend_applies, which
    # drives the real `_stream` body into the real `build_turn_options`.
    #
    # The widening is computed HERE, in the pool process that knows the scope,
    # and travels as names inside the one body key the backend already applies:
    # the grant rows are never re-read across the seam, so the widened set the
    # turn is advertised cannot diverge from the one `_worker_run_options`
    # would have built for the same job.
    allowed = envelope_for(source, extra_disallowed or (),
                           grant_widening=_per_job_grant_widening(source))
    payload = {"session_id": session_id,
               "text": prompt + build_denied_tools_block(extra_disallowed,
                                                         allowed=allowed),
               "model": model,
               # Also read by the endpoint's lazy create
               # (`sessions_io._save_session_meta`), the only writer of a
               # session's platform with no file to read one from. A worker that
               # reaches that line with no file — the `create_session` above
               # raised — was otherwise stamped `mission-control` and appeared in
               # the user's chat history and the embedded corpus. It changes
               # nothing about *this* turn's gating: `_session_identity` reads the
               # session file and had already run by then.
               "platform": "worker",
               "priority": int(priority), "max_turns": int(max_turns),
               "grant_scope": current_scope.get(),
               # #544 — the same hop, the other contextvar. The effect ledger
               # keys on the queue item the pool bound, and without this every
               # session-backed source (autocode, autotriage, youtube-digest,
               # deep-research) ran unledgered: 25 items, 0 rows, in the first
               # sixteen hours the ledger was live.
               "effect_scope": current_effect_scope.get(),
               # The same wall clock this function enforces below, announced to
               # the model. Iterations are not the budget a worker turn dies on:
               # automod round SM_20260909_054722 was killed here with 32 of its
               # 100 iterations unspent, fourteen seconds after committing the
               # work and one `automod_gate` call short of landing it.
               "deadline_seconds": float(timeout_seconds)}
    if extra_disallowed:
        payload["extra_disallowed"] = list(extra_disallowed)
    if allowed is not None:
        payload["allowed_tools"] = allowed
    if final_schema:
        payload["final_schema"] = final_schema
        if final_schema_prompt:
            payload["final_schema_prompt"] = final_schema_prompt

    out: dict = {"text": "", "session_id": session_id, "stop_reason": None,
                 "num_turns": None, "errors": [], "structured": None,
                 "structured_error": "", "finalizer_tokens": None,
                 "finalizer_reasoning_tokens": None}

    async def _stream() -> None:
        # Generous per-read timeout: a long tool call legitimately produces no
        # bytes for minutes. The real bound is the wall-clock one below.
        timeout = httpx.Timeout(float(timeout_seconds), connect=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream("POST", f"{backend}/api/message/stream",
                                     json=payload,
                                     headers={"Accept": "text/event-stream"}) as resp:
                if resp.status_code == 503:
                    body = (await resp.aread()).decode("utf-8", "replace")[:300]
                    raise DrainActive(body)
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", "replace")[:300]
                    raise RuntimeError(
                        f"stream endpoint returned {resp.status_code}: {body}")
                async for event, data in _aiter_sse(resp):
                    if event == "error":
                        out["errors"].append(str(data)[:400])
                    elif event == "done":
                        out["text"] = str(data.get("response") or "")
                        out["stop_reason"] = data.get("stop_reason")
                        # An errored turn's `done` says `stop_reason: "error"`
                        # since D12. Callers read None as "the harness never
                        # completed" (autocode's infra_failed, arch-review's
                        # and youtube-digest's infra branches), which is what
                        # an errored turn has always read as here — so it keeps
                        # reading None, and the error it now carries reaches
                        # `errors` instead of being dropped.
                        if out["stop_reason"] == "error":
                            out["stop_reason"] = None
                            if data.get("error"):
                                out["errors"].append(str(data["error"])[:400])
                        out["num_turns"] = data.get("num_turns")
                        # #2087, and this is the site the item's four zero
                        # sources actually reach. It is a seam worth naming:
                        # `_stream` runs inside `asyncio.wait_for`, whose task
                        # holds a COPY of the context, so the collector is a
                        # shared list precisely because appending to the object
                        # the ContextVar holds reaches the pool while a `set()`
                        # here would not. The count crossed the loopback POST
                        # into this process on the `done` event; the run row is
                        # written in the pool's process, and this is the hop.
                        note_run_turns(out["num_turns"])
                        out["structured"] = data.get("structured")
                        out["structured_error"] = str(data.get("structured_error") or "")
                        out["finalizer_tokens"] = data.get("finalizer_output_tokens")
                        out["finalizer_reasoning_tokens"] = data.get(
                            "finalizer_reasoning_tokens")
                        break

    try:
        await asyncio.wait_for(_stream(), timeout=float(timeout_seconds))
    except asyncio.TimeoutError:
        cancelled = await _cancel_session_turn(backend, session_id)
        raise TurnTimeout(
            f"worker turn in {session_id} exceeded {timeout_seconds:.0f}s; "
            f"backend cancel {'accepted' if cancelled else 'FAILED'}",
            session_id=session_id, cancelled=cancelled) from None
    except asyncio.CancelledError as exc:
        # The caller was cancelled (the pool's own timeout, a pool stop). The
        # chat path survives a client disconnect, so without this the backend
        # turn runs on with nobody owning it. Shielded: a second cancel must
        # not cut the request that stops the turn. The session and whether the
        # backend took the cancel ride on the exception, as on `TurnTimeout`:
        # the caller's cancel path never gets `out` back.
        exc.session_id, exc.backend_cancelled = session_id, None
        try:
            exc.backend_cancelled = await asyncio.shield(
                _cancel_session_turn(backend, session_id))
        except asyncio.CancelledError as again:
            again.session_id, again.backend_cancelled = session_id, None
            raise
        raise
    return out


def new_source_session(*, title: str, source: str, model: str = "primary") -> str:
    """`new_worker_session` with the observer read from config, never a literal.

    For a source that mints its session ahead of `run_prompt_in_session` because
    it must record the id before the turn starts (an errand keeps one session
    across many runs). `source_inner_voice` stays the one reader of the switch.
    """
    return new_worker_session(title=title, source=source, model=model,
                              inner_voice=source_inner_voice(source))
