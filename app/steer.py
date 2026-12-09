"""Steer a running chat turn (#5032).

A message typed while a turn runs used to have two outcomes: wait for the turn
to end (the queue) or stop it. A *steer* is the third: the text is held in a
per-session buffer and handed to the model as a user message after the batch of
tool calls in flight finishes, before the next model request — the same slot,
and the same mechanism, as a finished background task's notification
(`RunOptions.notification_drain`, called at the head of every agent-loop
iteration). It is appended, never merged into the system prompt, so position 0
stays byte-stable and the cached prefix survives.

Adapted from hermes-agent `agent/interrupt_control.py` `steer()` and
`agent/turn_iteration_prep.py` (MIT): queue the text, deliver it as its own user
row after the newest tool result, hand a steer the turn never placed back as the
next user turn, and drop it on a hard Stop.

Everything here runs on the event-loop thread with no `await` between a check
and the write it guards, so a submit and a drain cannot interleave.
`app/routers/messages.py` owns delivery (`_with_steer_drain`), the turn-end
handoff (`_settle_leftover_steers`) and the route; this module owns only the
buffer and the rules for what may enter it.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app import sessions_io

logger = logging.getLogger("lloyd-server")

#: Longest steer accepted, in characters. A steer is a correction, not a new
#: brief; a paste this long belongs in its own turn.
DEFAULT_MAX_CHARS = 8000
#: Steers that may wait on one turn before a new one is refused.
DEFAULT_MAX_PENDING = 8


@dataclass
class Steer:
    steer_id: str
    session_id: str
    turn_id: str
    text: str
    received_at: str = field(default_factory=lambda: datetime.now().isoformat())


class SteerRefused(Exception):
    """A steer that was not accepted. `status` is the HTTP status the route
    answers with; `detail` says why, in words the composer shows."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


_buffers: dict[str, list[Steer]] = {}


def _cfg() -> dict[str, Any]:
    try:
        from app.config import CONFIG
        return dict(((CONFIG.get("harness") or {}).get("steer")) or {})
    except Exception:  # noqa: BLE001 — a config read never breaks a turn
        return {}


def enabled() -> bool:
    return bool(_cfg().get("enabled", True))


def _limit(key: str, default: int) -> int:
    try:
        return max(1, int(_cfg().get(key, default)))
    except (TypeError, ValueError):
        return default


def submit(session_id: str, text: str) -> Steer:
    """Buffer `text` for the turn running on `session_id`, or refuse.

    Refused (never buffered) when steering is switched off, the text is empty or
    too long, nothing is running, the running turn is not a user turn (an
    ambient turn is preempted by a plain message instead) or is a `/compact`,
    the running turn is already stopping, or too many steers are waiting.
    """
    if not enabled():
        raise SteerRefused(503, "steering is switched off (harness.steer.enabled)")
    text = (text or "").strip()
    if not text:
        raise SteerRefused(400, "nothing to steer with: the text is empty")
    max_chars = _limit("max_chars", DEFAULT_MAX_CHARS)
    if len(text) > max_chars:
        raise SteerRefused(
            413, f"a steer is at most {max_chars} characters; send this as a message")
    turn = sessions_io.get_current_turn(session_id)
    if turn is None:
        raise SteerRefused(
            409, "no turn is running on this session; send it as a message")
    if turn.source != "user":
        raise SteerRefused(
            409, f"the running turn is a {turn.source} turn; a message preempts it")
    payload = turn.payload if isinstance(turn.payload, dict) else {}
    if payload.get("kind") == "compact":
        raise SteerRefused(409, "the running turn is a /compact; it takes no steer")
    ev = sessions_io.get_cancel_event(session_id)
    if ev is not None and ev.is_set():
        raise SteerRefused(409, "the running turn is stopping; send it as a message")
    pending = _buffers.setdefault(session_id, [])
    max_pending = _limit("max_pending", DEFAULT_MAX_PENDING)
    if len(pending) >= max_pending:
        raise SteerRefused(
            429, f"{len(pending)} steers are already waiting for this turn")
    steer = Steer(steer_id=uuid.uuid4().hex[:10], session_id=session_id,
                  turn_id=turn.turn_id, text=text)
    pending.append(steer)
    logger.info("steer %s buffered for turn %s on %s (%d chars, %d waiting)",
                steer.steer_id, turn.turn_id, session_id, len(text), len(pending))
    return steer


def take(session_id: str, turn_id: str) -> list[Steer]:
    """Pop every steer buffered for `turn_id`, oldest first.

    A steer bound to another turn id stays where it is: it belongs to a turn
    whose end has not been settled yet, and only that turn's settle may take it.
    """
    pending = _buffers.get(session_id)
    if not pending:
        return []
    mine = [s for s in pending if s.turn_id == turn_id]
    if not mine:
        return []
    rest = [s for s in pending if s.turn_id != turn_id]
    if rest:
        _buffers[session_id] = rest
    else:
        _buffers.pop(session_id, None)
    return mine


def pending(session_id: str) -> int:
    return len(_buffers.get(session_id) or [])


def combined_text(steers: list[Steer]) -> str:
    """Several steers delivered at once read as one user message, in order —
    one row keeps the history's user/assistant alternation simple."""
    return "\n\n".join(s.text for s in steers)


def clear() -> None:
    """Tests only."""
    _buffers.clear()
