"""Runaway repetition while a reply streams (#5027).

`client.stream_chat` sends no `max_tokens`, and `stream_chunk_timeout_s`
resets on every chunk, so a model stuck in a degenerate loop — a Qwen thinking
block that repeats one paragraph, an answer that re-emits one line — streams
until the context window fills or someone presses Stop. Nothing on the path
reads what is being said. This module is the one thing that does, and it reads
it cheaply: `RunawayStreamWatch` is fed every delta of ONE channel (visible
text or reasoning, never mixed), checks nothing until the channel is long, and
then reads only a bounded tail.

Adapted from hermes-agent `agent/repetition_guard.py` (MIT): the detector
(`is_repetition_dominated`, `is_runaway_repetition`) and the watch's schedule
are theirs, the thresholds unchanged. What differs is the action, which is the
loop's (`loop._stream_iteration`): the iteration is discarded, retried once,
and a second hit ends the turn with a marker — see
`architecture/harness.md` "Runaway repetition".

Why the thresholds are not lower. A hit DISCARDS an iteration, so a false
positive costs a whole answer; legitimate repetition (asked-for repeats,
templated rows, a table whose lines share long prefixes) stays in the low KB
and must be delivered. Nothing is checked below `MIN_CHECK_CHARS` (16,000
characters); then a contiguous run of at least five exact repeats must cover
at least half of the tail, AND — when the tail has line structure — at most
half of its non-empty lines may be distinct.

Cost. The first check runs at `MIN_CHECK_CHARS`; the gap to the next doubles
until it reaches one tail window (`TAIL_CHARS`), then stays there, and each
check reads only the tail. So the total work is linear in the output, and the
watch never holds more than two tail windows plus the latest delta.
"""
from __future__ import annotations

import math
from collections import Counter

# Below this length the detector does not run: short text trivially contains
# repeated tokens.
MIN_FRAGMENT_LENGTH = 400
# Exact-repeat window; far beyond ordinary phrasing reuse (citations,
# headings, similar code).
_REPEAT_WINDOW = 60
# A window repeating at least this often is a signal even for short fragments.
_MIN_REPEAT_COUNT = 5
# "Repetition-dominated" = repeated windows cover at least this fraction.
_DOMINANCE_RATIO = 0.5
# Sampling bounds keep the periodic scan linear in its input.
_MAX_ANCHOR_SAMPLES = 32
_MAX_ANCHOR_MATCHES = 8
# A multi-line tail must be mostly copies of a few lines: batch output
# (distinct INSERT rows) shares long prefixes and trips the window scan, but
# every line is distinct; a loop re-emits the same lines.
_RUNAWAY_DISTINCT_LINE_RATIO = 0.5

#: The watch checks nothing until a channel has streamed this many characters
#: (hermes `STOP_PATH_MIN_CHARS`): real loops run 80k-350k characters, asked-for
#: repeats stay in the low KB.
MIN_CHECK_CHARS = 16_000
#: One check reads at most this much of the channel's latest text.
TAIL_CHARS = 4 * MIN_CHECK_CHARS

#: The text a turn ends on when the retry looped too. Shown to the user,
#: persisted as the turn's last assistant text, and what the model reads on
#: the next turn — never the looped bytes, which would re-seed the loop.
RUNAWAY_MARKER = (
    "[stopped: the reply degenerated into a repetition loop and was cut off. "
    "Nothing from the looping attempt was kept. Ask again, or rephrase.]"
)


def is_repetition_dominated(text: str) -> bool:
    """True when a contiguous run of at least five exact repetitions covers at
    least half of `text`. Fail-open (False) for short input."""
    if not isinstance(text, str):
        return False
    n = len(text)
    if n < MIN_FRAGMENT_LENGTH:
        return False
    if _line_repetition_dominated(text, n):
        return True
    return _window_count_dominated(text, n) or _periodic_run_dominated(text, n)


def _line_repetition_dominated(text: str, n: int) -> bool:
    """One normalized line, repeated, covers half the fragment."""
    counts = Counter(s for s in (line.strip() for line in text.splitlines()) if s)
    return any(c >= _MIN_REPEAT_COUNT and c * len(line) >= n * _DOMINANCE_RATIO
               for line, c in counts.items())


