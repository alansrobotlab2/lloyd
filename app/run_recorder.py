"""Persist a background run's turn, without owning it.

Three paths run an agent loop in this system and, until this module, only one
of them left anything behind:

| path                     | transcript | event log | session |
|--------------------------|-----------|-----------|---------|
| `autonomy.run_task`      | no        | no        | no      |
| `_common.run_prompt_on_primary` | no | no       | no      |
| `_common.run_prompt_in_session` | yes | yes      | yes     |

The first two call `run_query` directly and collect the text, so the record of
what a scheduled task actually *did* was a 200-character summary in an
`autonomy-runs/*.md` file. On 2026-09-10 an autonomy task was the prime
suspect in a full vault wipe and there was no way to confirm or clear it: the
tool calls it made had never been written down anywhere.

The obvious fix — route those paths through `/api/message/stream` like the
session-backed workers do — is the wrong one, and the sandbox branch that
tried it says why. `run_task` installs the #534 authority-grant gate on its
own `HookRegistry`, and the chat endpoint installs Inner Voice, the
destructive-Bash safety hook and skill dispatch but *not* that gate. Going
over the wire would have dropped it, and would have had to re-plumb
`saw_tool_call`, `tool_errors` and the timeout partial across HTTP to get back
what a direct `async for` already has.

So this is a **passthrough**: an async generator that persists each event and
re-yields it unchanged. The caller's loop is untouched, its options are
untouched, its hooks are untouched. Recording is a second reader of the
stream, not a new owner of it.

Two properties are load-bearing:

  * **Incremental, not end-of-run.** A run killed at its deadline — which is
    how the interesting ones end — must still leave the transcript up to the
    moment it died. Nothing is buffered until the `result` event that a killed
    run never emits.

  * **Recording may never break the run.** Every persistence step is wrapped:
    a full disk, a permissions error or a bug in here costs the *record*, and
    the run continues. An edit with no diagnostics beats an edit that failed
    because the linter did.

Entry shapes come from `app/transcript_entries.py`, which `app/routers/
messages.py` also calls, so the transcript a background run writes is the same
transcript the chat path writes and the Inner Voice reader can render either.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import datetime
from typing import Any, AsyncIterator

from app import event_log as _event_log
from app import compaction_record as _compaction_record
from app import prefix_miss as _prefix_miss
from app import turn_usage
from app.harness.events import trim_discarded
from app.sessions_io import _append_messages
from app.transcript_entries import (
    build_assistant_text_entry,
    build_thinking_entry,
    build_tool_call,
    build_tool_call_entry,
    build_tool_result_entry,
    build_user_entry,
    shape_tool_result_for_transcript,
)

logger = logging.getLogger("lloyd-server")


def recording_enabled() -> bool:
    """`harness.background_recording.enabled`, defaulting to on.

    Read per call rather than cached at import: the kill switch is worth
    having only if flipping it takes effect on the next run.
    """
    try:
        from app.config import CONFIG
        block = (CONFIG.get("harness") or {}).get("background_recording") or {}
        return bool(block.get("enabled", True))
    except Exception:
        return True


class _RunRecorder:
    """Mirrors `_run_turn`'s persistence, minus everything that is about SSE.

    The state here is deliberately the same shape as the router's — a text
    accumulator, a thinking accumulator, a tool-call log and the set of pairs
    already on disk — because the two write the same rows and a divergence in
    the bookkeeping is a divergence in the transcript.
    """

    def __init__(self, session_id: str, turn_id: str, *, model: str = "",
                 source: str = "",
                 disallowed_tools: list[str] | None = None) -> None:
        self.session_id = session_id
        # The run's deny list, so a spilled result's pointer offers only a
        # recovery this session can take (#1066, D1).
        self.disallowed_tools = list(disallowed_tools or [])
        self.turn_id = turn_id
        self.model = model
        self.source = source
        self.text = ""
        self.thinking = ""
        self.thinking_ms = 0
        self.thinking_seq = 0
        self.iteration = 0
        self.iteration_stats: dict[str, Any] = {}
        self.tool_calls: list[dict] = []
        self.results_by_id: dict[str, str] = {}
        self.persisted_pairs: set[str] = set()
        self.saw_result = False
        self.stop_reason: str | None = None
        # Prefix-cache misses, folded exactly as the chat path folds them
        # (app/prefix_miss.py) — one definition, two writers.
        self.miss = _prefix_miss.TurnMissTracker.for_turn(
            session_id, turn_id, label=source)
        # Which context policy rewrote this run's history (#1078). Registered
        # here rather than at the relief site because this object is the one
        # that writes the run's usage row, and the loop finds records by
        # `options.session_id` — which for a background run is this same
        # `session_id`. These are the runs that actually burn the ladder
        # (deep-research, autotriage, boardsteward), so a field wired only on
        # the chat path would leave the mechanism's real traffic unrecorded.
        # Turn-start compaction is deliberately absent: a background run builds
        # its own message list and never calls `load_and_compact_session`, so
        # there is no decision to record, and NULL for that half is the truth.
        self.compaction = _compaction_record.start_turn(session_id, turn_id)
        # P11: the same fold the chat path uses (app/turn_usage.py), so a
        # background row and a chat row carry the same telemetry columns.
        self.telemetry = turn_usage.TurnTelemetry()
        # D12: one usage row per run, whichever path writes it — the `result`
        # handler or `close_interrupted` for a run that never reached it.
        self.usage_booked = False
        self.started = time.perf_counter()

    # -- helpers ---------------------------------------------------------
    async def _append(self, entries: list[dict]) -> None:
        if not entries:
            return
        try:
            await _append_messages(self.session_id, entries)
        except Exception as exc:      # noqa: BLE001 — recording is not the run
            logger.warning("run_recorder: append failed for %s: %s",
                           self.session_id, exc)

    def _log(self, event: str, data: dict) -> None:
        try:
            _event_log.log_event(self.session_id, event, data,
                                 turn_id=self.turn_id)
        except Exception as exc:      # noqa: BLE001
            logger.warning("run_recorder: log_event failed for %s: %s",
                           self.session_id, exc)

    def _record_usage(self, stats: dict, *, stop_reason: str | None = None) -> None:
        """A usage row for a direct background run, as every chat turn has.

        Until prefix-miss accounting these two paths wrote no usage row at
        all, so `usage.db` — and the dashboard's token panel — never saw an
        autonomy task or a `run_prompt_on_primary` job, and a per-turn miss
        count would have had nowhere to live for one of the three paths that
        run an agent loop.
        """
        if self.usage_booked:
            return
        if not (stats.get("input_tokens") or stats.get("output_tokens")):
            return
        self.usage_booked = True
        telemetry = self.telemetry.row()
        if stop_reason is not None:
            telemetry["stop_reason"] = stop_reason
        try:
            from app import usage_store
            usage_store.record_usage(
                session_id=self.session_id,
                model=self.model or "primary",
                input_tokens=int(stats.get("input_tokens") or 0),
                output_tokens=int(stats.get("output_tokens") or 0),
                cache_create=int(stats.get("cache_create") or 0),
                cache_read=int(stats.get("cache_read") or 0),
                cost_usd=0.0,
                duration_ms=stats.get("duration_ms"),
                num_turns=stats.get("num_turns"),
                reprefill_tokens=stats.get("reprefill_tokens"),
                prefix_misses=stats.get("prefix_misses"),
                # Which relief passes this run's own loop booked against its
                # session id (#1078). Read at insert time, so passes that land
                # after the `result` event are in the row too.
                compaction=self.compaction,
                **telemetry,
            )
        except Exception as exc:      # noqa: BLE001 — accounting is not the run
            logger.warning("run_recorder: usage row failed for %s: %s",
                           self.session_id, exc)

    # -- lifecycle -------------------------------------------------------
    async def open(self, prompt: str) -> None:
        if prompt:
            await self._append([build_user_entry(
                prompt, timestamp=datetime.now().isoformat(),
                source=self.source or "background",
                turn_id=self.turn_id or "")])
        self._log("brain1.user_prompt_received", {
            "prompt": prompt, "prompt_chars": len(prompt),
            "source": self.source,
        })
        self._log("brain1.query_started", {
            "model": self.model, "prompt_chars": len(prompt),
            "background": True, "source": self.source,
        })

    async def handle(self, evt: dict) -> None:
        etype = evt.get("type")
        self.telemetry.note(evt)
        if etype == "text_delta":
            self.text += evt.get("text", "") or ""

        elif etype == "thinking_delta":
            self.thinking += evt.get("text", "") or ""

        elif etype == "iteration_retry":
            # The attempt that streamed those deltas was discarded (X2).
            self.text, self.thinking = trim_discarded(
                self.text, self.thinking, evt)
            self._log("harness.iteration_retry", {
                k: evt.get(k) for k in ("reason", "attempt",
                                        "discarded_text_chars",
                                        "discarded_thinking_chars")})

        elif etype == "thinking_done":
            text = evt.get("text", "") or ""
            self.thinking = text
            self.thinking_ms = int(evt.get("duration_ms") or 0)
            self._log("brain1.thinking_block_emitted", {
                "thinking": text, "chars": len(text),
                "duration_ms": self.thinking_ms,
            })
            if text:
                await self._append([build_thinking_entry(
                    self.turn_id, text, self.thinking_ms, self.thinking_seq,
                    self.iteration + 1, datetime.now().isoformat(),
                )])
                self.thinking_seq += 1
                # On disk now; what accumulates after this is an unflushed
                # partial, which is exactly what the interrupted path saves.
                self.thinking = ""
                self.thinking_ms = 0

        elif etype == "assistant_message":
            self.iteration = evt.get("iteration") or (self.iteration + 1)
            usage = evt.get("usage") or {}
            self.iteration_stats = {
                "input_tokens": usage.get("input_tokens")
                    or usage.get("prompt_tokens", 0),
                "output_tokens": usage.get("output_tokens")
                    or usage.get("completion_tokens", 0),
                "cache_read": usage.get("cache_read", 0)
                    or usage.get("prompt_tokens_cached", 0) or 0,
                "cache_create": usage.get("cache_create", 0) or 0,
                "duration_ms": evt.get("duration_ms", 0),
                "iteration": evt.get("iteration", 0),
                "model": self.model,
            }
            _prefix_miss.record_iteration(
                self.miss, int(evt.get("iteration") or self.iteration), usage,
                duration_ms=int(evt.get("duration_ms") or 0), log=self._log,
                ttft_ms=evt.get("ttft_ms"))
            if evt.get("tool_calls") and self.text.strip():
                await self._append([build_assistant_text_entry(
                    self.text, timestamp=datetime.now().isoformat(),
                    stats=dict(self.iteration_stats),
                    reasoning=self.thinking, reasoning_ms=self.thinking_ms,
                    turn_id=self.turn_id,
                )])
                self.text = ""
                self.thinking = ""
                self.thinking_ms = 0

        elif etype == "tool_call":
            call_id = evt.get("call_id", "")
            tc = build_tool_call(call_id, evt.get("name", ""),
                                 evt.get("args_json", "{}"),
                                 evt.get("summary") or "")
            self.tool_calls.append(tc)
            self._log("brain1.tool_call_proposed", {
                "tool_call_id": call_id, "name": evt.get("name", ""),
                "args": evt.get("args_json", "{}"),
                "summary": evt.get("summary") or "",
            })

        elif etype == "tool_result":
            call_id = evt.get("call_id", "")
            # D1: the same pointer-not-cut shaping the chat path applies, and the
            # same row it decides from: a `tool_result` event carries content and
            # never args, so whether this long result is the `Read` of a file this
            # run itself spilled can only be answered from the call. Looked up
            # here and reused by the pair below, exactly as `messages.py` does,
            # so the two writers cannot disagree about one turn.
            tc = next((t for t in self.tool_calls
                       if t["call_id"] == call_id), None)
            result = shape_tool_result_for_transcript(
                str(evt.get("content", "") or ""), call_id=call_id, tool_call=tc,
                session_id=self.session_id, tool_name=evt.get("name", ""),
                disallowed_tools=self.disallowed_tools)
            self.results_by_id[call_id] = result
            received: dict = {
                "tool_call_id": call_id, "result": result,
                "result_chars": len(result),
                "is_error": bool(evt.get("is_error", False)),
            }
            # Omitted rather than zeroed: `result` above is already
            # shaped (cut, or a pointer), so a run whose event predates the
            # field has no true size to report, and a `0` in this log would
            # be read as one (#1052).
            if evt.get("raw_chars") is not None:
                received["raw_chars"] = int(evt["raw_chars"])
            self._log("brain1.tool_result_received", received)
            if tc and call_id not in self.persisted_pairs:
                self.persisted_pairs.add(call_id)
                ts = datetime.now().isoformat()
                await self._append([
                    build_tool_call_entry(tc, timestamp=ts,
                                          stats=self.iteration_stats,
                                          turn_id=self.turn_id or ""),
                    # `raw_chars` comes straight off the event and is
                    # absent on anything that predates it, which reads as
                    # unknown downstream — not as a small result.
                    build_tool_result_entry(
                        call_id, result, timestamp=ts,
                        is_error=bool(evt.get("is_error", False)),
                        raw_chars=evt.get("raw_chars"),
                        images=evt.get("images"),
                        turn_id=self.turn_id or ""),
                ])

        elif etype == "result":
            self.saw_result = True
            self.stop_reason = evt.get("stop_reason", "stop")
            usage = evt.get("usage") or {}
            # Same mapper as the chat path (#859): background runs are most of
            # the traffic the prefix-cache table reads, and a rule enforced
            # only in `messages.py` is a rule this writer breaks.
            usage_row = turn_usage.turn_usage_row(usage)
            stats = {
                "input_tokens": usage_row["input_tokens"],
                "output_tokens": usage.get("output_tokens")
                    or usage.get("completion_tokens", 0),
                "cache_read": usage_row["cache_read"],
                "cache_create": usage.get("cache_create", 0) or 0,
                "prompt_tokens_sum": usage_row["prompt_tokens_sum"],
                "cache_read_sum": usage_row["cache_read_sum"],
                "duration_ms": evt.get("duration_ms", 0),
                "num_turns": evt.get("num_turns", 0),
                "model": self.model,
                **_prefix_miss.finish(self.miss, log=self._log),
            }
            self._log("brain1.result_message", {
                "usage": {k: stats[k] for k in
                          ("input_tokens", "output_tokens",
                           "cache_read", "cache_create")},
                "stop_reason": self.stop_reason,
                "duration_ms": stats["duration_ms"],
                "num_turns": stats["num_turns"],
                "response_chars": len(self.text),
                "had_tool_calls": bool(self.tool_calls),
            })
            self._record_usage(stats)
            tail = self._unpersisted_pairs(datetime.now().isoformat())
            final_text = self.text or str(evt.get("response_text") or "")
            if final_text.strip():
                tail.append(build_assistant_text_entry(
                    final_text, timestamp=datetime.now().isoformat(),
                    stats=stats, reasoning=self.thinking,
                    reasoning_ms=self.thinking_ms,
                    structured=evt.get("structured"),
                    cancelled=self.stop_reason == "cancelled",
                    source=self.source or "background",
                    turn_id=self.turn_id,
                ))
            await self._append(tail)
            self.text = ""
            self.thinking = ""

    def _unpersisted_pairs(self, ts: str) -> list[dict]:
        """Tool calls whose result never came back, or came back after the
        pair had already been written by someone else. Same reconstruction
        the router does, and for the same reason: a call with no row is a
        call the transcript denies was ever made."""
        tail: list[dict] = []
        for tc in self.tool_calls:
            cid = tc["call_id"]
            if cid in self.persisted_pairs:
                continue
            self.persisted_pairs.add(cid)
            result = self.results_by_id.get(cid, "")
            tail.append(build_tool_call_entry(tc, timestamp=ts,
                                              stats=self.iteration_stats,
                                              turn_id=self.turn_id or ""))
            tail.append(build_tool_result_entry(cid, result, timestamp=ts,
                                                turn_id=self.turn_id or ""))
        return tail

    async def close_interrupted(self, reason: str) -> None:
        """The stream ended without a `result` event.

        A timeout, a cancellation, or an exception in the model client. This
        is the case the whole module exists for — the run that ends badly is
        the run someone will want to read — so whatever is in hand goes to
        disk, marked as the partial it is.
        """
        if self.saw_result:
            return
        ts = datetime.now().isoformat()
        tail = self._unpersisted_pairs(ts)
        if self.text.strip():
            tail.append(build_assistant_text_entry(
                self.text, timestamp=ts, reasoning=self.thinking,
                reasoning_ms=self.thinking_ms, cancelled=True,
                source=self.source or "background",
                turn_id=self.turn_id,
            ))
        await self._append(tail)
        # D12: the tokens the run spent before it stopped short. Only the
        # `result` handler used to book a row, so a background run killed at
        # its deadline — the common way one ends badly — cost nothing on the
        # dashboard. Running totals from the per-iteration events, in the
        # units the result path uses (peak prompt, summed output).
        partial = self.telemetry.partial_row()
        self._record_usage({
            **partial,
            "duration_ms": int((time.perf_counter() - self.started) * 1000),
            **self.miss.summary(),
        }, stop_reason=("cancelled" if reason in _CANCEL_REASONS else "error"))
        self._log("background.run_interrupted", {
            "reason": reason,
            "response_chars": len(self.text),
            "tool_calls": len(self.tool_calls),
            "results": len(self.results_by_id),
        })


# `close_interrupted`'s reason is the exception's class name. These are the
# ways a run is stopped from outside rather than failing on its own.
_CANCEL_REASONS = frozenset({"CancelledError", "TimeoutError", "GeneratorExit",
                             "KeyboardInterrupt", "TurnTimeout"})


async def record_events(events: AsyncIterator[dict], *, session_id: str,
                        turn_id: str, prompt: str = "", model: str = "",
                        source: str = "",
                        disallowed_tools: list[str] | None = None,
                        ) -> AsyncIterator[dict]:
    """Persist a background run's events and re-yield every one unchanged.

    Drop-in around an existing `run_query(...)` loop:

        async for evt in record_events(run_query(messages, options),
                                       session_id=sid, turn_id=run_id,
                                       prompt=prompt, source="autonomy"):
            ...

    The session must already exist (`sessions_io.create_session`), so the
    caller decides its platform, its title and whether Inner Voice observes
    it. Recording is not observation: it is cheap, universal and silent, and
    the observer is a separate opt-in that costs primary capacity.
    """
    if not recording_enabled():
        async for evt in events:
            yield evt
        return

    rec = _RunRecorder(session_id, turn_id, model=model, source=source,
                       disallowed_tools=disallowed_tools)
    await rec.open(prompt)
    reason = "end-of-stream"
    try:
        async for evt in events:
            try:
                await rec.handle(evt)
            except Exception as exc:  # noqa: BLE001 — recording is not the run
                logger.warning("run_recorder: dropped a %s event for %s: %s",
                               evt.get("type"), session_id, exc)
            yield evt
    except BaseException as exc:      # noqa: BLE001 — including CancelledError
        reason = f"{type(exc).__name__}"
        raise
    finally:
        # Shielded: the common way a background run ends is its own deadline
        # cancelling this task, and an unshielded await here would be
        # cancelled before it wrote the partial transcript that is the entire
        # point. The shielded task finishes even though we stop waiting on it.
        with contextlib.suppress(BaseException):
            await asyncio.shield(
                asyncio.ensure_future(rec.close_interrupted(reason)))