def _window_count_dominated(text: str, n: int) -> bool:
    """One 60-char window recurs often enough to cover half of `text`."""
    window = _REPEAT_WINDOW
    needed = max(_MIN_REPEAT_COUNT, math.ceil(n * _DOMINANCE_RATIO / window))
    counts: dict[str, int] = {}
    for i in range(n - window + 1):
        key = text[i: i + window]
        c = counts.get(key, 0) + 1
        if c >= needed:
            return True
        counts[key] = c
    return False


def _periodic_run_dominated(text: str, n: int) -> bool:
    """A dominant exact periodic run, found from evenly spaced anchors.

    Matching a 60-character anchor later supplies a candidate period;
    expanding `text[i] == text[i + period]` both ways recovers the whole run,
    so coverage is measured with the true repeating unit.
    """
    window = _REPEAT_WINDOW
    max_start = n - window
    if max_start < 1:
        return False
    step = max(1, (max_start + _MAX_ANCHOR_SAMPLES - 2) // (_MAX_ANCHOR_SAMPLES - 1))
    starts = list(range(0, max_start + 1, step))
    if starts[-1] != max_start:
        starts.append(max_start)
    rejected: list[tuple[int, int, int]] = []
    for start in starts:
        anchor = text[start: start + window]
        search_from = start + 1
        for _ in range(_MAX_ANCHOR_MATCHES):
            match = text.find(anchor, search_from)
            if match < 0:
                break
            period = match - start
            search_from = match + 1
            if any(lo <= start < hi and period % p == 0 for lo, hi, p in rejected):
                continue
            left, right = _expand_run(text, n, start, period, window)
            if (right - left >= _MIN_REPEAT_COUNT * period
                    and right - left >= n * _DOMINANCE_RATIO):
                return True
            rejected.append((left, right, period))
    return False


def _expand_run(text: str, n: int, start: int, period: int,
                matched: int) -> tuple[int, int]:
    left = start
    while left > 0 and text[left - 1] == text[left - 1 + period]:
        left -= 1
    right = start + matched
    while right + period < n and text[right] == text[right + period]:
        right += 1
    return left, right + period


def is_runaway_repetition(text: str) -> bool:
    """Repetition-dominated AND the runaway shape: when the text has line
    structure, at most half of its non-empty lines are distinct."""
    if not is_repetition_dominated(text):
        return False
    lines = [s for s in (line.strip() for line in text.splitlines()) if s]
    if len(lines) < _MIN_REPEAT_COUNT:
        return True  # no line structure to judge by: a dominated single-line loop
    return len(set(lines)) <= len(lines) * _RUNAWAY_DISTINCT_LINE_RATIO


class RunawayStreamWatch:
    """The runaway criterion applied while ONE channel streams.

    `feed(delta)` returns True once the channel has become a runaway loop.
    The first check runs at `min_chars`; the gap to the next doubles until it
    reaches one tail window, then stays there. A fixed stride keeps a loop
    that starts late in a long reply from streaming as long as the reply
    already was before a check sees it; each check reads only the tail and
    trims what is held to it, so total work is linear in the output.
    """

    __slots__ = ("_chars", "_next_check", "_parts", "_tail")

    def __init__(self, *, min_chars: int = MIN_CHECK_CHARS,
                 tail_chars: int = TAIL_CHARS) -> None:
        self._parts: list[str] = []
        self._chars = 0
        self._next_check = max(1, int(min_chars))
        self._tail = max(MIN_FRAGMENT_LENGTH, int(tail_chars))

    @property
    def chars(self) -> int:
        """Characters fed so far, the whole channel (not just the tail)."""
        return self._chars

    def feed(self, text: str) -> bool:
        if not text:
            return False
        self._parts.append(text)
        self._chars += len(text)
        if self._chars < self._next_check:
            return False
        self._next_check = self._chars + min(self._chars, self._tail)
        tail = "".join(self._parts)[-self._tail:]
        self._parts = [tail]
        return is_runaway_repetition(tail)


__all__ = [
    "MIN_CHECK_CHARS", "RUNAWAY_MARKER", "RunawayStreamWatch", "TAIL_CHARS",
    "is_repetition_dominated", "is_runaway_repetition",
]
