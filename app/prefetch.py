#!/usr/bin/env python3
"""
app/prefetch.py — Automatic context prefetch layer.

Extracts keywords from the user message, searches skills, facts, backlog
refs, recent sessions, and vault documents in parallel, then prepends a
<context> block so the agent gets relevant content without needing
explicit tool calls.

Maintains per-session conversation focus via keyword accumulation with
exponential decay. Short/vague messages benefit from accumulated context
about what the conversation is actually about.

Called by the chat/voice routers before every run_query() invocation —
use `prefetch_context_async` from coroutine code so the budgeted wait
happens off the event loop.
"""

import asyncio
import json
import os
import re
import threading
import time
import logging
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path

from agent_mcp.skills import (_score_skill, _query_tokens, load_skills_cached,
                              pseudo_query_index)
from agent_mcp._shared import _ENTITY_STOPWORDS
from agent_mcp.facts import (
    _extract_entities_from_query, _fact_query_tokens, _fact_score, _get_facts_sync,
)
from agent_mcp.session import _load_session_index, _score_session
from agent_mcp.vault import (_SESSION_EXPORT_RE, _qmd_daemon_search,
                             _qmd_strip_stopwords, strip_qmd_snippet)
from agent_mcp.vault import architecture_collections
from app.prompt_builder import PROMPT_BUDGET_CHARS, prompt_token_estimate, skills_push_enabled
from app.event_log import log_event
from app.sessions_io import ambient_clock_stamp, is_background_session_name
# The next-session channel (#1516). The drain itself is imported inside
# `_prefetch_prepare` beside the ambient one; the two caps are imported here
# because this module is the only place text gets charged before it reaches a
# turn, and the numbers belong to the store that sets them — a second copy here
# is what drifts. The memory eval's `sleep_notes` arm exists to price exactly
# this charge against the per-turn prefetch arm.
from app.next_session_notes import NEXT_SESSION_CONTENT_MAX, NEXT_SESSION_SUMMARY_MAX
from app.data_root import vault_root

logger = logging.getLogger("lloyd.prefetch")


# ── Leg failures are recorded, not just swallowed ─────────────────────────────
#
# Every retrieval leg is non-fatal by design, and until 2026-11-10 that also
# meant invisible: `_search_vault` turned a `QmdUnavailable` into `[]` with no
# log, so a qmd outage rendered exactly like "nothing in the vault matched" —
# to the model and to anyone reading server.err. The legs still return their
# empty answer (callers and tests rely on that), but they write the failure to
# a per-thread slot first. `_tracked` runs each leg in its pool thread, reads
# the slot and hands it back beside the result, so `_prefetch_run` knows which
# source was unavailable and can say so in the block.

_leg_state = threading.local()
_LEG_LOG_INTERVAL_S = 60.0
_leg_last_logged: dict[tuple[str, str], float] = {}
_leg_log_lock = threading.Lock()


def _note_leg_failure(leg: str, exc: BaseException) -> None:
    """Record a swallowed failure on this thread and log it, at most once a
    minute per (leg, exception class) so an outage costs one line, not one per
    turn per ladder step."""
    cls = type(exc).__name__
    _leg_state.failure = cls
    now = time.monotonic()
    key = (leg, cls)
    with _leg_log_lock:
        last = _leg_last_logged.get(key, 0.0)
        if now - last < _LEG_LOG_INTERVAL_S:
            return
        _leg_last_logged[key] = now
    logger.warning("prefetch: %s leg failed (%s: %s); rendered as no hits this turn",
                   leg, cls, str(exc)[:200])


def _tracked(fn, *args):
    """Run one leg and return `(result, failure_class_or_None)`."""
    _leg_state.failure = None
    try:
        res = fn(*args)
    except Exception as exc:  # noqa: BLE001 — recorded, then re-raised
        _note_leg_failure(getattr(fn, "__name__", "leg"), exc)
        raise
    return res, getattr(_leg_state, "failure", None)


#: Which sources a failed leg makes unavailable, for the note in the block.
_LEG_SOURCE = {"vault": "vault search", "vault_vec": "vault search",
               "facts": "entity facts", "sessions": "recent-session search",
               "skills": "skill matching", "backlog": "backlog lookup"}


def _format_unavailable(failed: dict[str, str], have: dict[str, bool]) -> str:
    """One line naming each source that failed AND contributed nothing.

    A vault outage is only reported when both vault legs failed (one leg
    landing hits means the source answered). Empty string when nothing is
    worth saying."""
    sources: dict[str, str] = {}
    for leg, cls in failed.items():
        src = _LEG_SOURCE.get(leg)
        if not src or have.get(src):
            continue
        if src == "vault search" and not ({"vault", "vault_vec"} <= set(failed)):
            continue
        sources.setdefault(src, cls)
    if not sources:
        return ""
    names = ", ".join(f"{s} ({c})" for s, c in sorted(sources.items()))
    return (f"<retrieval_unavailable>{names} failed this turn, so their absence "
            f"below is not evidence that nothing relevant exists; call the "
            f"matching tool if it matters.</retrieval_unavailable>")

# ── Tuning ────────────────────────────────────────────────────────────────────

SKILL_THRESHOLD_FIRST = 3.0     # minimum score to inject first skill (full body)
SKILL_THRESHOLD_SECOND = 4.0    # minimum score to inject second skill (excerpt only)
SKILL_BODY_MAX = 6000           # chars, first skill
SKILL_EXCERPT_MAX = 500         # chars, second skill
# A skill longer than its cut used to lose everything past it, and the
# rules nightly consolidation appends go at the bottom — e.g. the
# autonomy-data-pipeline HARD RULEs sat ~10k chars past the 6000 cut and
# never reached the model on this route (#657). The lines written as hard
# constraints are carried through, bounded, after the head.
SKILL_CONSTRAINTS_MAX = 1000    # chars of carried constraints, first skill
SKILL_EXCERPT_CONSTRAINTS_MAX = 300  # same, second skill
_HARD_CONSTRAINT_RE = re.compile(
    r"\b(?:MUST(?: NOT)?|NEVER|DO NOT|ALWAYS|CRITICAL|HARD RULE)\b|\bIMPORTANT:"
)

# ── Skill-injection telemetry (#435) ──────────────────────────────────────────
# What gets *recorded* is a different set from what gets injected, and the two
# gates below are deliberately not the same number. `SKILL_THRESHOLD_FIRST`
# decides what a turn is handed; recording against it would emit a
# `landed: false` row only when three skills crossed 3.0 or the #2 slot sat in
# [3.0, 4.0) — rare — so the instrument would report a healthy zero at the one
# question it exists to answer.
#
# An *offer* is therefore any skill scoring strictly above `SKILL_REPORT_FLOOR`.
# `0.0` is the scorer's own floor, not a guess: `_score_skill(...,
# require_metadata_hit=True)` returns exactly 0.0 for a skill with no
# name/desc/tag token hit however much its body matched, so `> 0` is the whole
# band the matcher had a signal about.
#
# `SKILL_REPORT_TOP_K` then bounds how much of that band is written per turn.
# Measured 2026-09-24 over the first real message of 382 recent sessions against
# the 187 cached skills, scoring above 0 is not a near-miss tail — it is most of
# the corpus every turn: mean 110.5, median 88, p90 179, max 183 offers (the
# modal score is 3.2, i.e. sitting on the injection threshold, because scores
# scale with corpus frequency rather than with query specificity). Uncapped that
# is ~110 rows per prefetched turn. Rank is the only quantity comparable across
# turns, and only ranks 1 and 2 can ever render (full body, then excerpt at
# `SKILL_THRESHOLD_SECOND`), so the informative band is a few places below the
# renderable one: K = 4× the render cap of 2, costing ≤ 8 rows/turn against the
# ~770 rows a busy session's whole log holds today. Raising K is a scope call a
# person owns — see the `needs-human` clause on #435 — not something to widen
# silently from here.
#
# What the bound costs is the other half of this record, and #1815 ruled on it:
# a skill scoring below rank 8 emits no `prefetch.skill_match` row
# however often it would have applied. Its absence from a window of these rows is
# this instrument censoring — a reading the instrument cannot make, never a
# liveness reading. 93 of the 193 library skills sat below rank 8 on 2026-09-28.
# Deepening the store does not buy the reading back: more days deepen the record of
# ranks 1-8 only, and leave a below-rank-8 skill with no rows at all, so
# no staleness or retirement threshold is derivable from these rows at any
# window depth. `scripts/skill_lint.py` therefore renders such a skill under
# `USAGE_UNMEASURED_LABEL = "unmeasured"`, beside the ceiling that produced it.
SKILL_REPORT_FLOOR = 0.0
SKILL_REPORT_TOP_K = 8
SKILL_MATCH_EVENT = "prefetch.skill_match"
FACT_MAX_ENTITIES = 2           # top N entities to look up
FACT_MAX_PER_ENTITY = 3         # top N facts per entity (by confidence)
MIN_MESSAGE_LEN = 10            # skip prefetch for very short messages

# Hard latency budget for the parallel prefetch phase. Any subtask not
# finished within this window is dropped for the current turn.
#
# Measured 2026-09-03 on this host, warm process (see architecture/subliminal.md):
#   skills     ~1ms      token sets memoized on the cached skill dicts
#                        (was ~83ms re-tokenizing 1.5MB of bodies per turn)
#   facts      ~5ms      warm; ~150ms once per process for the entity index
#   backlog    ~2ms      incremental mtime scan (was ~216ms yaml rebuild
#                        every 60s — the main reason facts got starved)
#   sessions   <5ms      temporal queries only
#   vault lex  6ms hot / 80-160ms per novel call; the leg runs 1-4 short
#                        sub-queries and stops issuing new ones near the
#                        deadline, so it lands with whatever it has
#   vault vec  ~52ms p50 / ~57ms p90 after the lex leg (86-query prefetch
#                        eval, 2026-09-24) — the fork's in-memory VecIndex
#                        replaced the per-collection exact scans that made it
#                        1.1-3.0s. It is waited on inside the budget and its
#                        hits are fused with the lex leg's on the SAME turn;
#                        only when the daemon is busy (it serializes) does it
#                        straggle, and then its result carries over to the
#                        next turn (VAULT_CARRY_MAX_AGE_S) as before.
# 300ms keeps first-token latency predictable for the voice pipeline.
PREFETCH_BUDGET_MS = 300

# Vault search settings
VAULT_MAX_RESULTS = 5           # top N vault documents to inject
VAULT_SNIPPET_MAX = 500         # chars per vault snippet
# The ambient summary is rendered verbatim into <ambient-signals>, and it was
# the one injected field with no byte cap (#1013): the schema asks producers
# for "<120 chars ideal", which is advice, not a bound. Capped at the RENDER
# site, not the enqueue site, because peek_ambient_prefetch serves the stored
# entry to the debug endpoint and truncating storage would hide the real
# payload there. ~5x the longest summary ever persisted (49 chars).
AMBIENT_SUMMARY_MAX = 240       # chars per ambient summary line
VAULT_MIN_SCORE = 0.5           # minimum relevance score (0.3 was too noisy)
VAULT_MIN_QUERY_LEN = 25        # skip vault search for short/vague messages
# Collections the prefetch vault leg searches. facts and skills have
# dedicated workers; personal/people are left to the explicit tool.
# architecture/autonomy/backlog were added 2026-09-03 — 8 of the 20 eval
# queries expect docs there, and the agent's own design docs and task notes
# are exactly what it needs mid-task. Warm lex cost 6→9 collections: +5-30ms.
#
# `"architecture"` below is a SLOT, not a name that reaches the daemon: it is
# replaced at import by whatever `architecture_collections()` says the one
# `vault_search.architecture` switch names — `architecture` alone under `vault`,
# `lloyd-architecture` alone under `repo`, and both under the deployed `both`,
# which makes this a ten-name request on this host. The mapping used to live here
# as a `== "repo"` ternary, which honoured one of the three modes, so `both`
# widened the explicit tools' fan-out and left this leg searching the vault's
# stale clone of the architecture docs as though it were current (#4392). A list
# narrower than `VAULT_SEGMENTS` is still the right shape here — prefetch stays
# scope-restricted: its own subset, `[:limit]` back with no fold, none of the
# global-fusion payload — but the architecture half of it is the switch's
# decision read through the export, never a second copy of it.
VAULT_COLLECTION_SLOTS = ["memory", "knowledge", "projects", "lloyd", "work", "sessions",
                          "architecture", "autonomy", "backlog"]


def _derive_vault_collections(mode: str | None = None) -> list[str]:
    """`VAULT_COLLECTION_SLOTS` with its `architecture` slot replaced by the
    name(s) `vault_search.architecture` decides — one under `vault` or `repo`, both
    under `both`, in `agent_mcp.vault`'s order. `mode` overrides the config for a
    reader asking what the other arms would name; production passes nothing."""
    out: list[str] = []
    for slot in VAULT_COLLECTION_SLOTS:
        out.extend(architecture_collections(mode) if slot == "architecture" else [slot])
    return out


VAULT_COLLECTIONS = _derive_vault_collections()
VAULT_CARRY_MAX_AGE_S = 900.0   # max age of a carried-over vault result (either leg)
# The lex leg is waited on for at most this long once every other required
# worker has landed. A term the daemon has never seen costs 0.5-1.3s on
# first sight (FTS pages cold) and 6-50ms after — so on the first turn of a
# new topic the leg straggles and its result carries over, like the hybrid
# leg, instead of pinning the turn at the full budget for nothing.
VAULT_LEX_SOFT_WAIT_MS = 150
VAULT_LEX_STRAGGLE_MAX_S = 2.0  # ladder deadline once it is straggling
# Slots in the injected vault section reserved for carried-over hits when
# both fresh and carried results exist. Lex scores are normalized per
# query, so five confident-looking lex misses used to crowd out a correct
# semantic hit carried from the previous turn (2 of 20 eval queries).
VAULT_CARRIED_MIN_SLOTS = 2
# qmd's lex leg is FTS5 with implicit AND: every term must match, `OR` is
# not passed through, and one unmatched term returns nothing (measured
# 2026-09-03: "alfie servo shoulder pid" → 2 hits, "+ zzzqqq" → 0). So the
# in-budget lex leg runs a few SHORT sub-queries and, when one returns
# nothing, drops its lowest-weight term and retries.
VAULT_LEX_MAX_TERMS = 4         # terms per lex sub-query
VAULT_LEX_MIN_TERMS = 2         # ladder floor — don't go below this
VAULT_LEX_MAX_CALLS = 6         # hard cap on daemon round-trips per turn

# Backlog task-ID reference detection. Task IDs in user text ("what's left on
# #294", "302 is resolved") frequently lose the fact-lookup competition
# against entities that share common words ("deep", "prompt"). Backlog ref
# injection is a precision-first parallel source: cast a wide net with a
# regex, filter by live-task existence, inject current title/status/priority
# directly. No dependency on whether a fact entity exists for the task.
# Regex captures `#(\d{2,6})(?!\d)` OR plain 3-4 digit numeric tokens
# surrounded by non-digits (so a bare `20260421` yields no matches — both
# sides digit). The `#` arm's right boundary matters as much as its budget:
# without it `#20260421` captured `2026`, and the existence gate in
# `_search_backlog_refs` then CONFIRMED the truncated id instead of rejecting
# it, because live task ids are dense (#4393). `#` is unambiguous, so that
# arm's budget reaches 6 digits; the bare arm is deliberately left capped at
# 3-4, since a bare 5-6 digit run is usually a year, a port or a timestamp.
_TASK_REF_RE = re.compile(r'(?:#(\d{2,6})(?!\d)|(?<!\d)(\d{3,4})(?!\d))')
# Bare (un-hashed) numbers are additionally rejected when the surrounding
# text marks them as a unit or a code rather than a task id. Live task ids
# span 9..387, which collides with HTTP status codes and millisecond values
# ("returned a 302", "PREFETCH_BUDGET_MS = 300"). `#NNN` is never filtered.
_TASK_REF_UNIT_AFTER = re.compile(
    r"^\s?(?:ms|s|secs?|seconds?|mins?|minutes?|hrs?|hours?|px|pt|%|k|kb|mb|gb|tb|"
    r"fps|hz|khz|mhz|ghz|tok|tokens?|chars?|lines?|bytes?|rows?|cols?|files?|"
    r"turns?|msgs?|messages?|items?|entries|results?|skills?|sessions?)\b",
    re.IGNORECASE,
)
_TASK_REF_CTX_BEFORE = re.compile(
    r"(?:\bhttps?|\bstatus|\bcode|\berror|\bport|\bpid|\bgpu|\bcuda|\bversion|"
    r"\bv|\breturn(?:ed|s)?|\bexit(?:ed)?|\bline|\bpage|\bbudget(?:_ms)?|=)"
    r"\s*(?:(?:a|an|the|with|as|is|was|of)\s+)?$",
    re.IGNORECASE,
)
BACKLOG_MAX_REFS = 3            # cap per turn to avoid token bloat
BACKLOG_CACHE_TTL = 60.0        # re-stat the backlog dir every minute
BACKLOG_BODY_EXCERPT_MAX = 300  # chars of task body to include in injection

# Continuation messages don't benefit from a skills_search nudge.
# Matches openers like "ok", "please continue", "yes please", "let's go".
# Only the closed forms of "please …" and "let's …" count: "please review
# the module" and "let's build a new feature" start new work, and the old
# `please\s+\w+` / `let'?s\s+\w+` alternatives swallowed them.
_CONTINUATION_RE = re.compile(
    r"^\s*(ok\.?|okay\.?|yes\.?|yeah\.?|sure\.?|yep\.?|yup\.?|nope\.?|great\.?|"
    r"perfect\.?|alright\.?|got\s+it|sounds\s+good|"
    r"please\s+(?:continue|proceed|go\s+ahead|carry\s+on|keep\s+going)|"
    r"continue|proceed|carry\s+on|"
    r"let'?s\s+(?:go|continue|proceed|carry\s+on|keep\s+going|move\s+on|do\s+(?:it|that|this))|"
    r"go\s+ahead|thank\s+you|thanks\.?|cool\.?|"
    r"we'?re\s+back|we'?re\s+good|that'?s\s+(right|correct|good|fine)|"
    r"makes\s+sense|sounds\s+right)\b",
    re.IGNORECASE,
)

# Conversation focus tracking
FOCUS_DECAY = 0.75              # decay factor per turn for keyword weights
FOCUS_TOP_K = 6                 # top N focus keywords to enrich vault queries
FOCUS_MIN_WEIGHT = 0.3          # minimum weight to include a keyword
FOCUS_EXTRACT_INTERVAL = 5      # extract secondary-model topics every N turns
FOCUS_MAX_SESSIONS = 50         # max tracked sessions (LRU eviction)

#: #4032. A message with fewer content words than this gives the facts and
#: skills legs nothing topical to match on, so with
#: `prefetch.followup.focus_legs` on they are searched with the focus-enriched
#: query instead of the raw message. Counted by `_extract_focus_keywords`, the
#: module's own noise-filtered count, so "and what about the other one?" is one
#: content word (`other`), not six.
FOLLOWUP_MAX_CONTENT_WORDS = 8

# Noise words for focus keyword extraction, tuned for conversational
# messages rather than search queries.
_FOCUS_NOISE = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "could",
    "should", "may", "might", "shall", "can", "need", "must",
    "i", "me", "my", "we", "our", "you", "your", "he", "she", "it",
    "they", "them", "their", "its", "his", "her",
    "this", "that", "these", "those", "what", "which", "who", "whom",
    "how", "when", "where", "why",
    "in", "on", "at", "to", "for", "of", "with", "by", "from", "about",
    "into", "through", "during", "before", "after", "between",
    "and", "or", "but", "not", "no", "nor", "so", "if", "then",
    "just", "also", "very", "really", "quite", "too", "much",
    "ok", "okay", "yeah", "yes", "nah", "sure", "right",
    "lets", "let", "go", "going", "get", "got", "getting",
    "want", "wants", "wanted", "know", "knows", "knew",
    "think", "thinks", "thought", "look", "looking", "looked",
    "take", "takes", "took", "make", "makes", "made",
    "now", "some", "any", "all", "each", "every", "both",
    "up", "out", "over", "down", "off", "away",
    "here", "there", "thing", "things", "stuff",
    "left", "done", "next", "back", "ready", "still", "already",
    "tell", "show", "give", "put", "run", "running", "ran",
    "come", "came", "see", "saw", "seen", "say", "said",
    "try", "tried", "use", "used", "using", "work", "working", "worked",
    "start", "started", "stop", "stopped", "keep", "kept",
    "set", "check", "handle", "update", "updated", "well", "good",
    "bit", "lot", "way", "something", "anything", "everything",
    "like", "going", "first", "last", "new", "old", "one", "two",
}


def _extract_focus_keywords(text: str) -> list[str]:
    """Extract content-bearing keywords from a message, filtering noise.

    Trailing punctuation is stripped so a sentence-final word ("servo.")
    accumulates onto the same key as its mid-sentence form ("servo").
    Internal dots/hyphens are kept (config.yaml, plan-mode).
    """
    words = re.findall(r"[a-z][a-z0-9_\-\.]{1,}", text.lower())
    out = []
    for w in words:
        w = w.rstrip(".-_")
        if len(w) >= 2 and w not in _FOCUS_NOISE:
            out.append(w)
    return out


class SessionFocus:
    """Tracks conversation focus for a single session via keyword accumulation.

    Instances are touched from the event-loop thread (update, topic
    extraction) and from prefetch worker threads (enrich_query, vault
    carry-over), so every mutation goes through `_lock`.
    """

    __slots__ = ("keyword_weights", "turn_count", "topics", "topics_turn",
                 "last_access", "pending_vault", "_lock")

    def __init__(self):
        self.keyword_weights: dict[str, float] = {}
        self.turn_count: int = 0
        self.topics: list[str] = []       # secondary-model-extracted topic phrases
        self.topics_turn: int = 0          # turn when topics were last attempted
        self.last_access: float = time.monotonic()
        # leg -> (monotonic_ts, results) from vault stragglers (lex and/or
        # hybrid) — consumed by the next turn and merged into its own hits.
        self.pending_vault: dict[str, tuple[float, list[dict]]] = {}
        self._lock = threading.Lock()

    def update(self, text: str):
        """Add keywords from new message, decay old weights."""
        with self._lock:
            self.turn_count += 1
            self.last_access = time.monotonic()

            # Decay all existing weights
            for k in list(self.keyword_weights):
                self.keyword_weights[k] *= FOCUS_DECAY
                if self.keyword_weights[k] < 0.1:
                    del self.keyword_weights[k]

            # Add new keywords with weight 1.0
            for kw in _extract_focus_keywords(text):
                self.keyword_weights[kw] = self.keyword_weights.get(kw, 0) + 1.0

    def _top_keywords_locked(self, n: int) -> list[str]:
        if not self.keyword_weights:
            return []
        sorted_kw = sorted(self.keyword_weights.items(), key=lambda x: -x[1])
        return [kw for kw, w in sorted_kw[:n] if w >= FOCUS_MIN_WEIGHT]

    def top_keywords(self, n: int = FOCUS_TOP_K) -> list[str]:
        """Return top N keywords by accumulated weight."""
        with self._lock:
            return self._top_keywords_locked(n)

    def enrich_query(self, text: str) -> str:
        """Combine current message with accumulated focus for better vault search.

        If the message is short/vague, focus keywords provide the missing context.
        If the message is already specific, focus keywords reinforce the topic.
        Keywords already present in the message are not appended again —
        the old version re-added every word of the current message as its
        own "focus", doubling the query for no gain.
        """
        parts = [text]
        text_tokens = set(re.findall(r"\w+", text.lower()))
        with self._lock:
            topics = list(self.topics)
            top = self._top_keywords_locked(FOCUS_TOP_K)

        # Secondary-model topics first (highest quality signal), then keywords
        if topics:
            parts.append(" ".join(topics))
        top = [k for k in top if k not in text_tokens]
        if top:
            parts.append(" ".join(top))

        return " ".join(parts)

    def lex_subqueries(self, text: str) -> list[list[str]]:
        """Short term lists for the AND-semantics lex leg, best first.

        1. The message's own content terms, highest focus weight first
           (recurring topic words win ties), capped at VAULT_LEX_MAX_TERMS.
        2. The top focus keywords, when they differ from (1) — this is what
           gives "what about the D term?" its servo/shoulder context.
        3. Up to two secondary-model topic phrases.
        """
        msg_terms = _lex_terms(text)
        with self._lock:
            weights = dict(self.keyword_weights)
            top = self._top_keywords_locked(VAULT_LEX_MAX_TERMS * 3)
            topics = list(self.topics[:2])
        order = {t: i for i, t in enumerate(msg_terms)}
        msg_terms.sort(key=lambda t: (-weights.get(t, 0.0), order[t]))
        queries: list[list[str]] = []
        if msg_terms:
            queries.append(msg_terms[:VAULT_LEX_MAX_TERMS])
        # Prior-turn context: the strongest focus keywords NOT in this
        # message. Fresh words carry weight 1.0 and decayed ones ≤0.75, so
        # the raw top-K is dominated by the current message and would just
        # repeat sub-query 1.
        msg_set = set(msg_terms)
        prior = [k for k in top if k not in msg_set][:VAULT_LEX_MAX_TERMS]
        if prior:
            queries.append(prior)
        for phrase in topics:
            terms = _lex_terms(phrase)
            if terms and all(set(terms) != set(q) for q in queries):
                queries.append(terms[:VAULT_LEX_MAX_TERMS])
        return queries

    def needs_topic_extraction(self) -> bool:
        """Should we fire a secondary-model topic extraction call?"""
        return (
            self.turn_count >= 3  # need enough context
            and (self.turn_count - self.topics_turn) >= FOCUS_EXTRACT_INTERVAL
        )

    def mark_topic_attempt(self):
        """Record that an extraction call was made, whatever it returned.

        Without this, an empty/failed extraction left `topics_turn` at its
        old value and `needs_topic_extraction()` re-fired the model call on
        every subsequent turn instead of every FOCUS_EXTRACT_INTERVAL.
        """
        with self._lock:
            self.topics_turn = self.turn_count

    def set_topics(self, topics: list[str]):
        """Set secondary-model-extracted topics."""
        with self._lock:
            self.topics = topics[:5]
            self.topics_turn = self.turn_count

    def stash_vault(self, results: list[dict], leg: str = "hybrid"):
        """Store a vault leg's result for the next turn."""
        with self._lock:
            self.pending_vault[leg] = (time.monotonic(), results)

    def take_vault(self, max_age_s: float = VAULT_CARRY_MAX_AGE_S) -> list[dict]:
        """Pop and merge the carried-over vault results that are still fresh.
        Hybrid first (it is the superset), lex fills in anything it missed."""
        with self._lock:
            pv = self.pending_vault
            self.pending_vault = {}
        now = time.monotonic()
        merged: dict[str, dict] = {}
        for leg in ("hybrid", "lex"):
            item = pv.get(leg)
            if not item or (now - item[0]) > max_age_s:
                continue
            for r in item[1]:
                key = r.get("file") or r.get("title") or ""
                if key not in merged or r.get("score", 0) > merged[key].get("score", 0):
                    merged[key] = r
        return sorted(merged.values(), key=lambda r: -float(r.get("score", 0) or 0))


# Per-session focus state (in-memory, lost on restart — that's fine)
_session_focus: dict[str, SessionFocus] = {}
_focus_lock = threading.Lock()


def _get_session_focus(session_id: str | None) -> SessionFocus | None:
    """Get or create focus tracker for a session. Returns None if no session_id."""
    if not session_id:
        return None

    with _focus_lock:
        # LRU eviction
        if len(_session_focus) >= FOCUS_MAX_SESSIONS and session_id not in _session_focus:
            oldest = min(_session_focus, key=lambda k: _session_focus[k].last_access)
            del _session_focus[oldest]

        focus = _session_focus.get(session_id)
        if focus is None:
            focus = _session_focus[session_id] = SessionFocus()
        return focus


# ── Short follow-ups: which query the facts and skills legs get (#4032) ───────
#
# The vault legs have searched the conversation focus since the tracker existed:
# `SessionFocus.enrich_query` and `SessionFocus.lex_subqueries` are read by
# `_search_vault`, `_search_vault_lex` and `_search_vault_hybrid_and_stash`, and
# by no other production path. The facts and skills legs were still handed the raw
# message, and on a short follow-up
# that is not merely thin — measured 2026-11-11 over a two-turn prefix about the
# qmd daemon, the follow-up "and what about the other one?" reduces the entire
# skills-leg query to the token `other`, while the facts leg's fuzzy entity
# matcher returns seven near-matches for the word "one" (`Checkmate-in-One`,
# `Capital One`, `Shantanu`) against the focus-enriched form's
# `qmd daemon` (5.5) and `QMD` (5.15). So the facts leg does not come back empty
# on a follow-up; it comes back wrong, and there is no score floor between the
# match and the rendered `<facts>` block (`_search_fact_records`).
#
# The switch below is the experiment, and it ships ON: the A/B over
# `eval/prefetch_followup_queries.yaml` ran on 2026-11-27
# (`eval/run_prefetch_followup_eval.py --arm raw,focus`), was re-run on 2026-12-20 with
# the same table, and `config.yaml` turns the arm on on the strength of it — the
# figures, the adoption rule and the bound on that rule's third clause are in
# `eval/measurements/prefetch-followup-2026-11-27.md`. The default below stays False, so
# a config that never mentions the key still sends exactly the query strings it sent
# before the arm existed.


def followup_focus_legs_enabled() -> bool:
    """`prefetch.followup.focus_legs` (#4032). Default, failure and junk: False.

    Fail-closed on purpose. The arm is measured and `config.yaml` ships it on
    (#4296's rule, `eval/measurements/prefetch-followup-2026-11-27.md`), but the
    default here is what a config that never mentions the key gets, and a typo in
    `config.yaml` must not silently change what the facts and skills legs search.
    """
    try:
        from app.config import CONFIG

        val = (((CONFIG.get("prefetch") or {}).get("followup") or {})
               .get("focus_legs", False))
    except Exception:  # noqa: BLE001
        return False
    if isinstance(val, str):
        return val.strip().lower() in ("true", "on", "yes", "1")
    return val is True


def _facts_skills_query(text: str, focus: SessionFocus | None) -> str:
    """The query the facts and skills legs search for this turn (#4032).

    With the key off — the default in this file, though `config.yaml` ships it on
    (#4296's rule) — this returns `text` unchanged, so a config that never mentions
    the key sends exactly the query strings it sent before the arm existed.
    With it on, a follow-up of fewer than `FOLLOWUP_MAX_CONTENT_WORDS` content
    words gets `focus.enrich_query(text)`: the prior-turn keywords and topics the
    vault legs already search. A message with no focus tracker to ask, or one
    long enough to carry its own topic, is left alone.

    Only these two legs take it. `_search_recent_sessions` fires on a temporal
    regex over the literal message and scores recent session titles, and
    `_search_backlog_refs` extracts `#NNN` task ids out of it; neither is a topic
    search, so appended keywords would move both without asking the topic
    anything.
    """
    if focus is None or not followup_focus_legs_enabled():
        return text
    if len(_extract_focus_keywords(text)) >= FOLLOWUP_MAX_CONTENT_WORDS:
        return text
    return focus.enrich_query(text)


# ── Skill cache ───────────────────────────────────────────────────────────────
#
# The cache itself lives in `agent_mcp.skills` (one per process, shared with
# `skills_search`); see `load_skills_cached` there for the signature rule.

def _get_skills_cached() -> list[dict]:
    """The shared loaded-skill cache (`agent_mcp.skills.load_skills_cached`).

    Kept as this module's name because tests and the eval runners patch it to
    hand `_search_skills` a controlled inventory.
    """
    return load_skills_cached()


# ── Backlog index cache ───────────────────────────────────────────────────────
#
# task_id -> {title, status, priority, board, body_excerpt}. The directory is
# re-stat'ed every BACKLOG_CACHE_TTL seconds (~1-2ms for ~330 files) and only
# files whose mtime changed are re-read and re-parsed. The previous
# implementation re-read and yaml-parsed every file each rebuild (~216ms of
# GIL-held CPU landing inside the prefetch budget once a minute).

_backlog_id_cache: dict[int, dict] = {}
_backlog_id_cache_ts: float = 0.0
_backlog_file_cache: dict[str, tuple[int, int, dict]] = {}  # name -> (mtime_ns, tid, entry)
_backlog_lock = threading.Lock()
_BACKLOG_NAME_RE = re.compile(r'^(\d+)[-_].*\.md$')


def _parse_backlog_frontmatter(content: str) -> tuple[dict, str]:
    """Silent YAML-frontmatter split. Unlike agent_mcp.backlog.parse_frontmatter,
    this does NOT print to stderr on parse failures (several backlog files
    have malformed YAML and we rebuild the index every BACKLOG_CACHE_TTL — a
    noisy warning per rebuild would flood server.err). Returns ({}, content)
    on any parse error so the body-level title extraction still works."""
    if not content.startswith("---"):
        return {}, content
    parts = content.split("---", 2)
    if len(parts) < 3:
        return {}, content
    try:
        import yaml
        fm = yaml.safe_load(parts[1]) or {}
        if not isinstance(fm, dict):
            fm = {}
    except Exception:
        fm = {}
    return fm, parts[2].strip()


def _parse_backlog_file(path: str) -> dict:
    """Read one backlog task file into an index entry."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        content = fh.read()
    fm, body = _parse_backlog_frontmatter(content)
    # Title = first non-empty line of body, stripping leading "# "
    title = ""
    body_lines = body.splitlines()
    for line in body_lines:
        stripped = line.strip()
        if stripped:
            title = stripped.lstrip("#").strip()
            break
    if not title:
        title = Path(path).stem
    # Body excerpt: everything after the title line, up to
    # BACKLOG_BODY_EXCERPT_MAX chars.
    body_rest = "\n".join(body_lines[1:]).strip() if body_lines else ""
    return {
        "title":        title,
        "status":       fm.get("status", "?"),
        "priority":     fm.get("priority", "?"),
        "board":        fm.get("board", "?"),
        "body_excerpt": body_rest[:BACKLOG_BODY_EXCERPT_MAX],
    }


def _get_backlog_index() -> dict[int, dict]:
    """Return {task_id: {title, status, priority, board, body_excerpt}} for
    all live backlog tasks. Re-stat'ed every BACKLOG_CACHE_TTL seconds and
    re-parsed per changed file; stale cache retained on rescan failure
    rather than breaking prefetch."""
    global _backlog_id_cache, _backlog_id_cache_ts, _backlog_file_cache
    now = time.monotonic()
    if now - _backlog_id_cache_ts <= BACKLOG_CACHE_TTL and _backlog_id_cache:
        return _backlog_id_cache
    with _backlog_lock:
        now = time.monotonic()
        if now - _backlog_id_cache_ts <= BACKLOG_CACHE_TTL and _backlog_id_cache:
            return _backlog_id_cache
        try:
            backlog_dir = vault_root() / "backlog"
            new_cache: dict[int, dict] = {}
            new_files: dict[str, tuple[int, int, dict]] = {}
            if backlog_dir.exists():
                with os.scandir(backlog_dir) as it:
                    for e in it:
                        m = _BACKLOG_NAME_RE.match(e.name)
                        if not m or not e.is_file():
                            continue
                        try:
                            mtime = e.stat().st_mtime_ns
                        except OSError:
                            continue
                        prev = _backlog_file_cache.get(e.name)
                        if prev is not None and prev[0] == mtime:
                            _, tid, entry = prev
                        else:
                            tid = int(m.group(1))
                            try:
                                entry = _parse_backlog_file(e.path)
                            except Exception:
                                continue
                        new_files[e.name] = (mtime, tid, entry)
                        new_cache[tid] = entry
            _backlog_id_cache = new_cache
            _backlog_file_cache = new_files
            _backlog_id_cache_ts = now
        except Exception:
            pass  # keep stale cache rather than break prefetch
        return _backlog_id_cache


# ── Search helpers ────────────────────────────────────────────────────────────

def _search_skills(query_tokens: set[str],
                   skills: list[dict] | None = None) -> list[tuple[float, dict]]:
    """Return every skill above `SKILL_REPORT_FLOOR`, scored, sorted descending.

    This is the turn's *offer* set (#435) — everything the matcher surfaced,
    including what never got rendered. It is not what gets injected:
    `_injectable_skills` applies the injection gate to that, so widening the
    record did not widen the prompt, and a caller asking "would this be
    injected?" must pass the result through `_injectable_skills`.

    Uses the metadata-hit-required scoring (see skills._score_skill). A skill
    with zero name/desc/tag match scores 0.0 regardless of body accidents —
    fixes #311 where generic stopword queries pulled powerpoint/youtube skills
    into graph-classifier sessions, and is also what keeps the offer set finite.

    `skills` replaces the live inventory, so the skill-activation gate (#711)
    can judge a candidate SKILL.md through this function rather than a copy.
    """
    scored = []
    # One config read and one stat per turn, not one per skill (#1490).
    pq = pseudo_query_index()
    for skill in (_get_skills_cached() if skills is None else skills):
        score = _score_skill(skill, query_tokens, require_metadata_hit=True,
                             pseudo_queries=pq)
        if score > SKILL_REPORT_FLOOR:
            scored.append((score, skill))
    scored.sort(key=lambda x: -x[0])
    return scored


#: Plan B. The skill a plan-mode turn is always handed, whatever the user typed.
PLAN_MODE_SKILL = "plan-mode-authoring"


def _pin_skill(scored: list[tuple[float, dict]], name: str,
               skills: list[dict] | None = None) -> list[tuple[float, dict]]:
    """`scored` with skill `name` moved to the top at an injectable score.

    How plan mode binds `PLAN_MODE_SKILL` since the 2026-11-09 review. It used to
    add synthetic tokens (`plan`, `mode`, `authoring`, …) to the user's query,
    which reached the right skill by steering the scorer — and inflated every
    other skill with a `plan` or `mode` in its metadata, so the second slot's
    excerpt went to whichever planning-adjacent skill shared a word with the
    bait rather than to what the message was about. Pinning leaves the user's
    own tokens to choose everything after slot one. The pinned score is the
    larger of its own score and the top score (at least `SKILL_THRESHOLD_FIRST`),
    so the rendered `score=` and the telemetry row never claim less than it was
    given. A name not in the live inventory leaves `scored` unchanged.
    """
    skill = next((s for s in (_get_skills_cached() if skills is None else skills)
                  if s.get("name") == name), None)
    if skill is None:
        logger.debug("prefetch: pinned skill %r is not live; nothing pinned", name)
        return scored
    own = next((sc for sc, s in scored if s.get("name") == name), 0.0)
    top = scored[0][0] if scored else 0.0
    rest = [(sc, s) for sc, s in scored if s.get("name") != name]
    return [(max(own, top, SKILL_THRESHOLD_FIRST), skill)] + rest


def _search_skills_for_turn(query_tokens: set[str], text: str,
                            session_id: str | None) -> list[tuple[float, dict]]:
    """The skills leg as a turn runs it: `_search_skills`, then — for a chat
    session with `skills.embed_fusion` on — the embedding re-order of its top
    offers (`app.skill_embed_rank`, 2026-11-09). Scores stay lexical, so the
    injection gate and the telemetry are unchanged; only the order can move, and
    a late or failed embed is lexical order. Worker sessions skip it: the
    evidence is user turns, and workers are most of the traffic.
    """
    scored = _search_skills(query_tokens)
    if session_id and is_background_session_name(session_id):
        return scored
    try:
        from app.skill_embed_rank import rerank, settings

        cfg = settings()
        if not cfg:
            return scored
        return rerank(text, scored, _get_skills_cached(), cfg)
    except Exception as exc:  # noqa: BLE001 — the lexical order is always an answer
        logger.debug("prefetch: skill embed fusion skipped (%s)", exc)
        return scored


def _injectable_skills(scored: list[tuple[float, dict]]) -> list[tuple[float, dict]]:
    """The offered skills the renderer may show: `SKILL_THRESHOLD_FIRST` and up.

    The gate `_search_skills` used to apply before returning anything, moved one
    step later so the telemetry can record the near-miss band without changing
    a single byte of what a turn is injected.
    """
    return [pair for pair in scored if pair[0] >= SKILL_THRESHOLD_FIRST]


def _reported_offers(scored: list[tuple[float, dict]]) -> list[tuple[float, dict]]:
    """The slice of the offer set that gets a `prefetch.skill_match` row.

    The best `SKILL_REPORT_TOP_K` of `_search_skills`' output. Not a second
    threshold: the offers past it stay above `SKILL_REPORT_FLOOR`, they are just
    not written, which is what keeps the emitter at ≤ 8 rows per turn instead of
    the measured median of 88. `_search_skills` is sorted, so the slice is the
    highest-scoring ones; ties keep corpus order, so the cut is deterministic.

    And the cost of the cut, which #1815 ruled on: a skill below rank 8 emits no
    row however often it would have applied, so no table read back from these
    rows can state such a skill's liveness. Absence here is the censoring, never
    a measurement of zero, and no retirement threshold follows from the rows at
    any window depth — deeper rows deepen ranks 1-8 only.
    """
    return scored[:SKILL_REPORT_TOP_K]


def _skill_injection_plan(scored: list[tuple[float, dict]]) -> list[tuple[float, dict, str]]:
    """Which injectable skills `_format_context` renders, and in what form.

    One function holds the rule and both consumers read it — the renderer
    renders from it, and `_emit_skill_match_events` marks `landed` from it — so
    a `prefetch.skill_match` row cannot claim a skill landed that the renderer
    skipped. `scored` must already be `_injectable_skills(...)` output: the
    first entry gets the full body, and a second gets an excerpt only at or
    above `SKILL_THRESHOLD_SECOND`.

    `prefetch.skills.push: false` (P5's pull arm) plans nothing: no body, no
    excerpt, so the turn gets the index and `skills_read`. The offer rows are
    still written — `_emit_skill_match_events` takes the offer set separately —
    and every one of them reads `landed: false`, which is the truth.
    """
    plan: list[tuple[float, dict, str]] = []
    if not skills_push_enabled():
        return plan
    if scored:
        plan.append((scored[0][0], scored[0][1], "body"))
    if len(scored) >= 2 and scored[1][0] >= SKILL_THRESHOLD_SECOND:
        plan.append((scored[1][0], scored[1][1], "excerpt"))
    return plan


def _emit_skill_match_events(session_id: str | None,
                             offers: list[tuple[float, dict]],
                             plan: list[tuple[float, dict, str]]) -> None:
    """Record what this turn was *offered*, not just what it was given (#435).

    One `prefetch.skill_match` event per reported offer (`_reported_offers`: the
    top `SKILL_REPORT_TOP_K` of the scored set), into that session's own
    append-only event log — the skill name, its match score, whether it landed
    in the `<context>` block, and `injected_body` to tell the full-body injection
    from the excerpt one. The `landed: false` rows are the point: the
    offered-but-not-rendered set is the "ignored" half of "loaded vs. ignored",
    and until now it was discarded inside `_search_skills` before anything was
    written. `app.skill_telemetry.skill_injection_counts` reads them back.

    Called after `_format_context` has returned, so what it writes describes a
    block that already exists and a writer cannot alter what the turn was
    handed. Best-effort by construction: `app.event_log.log_event` already
    swallows its own write errors and drops a session-less event with a WARNING,
    so "telemetry must not break a turn" is inherited; the guard here is for the
    writer call raising, which is why it wraps the loop rather than each row.
    """
    if not session_id or not offers:
        return
    injected = {skill.get("name"): mode for _, skill, mode in plan}
    try:
        for score, skill in _reported_offers(offers):
            name = skill.get("name")
            if not isinstance(name, str) or not name:
                continue        # unattributable: a "" row would read as a skill
            mode = injected.get(name)
            log_event(session_id, SKILL_MATCH_EVENT, {
                "skill": name,
                "score": float(score),
                "landed": mode is not None,
                "injected_body": mode == "body",
            })
    except Exception as e:  # noqa: BLE001 — telemetry never breaks a turn
        logger.debug("prefetch.skill_match emit failed (session=%s): %s",
                     session_id, e)


def _task_ref_candidates(text: str) -> set[int]:
    """Task-id candidates in `text`. `#NNN` always qualifies; a bare number
    is rejected when its neighbours mark it as a unit or a code."""
    candidates: set[int] = set()
    for m in _TASK_REF_RE.finditer(text):
        if m.group(1):
            candidates.add(int(m.group(1)))
            continue
        raw = m.group(2)
        if not raw:
            continue
        before = text[max(0, m.start() - 24):m.start()]
        after = text[m.end():m.end() + 12]
        if _TASK_REF_UNIT_AFTER.match(after) or _TASK_REF_CTX_BEFORE.search(before):
            continue
        candidates.add(int(raw))
    return candidates


def _search_backlog_refs(text: str) -> list[str]:
    """Detect task-ID references in `text` and return formatted lines for
    any that correspond to live backlog tasks. Unknown numbers are dropped
    silently — existence against the backlog is the precision gate."""
    candidates = _task_ref_candidates(text)
    if not candidates:
        return []
    index = _get_backlog_index()
    hits = sorted(tid for tid in candidates if tid in index)
    if not hits:
        return []
    lines = []
    for tid in hits[:BACKLOG_MAX_REFS]:
        t = index[tid]
        title = (t.get("title") or "").strip()
        if len(title) > 100:
            title = title[:97] + "..."
        line = (
            f'- [Task #{tid}] "{title}" — {t["status"]}, {t["priority"]} priority, '
            f'{t["board"]} board'
        )
        excerpt = (t.get("body_excerpt") or "").strip()
        if excerpt:
            if len(excerpt) >= BACKLOG_BODY_EXCERPT_MAX:
                excerpt = excerpt[:BACKLOG_BODY_EXCERPT_MAX] + "…"
            line += f"\n  {excerpt}"
        lines.append(line)
    return lines


def _facts_rank_mode() -> str:
    """`prefetch.facts.rank` — how each entity's facts are ordered before the
    top `FACT_MAX_PER_ENTITY` are taken (#1482 rider 1).

    `confidence` (the default, and every failure) is today's order;
    `relevance` ranks by `fact_score` against the turn's query tokens, with
    confidence as the tie-break. Anything else reads as `confidence`.
    """
    try:
        from app.config import CONFIG

        val = (((CONFIG.get("prefetch") or {}).get("facts") or {}).get("rank", "confidence"))
    except Exception:  # noqa: BLE001
        return "confidence"
    return "relevance" if val == "relevance" else "confidence"


def _rank_entity_facts(facts: list[dict], tokens: list[str], mode: str) -> list[dict]:
    """Order one entity's facts for the `<facts>` block.

    Relevance is the zero-read scorer `vault_recall`'s fact leg already uses
    (`retrieval.fact_score`: the fraction of query tokens in the fact's text),
    computed over the facts already in hand — no store, daemon or model read.
    Confidence breaks ties, and the sort is stable, so equal-overlap facts keep
    today's order. No usable query token (empty, or every term a stopword)
    fails open to today's confidence order.
    """
    by_conf = sorted(facts, key=lambda f: f.get("confidence", 0.0), reverse=True)
    if mode != "relevance" or not tokens:
        return by_conf
    return sorted(by_conf, key=lambda f: -_fact_score(f, tokens))


def _search_fact_records(query: str, rank: str | None = None) -> list[dict]:
    """The `<facts>` selection as records, for a reader that needs the fact behind the line.

    `_search_facts` returns the bullets, and a bullet cannot be turned back into
    a `source_doc`. LloydMemEval's `prefetch_rawspan` arm (#1556) has to render
    the source text behind exactly the facts the relevance arm renders, and if it
    re-derived the selection to get there it would drift from it — two calls that
    mostly agree are exactly the confound the arm exists to remove. So the
    selection lives here and every rendering calls it: each record carries the
    fact's own stored fields plus the one bullet `_search_facts` renders for it,
    which is what makes the line and the record unable to disagree.

    Selection is this function's and nowhere else's: `FACT_MAX_ENTITIES`
    entities off the query, each ordered by `_rank_entity_facts` under `rank`
    (or `prefetch.facts.rank` when `rank` is None), top `FACT_MAX_PER_ENTITY`
    per entity. A fact with no text is not selected.
    """
    records: list[dict] = []
    mode = rank or _facts_rank_mode()
    tokens = _fact_query_tokens(query) if mode == "relevance" else []
    entity_matches = _extract_entities_from_query(query)[:FACT_MAX_ENTITIES]
    for entity, _ in entity_matches:
        result = _get_facts_sync(entity)
        facts = _rank_entity_facts(list(result.get("facts", [])), tokens, mode)
        for f in facts[:FACT_MAX_PER_ENTITY]:
            fact_text = f.get("fact", "").strip()
            conf = f.get("confidence", 0.0)
            if not fact_text:
                continue
            records.append({
                "entity": entity,
                "fact": fact_text,
                "confidence": conf,
                "source_doc": f.get("source_doc") or "",
                "line": _dated_fact_line(entity, fact_text, conf, f),
            })
    return records


def _search_facts(query: str, rank: str | None = None) -> list[str]:
    """Return fact bullet lines for top matching entities.

    `rank` overrides `prefetch.facts.rank` (the eval renders both orders off
    one query); None reads the config. The bullets are `_search_fact_records`'
    own `line` field, so a reader holding records and a reader holding bullets
    are looking at one selection and not two (#1556).
    """
    return [r["line"] for r in _search_fact_records(query, rank)]


def _lex_terms(text: str) -> list[str]:
    """Content terms of `text` for the lex leg: qmd's stopword strip plus
    the conversational noise list, deduped, order preserved."""
    stripped = _qmd_strip_stopwords(text)
    out: list[str] = []
    seen: set[str] = set()
    for w in re.findall(r"\w+", stripped.lower()):
        if w in _FOCUS_NOISE or w in seen or (len(w) < 2 and not w.isdigit()):
            continue
        seen.add(w)
        out.append(w)
    return out


def _search_vault(query: str, focus: SessionFocus | None = None,
                  legs: tuple[str, ...] = ("lex", "vec"),
                  min_query_len: int = VAULT_MIN_QUERY_LEN,
                  lex_query: str | None = None) -> list[dict]:
    """Search vault via QMD daemon for cross-session context.

    If a SessionFocus is provided, enriches the query with accumulated
    conversation keywords — this lets short messages like "what about the
    PID gains?" inherit context from the broader conversation about servos.

    `legs` picks the qmd search legs. Prefetch runs the lex leg (see
    `_search_vault_lex`) and then the full hybrid, both inside its budget;
    a hybrid that misses the budget carries over to the next turn.
    """
    # Enrich query with conversation focus
    effective_query = focus.enrich_query(query) if focus else query

    # Skip vault search for short/vague messages with no focus context
    if len(effective_query.strip()) < min_query_len:
        return []
    try:
        # Prefetch is latency-critical — skip the reranker in favour of
        # RRF-only ranking. Explicit vault_recall calls keep rerank on for
        # higher quality. See _qmd_daemon_search for phase breakdown.
        results = _qmd_daemon_search(effective_query, VAULT_MAX_RESULTS,
                                      VAULT_COLLECTIONS, skip_rerank=True,
                                      legs=legs, lex_query=lex_query)
        if not results:
            return []
        out = []
        for r in results:
            if r.get("score", 0) < VAULT_MIN_SCORE:
                continue
            # qmd's hunk header and `NN:` line prefixes come off BEFORE the
            # cap (#994) — the same strip vault_search applies — so the
            # budget buys content, not diff formatting. The header's start
            # line survives as a structured `line`, rendered beside `file:`.
            snippet, line = strip_qmd_snippet(r.get("snippet", ""))
            out.append({
                "title": r.get("title", ""),
                "snippet": snippet[:VAULT_SNIPPET_MAX],
                "score": r.get("score", 0),
                "file": r.get("file", ""),
                "line": line,
                # Recorded here, at the cut (#471): only this line can tell a
                # snippet the cap actually shortened from one that merely
                # happens to be VAULT_SNIPPET_MAX long, and the renderer needs
                # that difference to say "this is a fragment" without lying.
                "truncated": len(snippet) > VAULT_SNIPPET_MAX,
            })
        return out
    except Exception as exc:  # noqa: BLE001
        # Non-fatal, but recorded: `QmdUnavailable` is not "zero matches".
        _note_leg_failure("vault", exc)
        return []


# Don't start another lex round-trip when fewer than this many seconds of
# the budget remain — a novel call costs 80-160ms and would drop the whole
# leg, including hits already in hand.
VAULT_LEX_DEADLINE_MARGIN_S = 0.09


def _search_vault_lex(text: str, focus: SessionFocus | None,
                      deadline: float | None = None) -> list[dict]:
    """In-budget lexical leg. Runs a few short AND sub-queries (see
    SessionFocus.lex_subqueries) and, when one returns nothing, drops its
    lowest-weight term and retries down to VAULT_LEX_MIN_TERMS. Results are
    merged by file with the best score kept. Bounded by
    VAULT_LEX_MAX_CALLS daemon round-trips (6ms hot, 80-160ms for a novel
    term set, serialized at the daemon) and by `deadline` (monotonic
    seconds): no new call starts within VAULT_LEX_DEADLINE_MARGIN_S of it,
    so the leg returns partial results instead of overrunning the budget."""
    queries = focus.lex_subqueries(text) if focus else (
        [_lex_terms(text)[:VAULT_LEX_MAX_TERMS]] if _lex_terms(text) else []
    )
    merged: dict[str, dict] = {}
    calls = 0
    out_of_time = False
    for terms in queries:
        n = len(terms)
        # A sub-query that only has one term IS the query ("qmd",
        # "vault_recall") — the floor only stops a longer query from being
        # laddered down to a single generic word.
        floor = min(VAULT_LEX_MIN_TERMS, len(terms))
        while n >= floor and n >= 1 and calls < VAULT_LEX_MAX_CALLS:
            if deadline is not None and time.monotonic() > deadline - VAULT_LEX_DEADLINE_MARGIN_S:
                out_of_time = True
                break
            calls += 1
            hits = _search_vault(" ".join(terms[:n]), None, ("lex",), min_query_len=1)
            if hits:
                for h in hits:
                    key = h.get("file") or h.get("title") or ""
                    if key not in merged or h.get("score", 0) > merged[key].get("score", 0):
                        merged[key] = h
                break
            n -= 1
        if calls >= VAULT_LEX_MAX_CALLS or out_of_time:
            break
    out = sorted(merged.values(), key=lambda r: -float(r.get("score", 0) or 0))
    return out[:VAULT_MAX_RESULTS]


def _search_vault_lex_and_stash(text: str, focus: SessionFocus | None,
                                deadline: float | None = None) -> list[dict]:
    """`_search_vault_lex` that also stashes its result on `focus`, so a
    cold-term ladder that misses the soft wait still reaches the next turn."""
    res = _search_vault_lex(text, focus, deadline)
    if focus is not None:
        focus.stash_vault(res, leg="lex")
    return res


def _search_vault_hybrid_and_stash(query: str, focus: SessionFocus | None,
                                   after=None) -> list[dict]:
    """Full lex+vec vault search. Stashes its result on `focus` *before*
    returning so the outcome is deterministic either way: if it lands
    inside the budget (the common case since 2026-09-24, ~55 ms) the caller
    fuses it with the lex leg on this turn; if it straggles behind a busy
    daemon, the next turn picks the stash up as a carry-over.

    The lex leg gets the message's short term list (AND semantics), the
    vec leg the focus-enriched sentence — see `_qmd_daemon_search`.

    `after` is the lex-leg future. The qmd daemon is a single node process
    that handles requests serially — a lex query fired 50ms *after* a vec
    query waits ~1.2s behind it (measured 2026-09-03), which would push the
    fast leg past the budget too. Waiting for the lex leg to return first
    guarantees it gets the daemon to itself.
    """
    if after is not None:
        try:
            after.result(timeout=VAULT_LEX_STRAGGLE_MAX_S + 1.0)
        except Exception:
            pass  # lex leg failed or timed out — still worth running hybrid
    lex_q = None
    subs = focus.lex_subqueries(query) if focus is not None else []
    if subs:
        lex_q = " ".join(subs[0])
    res = _search_vault(query, focus, legs=("lex", "vec"), lex_query=lex_q)
    if focus is not None:
        focus.stash_vault(res)
    return res


def _fuse_fresh_vault(lex: list[dict], hybrid: list[dict] | None) -> list[dict]:
    """This turn's lex and hybrid hits as one fresh list.

    The hybrid leg is NOT a superset of the lex leg: they send different
    lex queries (the ladder's sub-queries vs the first sub-query alone) and
    the vec leg displaces lex rows under fusion. Measured on the 86-query
    prefetch eval (2026-09-24): lex alone doc_hit 0.140, hybrid alone 0.151,
    the two merged 0.221. The merge is `_merge_vault_results`' ordering —
    the one the eval measured, hybrid rows guaranteed their reserved
    slots — with the `carried` flag taken off again, because a hit this
    turn's own query found must not be rendered as one from the last turn.
    """
    if hybrid is None:
        return list(lex)
    return [{k: v for k, v in r.items() if k != "carried"}
            for r in _merge_vault_results(lex, hybrid)]


def exclude_self_transcripts_enabled() -> bool:
    """`prefetch.exclude_self_transcripts` (#1511). Default and failure: True."""
    try:
        from app.config import CONFIG
        val = (CONFIG.get("prefetch") or {}).get("exclude_self_transcripts", True)
    except Exception:  # noqa: BLE001
        return True
    return val is not False


def _drop_self_transcripts(text: str, hits: list[dict],
                           session_id: str | None) -> list[dict]:
    """`hits` without the session notes that echo this prompt (#1511).

    A prompt sent before retrieves the transcript holding it — and the previous
    run's answer beneath it — at the top of `<vault-context>`; a session also
    retrieves its own export from the second turn on. Both are dropped here,
    against the user's own message (never the ladder's term lists), before the
    merge so the slot goes to the next hit. `agent_mcp/transcript_self_hit.py`
    holds the rule; this is only the switch and the log line.
    """
    if not hits or not exclude_self_transcripts_enabled():
        return hits
    from agent_mcp.transcript_self_hit import drop_self_hits
    kept, dropped = drop_self_hits(text, hits, session_id)
    if dropped:
        logger.info("prefetch dropped %d self-transcript hit(s): %s", len(dropped),
                    " ".join(f"{d.get('file')}({d.get('self_hit')})" for d in dropped))
    return kept


def _merge_vault_results(fresh: list[dict], carried: list[dict]) -> list[dict]:
    """Union of this turn's hits and the carried-over ones, deduped by file,
    capped at VAULT_MAX_RESULTS. Carried entries are flagged so the
    rendering can say where they came from.

    Ordering: by score, except that up to VAULT_CARRIED_MIN_SLOTS carried
    hits are guaranteed a place when there are any — lex scores are
    normalized per query, so a full page of confident-looking lex misses
    must not evict the one semantic hit the previous turn found.
    """
    seen: set[str] = set()
    fresh_u: list[dict] = []
    for r in fresh:
        key = r.get("file") or r.get("title") or ""
        if key in seen:
            continue
        seen.add(key)
        fresh_u.append(r)
    carried_u: list[dict] = []
    for r in carried:
        key = r.get("file") or r.get("title") or ""
        if key in seen:
            continue
        seen.add(key)
        carried_u.append({**r, "carried": True})
    score = lambda r: -float(r.get("score", 0) or 0)  # noqa: E731
    fresh_u.sort(key=score)
    carried_u.sort(key=score)
    if not carried_u:
        return fresh_u[:VAULT_MAX_RESULTS]
    reserved = min(VAULT_CARRIED_MIN_SLOTS, len(carried_u))
    head = fresh_u[:VAULT_MAX_RESULTS - reserved] + carried_u[:reserved]
    rest = sorted(fresh_u[VAULT_MAX_RESULTS - reserved:] + carried_u[reserved:], key=score)
    out = head + rest[:max(0, VAULT_MAX_RESULTS - len(head))]
    out.sort(key=score)
    return out


# ── Session search ───────────────────────────────────────────────────────────

# Temporal query patterns — triggers session search in prefetch
_TEMPORAL_RE = re.compile(
    r"\b(today|yesterday|earlier|last\s+session|this\s+morning|this\s+afternoon|"
    r"this\s+evening|what\s+did\s+we|what\s+have\s+we|recent(?:ly)?|"
    r"previous(?:ly)?|before\s+this|last\s+time|worked\s+on|talked\s+about|"
    r"discussed|decided|earlier\s+today|what\s+was)\b", re.I
)

SESSION_PREFETCH_LIMIT = 3
SESSION_PREFETCH_SNIPPET_MAX = 200
SESSION_PREFETCH_DAYS = 3


def _search_recent_sessions(query: str) -> list[dict]:
    """Search recent sessions for prefetch context injection.

    Only fires for temporal queries ('today', 'yesterday', 'what did we', etc.)
    to avoid adding session noise to non-temporal queries.
    """
    if not _TEMPORAL_RE.search(query):
        return []

    try:
        import datetime as _dt

        index = _load_session_index(max_days=SESSION_PREFETCH_DAYS)
        cutoff = (_dt.datetime.now() - _dt.timedelta(days=SESSION_PREFETCH_DAYS)).strftime("%Y%m%d")
        sessions = [s for s in index.values() if s["date_str"] >= cutoff]

        if not sessions:
            return []

        # Tokenize query for scoring
        query_tokens = {w for w in re.findall(r"\w+", query.lower())
                        if w not in _FOCUS_NOISE and w not in _ENTITY_STOPWORDS and len(w) >= 2}

        if not query_tokens:
            # Pure temporal query like "what did we work on today?" — return most recent
            sessions.sort(key=lambda s: s["date_str"] + s.get("time_str", ""), reverse=True)
            return sessions[:SESSION_PREFETCH_LIMIT]

        # Score sessions, with a baseline boost since the query is temporal
        scored = []
        for s in sessions:
            score = _score_session(s, query_tokens) + 0.3  # temporal baseline
            scored.append((score, s))
        scored.sort(key=lambda x: -x[0])

        return [s for _, s in scored[:SESSION_PREFETCH_LIMIT]]
    except Exception as exc:  # noqa: BLE001
        _note_leg_failure("sessions", exc)
        return []


# ── Context block formatting ──────────────────────────────────────────────────

def _vault_rel_path(file_val: str) -> str:
    """Vault-relative path for a qmd hit, or "" when the hit has none (#471).

    The daemon spells hits `qmd://obsidian/<path>`; the rendered path is meant
    to be handed straight to `Read`/`vault_read`, so the scheme and the vault
    root come off — the same two prefixes the explicit tool strips at
    `agent_mcp/vault.py:730-731`. Empty in, empty out: a missing path costs the
    attribute, never the hit.
    """
    path = (file_val or "").removeprefix("qmd://").removeprefix("obsidian/")
    return path.strip()


def _clip_skill(raw: str, cut: int, constraints_max: int) -> str:
    """Head of ``raw`` up to ``cut`` chars, plus its hard-constraint lines
    from beyond the cut, at most ``constraints_max`` chars of them.

    Uppercase keywords only: prose "must" is everywhere and would spend the
    budget on sentences that are not rules. Lines inside fenced code are
    skipped — a sample JSON string saying NEVER is not an instruction.
    A line straddling the cut is carried whole, since its tail was dropped.
    """
    if len(raw) <= cut:
        return raw
    carried: list[str] = []
    used = 0
    in_fence = False
    offset = 0
    for line in raw.splitlines(keepends=True):
        offset += len(line)
        text = line.strip()
        if text.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if offset <= cut or in_fence or not _HARD_CONSTRAINT_RE.search(text):
            continue
        if used + len(text) + 1 > constraints_max:
            break
        carried.append(text)
        used += len(text) + 1
    body = raw[:cut]
    if carried:
        body += ("\n[... hard constraints from beyond the cut]\n"
                 + "\n".join(carried))
    return body + "\n[... truncated]"


def _format_context(skills: list[tuple[float, dict]], fact_lines: list[str],
                    vault_results: list[dict] = None,
                    session_results: list[dict] = None,
                    ambient_entries: list = None,
                    backlog_refs: list[str] = None,
                    show_skill_hint: bool = True,
                    notes: list = None) -> str:
    parts = []

    # Ambient prefetch drain — background signals from autonomy/cron/etc.
    # Rendered first so the agent sees them as current-but-passive context
    # BEFORE skills/facts/vault. Agent is free to reference or ignore.
    # (#295 Mechanism 1)
    if ambient_entries:
        amb_lines = []
        for entry in ambient_entries:
            # The stamp is the SERVER's reading of the instant this entry was
            # enqueued, never a string the producer composed (#1197: the
            # autotriage brief invented its own date, queried the calendar for
            # that day, got [] back legitimately, and reported a birthday as
            # "(no events)"). Absent means the entry carries no measurement, so
            # there is nothing to show — no stamp is better than a fabricated
            # one. The producer's summary may still contain a date it made up;
            # this line is the reference a reader checks it against.
            summary = entry.summary[:AMBIENT_SUMMARY_MAX]
            if len(entry.summary) > AMBIENT_SUMMARY_MAX:
                summary += " [... truncated]"
            line = f"- **[{entry.source}]** {summary}"
            stamp = ambient_clock_stamp(entry.enqueued_at)
            if stamp:
                line += f"\n  _server clock when queued: {stamp}_"
            if entry.content:
                # Indent content so it's clearly nested under the summary
                body = entry.content[:800]
                if len(entry.content) > 800:
                    body += "…"
                line += f"\n  > {body}"
            amb_lines.append(line)
        parts.append(
            "<ambient-signals>\n"
            "Background producers queued these signals for you. The user did NOT ask — "
            "reference them only if naturally relevant to what they're saying now.\n"
            + "\n".join(amb_lines)
            + "\n</ambient-signals>"
        )

    # Next-session notes (#1516) — what a nightly pass left for tomorrow, drained
    # off a file by whichever turn opens first. Beside the ambient drain and inside
    # the same `<context>` envelope, because that is where the architecture puts
    # dynamic context: position 0 is frozen for the turn (`architecture/harness.md`)
    # and all dynamic context is prepended to the *user message*
    # (`architecture/subliminal.md`). Never a system-prompt change, and nothing
    # above this line reaches one.
    if notes:
        note_lines = []
        for note in notes:
            summary = note.summary[:NEXT_SESSION_SUMMARY_MAX]
            if len(note.summary) > NEXT_SESSION_SUMMARY_MAX:
                summary += " [... truncated]"
            line = f"- **[{note.source}]** {summary}"
            stamp = ambient_clock_stamp(note.enqueued_at)
            if stamp:
                # #1197 one night later: a nightly brief with no clock in its
                # context composes its own date, and nothing strips a composed
                # date. This is the server's reading of when the note was written.
                line += f"\n  _written: {stamp}_"
            if note.content:
                body = note.content[:NEXT_SESSION_CONTENT_MAX]
                if len(note.content) > NEXT_SESSION_CONTENT_MAX:
                    body += " [… truncated]"
                line += f"\n  > {body}"
            note_lines.append(line)
        parts.append(
            "<next-session-notes>\n"
            "A background pass left these notes for the next session, and this turn is "
            "the first to read them — the channel holds them exactly once, so they will "
            "not appear again. The user did NOT ask for them; use them only where they "
            "bear on what is being asked now.\n"
            + "\n".join(note_lines)
            + "\n</next-session-notes>"
        )

    # Skills: the first goes in as a full body, the second as an excerpt only
    # and only above `SKILL_THRESHOLD_SECOND`. The rule itself is
    # `_skill_injection_plan`, shared with the #435 telemetry writer so a
    # `landed` flag can only ever describe what this renderer rendered.
    for score, skill, mode in _skill_injection_plan(skills):
        name = skill["name"]
        if mode == "body":
            body = _clip_skill(skill["raw"], SKILL_BODY_MAX, SKILL_CONSTRAINTS_MAX)
            parts.append(f'<skill name="{name}" score="{score:.1f}">\n{body}\n</skill>')
        else:
            excerpt = _clip_skill(skill["raw"], SKILL_EXCERPT_MAX,
                                  SKILL_EXCERPT_CONSTRAINTS_MAX)
            parts.append(f'<skill name="{name}" score="{score:.1f}" excerpt="true">\n{excerpt}\n</skill>')

    # Backlog refs — live task-summary lookups for `#NNN` / bare-number
    # references in the user message. More authoritative than fact-store
    # snapshots (current title/status/priority) so rendered ahead of facts.
    if backlog_refs:
        parts.append("<backlog-refs>\n" + "\n".join(backlog_refs) + "\n</backlog-refs>")

    if fact_lines:
        parts.append("<facts>\n" + "\n".join(fact_lines) + "\n</facts>")

    # Vault search results — cross-session context from daily notes, knowledge, projects
    if vault_results:
        vault_lines = []
        for vr in vault_results:
            title = vr.get("title", "")
            snippet = vr.get("snippet", "").strip()
            score = vr.get("score", 0)
            if not snippet:
                continue
            # A fragment is a pointer, not an answer (#471). Name the file it
            # came from and say when the cap cut it, so the escalation is
            # `Read <path>` rather than another search. Same marker the skill
            # branch above uses. No keyword/intent detector: the path was
            # already in the dict, it simply was never rendered.
            if vr.get("truncated"):
                snippet += " [... truncated]"
            path = _vault_rel_path(vr.get("file", ""))
            # A past conversation is not a vault file: `vault_read` cannot open
            # `sessions/<date>/<id>.md`, `session_read` opens it by id (2026-11-10).
            sm = _SESSION_EXPORT_RE.match(path or "")
            if sm:
                meta = (f"score: {score:.2f}, past conversation session_id: "
                        f"{sm.group(1)}, open with session_read")
            else:
                meta = f"score: {score:.2f}" + (f", file: {path}" if path else "")
            if vr.get("line") is not None:
                meta += f", line: {vr['line']}"
            if vr.get("carried"):
                vault_lines.append(
                    f"- **{title}** ({meta}, semantic hit from the previous turn's query): {snippet}"
                )
            else:
                vault_lines.append(f"- **{title}** ({meta}): {snippet}")
        if vault_lines:
            parts.append("<vault-context>\n" + "\n".join(vault_lines) + "\n</vault-context>")

    # Recent session context — cross-session recall for temporal queries
    if session_results:
        session_lines = []
        for sr in session_results:
            # `created_at` is usually an ISO string; some session-recall sources
            # return it as a unix-timestamp float, which crashes the slice
            # below and aborts the whole turn. Coerce defensively.
            created = str(sr.get("created_at", "") or "")[:16]
            preview = str(sr.get("preview", "") or "")[:SESSION_PREFETCH_SNIPPET_MAX]
            msg_count = sr.get("message_count", 0)
            model = sr.get("model", "")
            snippets = sr.get("user_snippets", [])[:2]
            snippet_text = " | ".join(s[:150] for s in snippets) if snippets else preview
            session_lines.append(f"- [{created}] ({model}, {msg_count} msgs): {snippet_text}")
        if session_lines:
            parts.append("<recent-sessions>\n" + "\n".join(session_lines) + "\n</recent-sessions>")

    # Skill-hint nudge: fires only when no skill matched AND the message is a
    # genuine new task (not a continuation). Low-confidence auto-picks are
    # trusted by the model ~95% of the time regardless of a hint, so the
    # low-conf branch was dropped (pure noise, ~65 tokens/firing).
    if show_skill_hint and not skills:
        parts.append(
            "<skill-hint>No skills matched automatically. "
            "If this looks like a repeatable workflow, call skills_search "
            "before proceeding.</skill-hint>"
        )

    if not parts:
        return ""

    return "<context>\n" + "\n".join(parts) + "\n</context>"


# ── Public API ────────────────────────────────────────────────────────────────

def _read_session_meta(session_id: str | None) -> dict:
    """The draining turn's own session JSON, or `{}` when there is nothing to read.

    Called at most once per turn, and only while a reader still needs an answer:
    the plan-mode flag when the caller did not supply one, and whether this turn is
    allowed to consume the next-session channel (#2598). `_prefetch_prepare` is its
    only caller, and it is the whole cost of the cheap half of prefetch — this
    parses the entire session file, so an unneeded call is measured in hundreds of
    kilobytes per turn on the event loop's own thread (#3082).

    `{}` is the answer for no session id, a missing file, unreadable bytes and
    bytes that are not an object — all four of which `is_user_session` reads as
    the web UI they almost certainly are. That is the delivery doors' behaviour on
    purpose (`app/routers/sessions.py`): the machine-platform list in
    `app/sessions_io.py` is a deny-list, and a client this code has never heard of
    must keep receiving its briefs rather than silently losing them.
    """
    if not session_id:
        return {}
    try:
        from app.paths import SESSIONS_DIR as _SD
        meta_path = _SD / f"{session_id}.json"
        if meta_path.exists():
            data = json.loads(meta_path.read_text())
            if isinstance(data, dict):
                return data
    except Exception:
        pass  # non-fatal: an unreadable session is no session to prefetch for
    return {}


def _plan_mode_from_meta(meta: dict) -> bool:
    """The plan-mode flag off an already-read session dict."""
    return bool((meta.get("plan") or {}).get("plan_mode"))


def _prefetch_prepare(text: str, session_id: str | None,
                      plan_mode: bool | None) -> tuple | None:
    """Cheap, loop-thread-safe half of prefetch: the two background drains, focus
    update, plan-mode flag. Returns None when there is nothing to do (message too
    short, nothing drained), else the tuple that `_prefetch_run` consumes:
    `(ambient_entries, notes, focus, plan_mode_active)`.

    Kept on the caller's thread on purpose: the ambient queue is mutated
    by producers on the event loop, the focus tracker's turn counter
    should advance in request order, and the next-session channel (#1516) holds a
    note for exactly one turn — drained twice, it delivers twice.

    Both drains run before the length guard, for the same reason: a producer that
    already decided a signal was worth showing should not be suppressed by a
    threshold that exists to skip *retrieval* on short messages.

    The session JSON is read here, and at most once, but only while a reader can
    still be reached: the platform gate on the notes drain (#2598), which needs it
    exactly when a note is waiting, and the plan-mode fallback, which needs it only
    when the caller passed no flag. On the turn that has neither — `plan_mode`
    supplied and the notes store empty, which is what a chat turn usually is — the
    file is not touched (#3082). Both readers are below the ambient drain, which
    never needed it.
    """
    # Drain ambient queue FIRST — even a short message should surface
    # queued background context. Don't let the MIN_MESSAGE_LEN guard
    # suppress injections the producer already decided were worth showing.
    ambient_entries = []
    if session_id:
        try:
            from app.sessions_io import drain_ambient_prefetch
            ambient_entries = drain_ambient_prefetch(session_id)
        except Exception:
            ambient_entries = []  # Non-fatal

    # Whether the notes channel holds anything decides, for this turn, whether the
    # session JSON is read at all (#3082). That read is `json.loads` over the whole
    # file on the event loop's own thread, and the file is not small: on 2026-10-20
    # the median session under `~/lloyd-data/sessions` was 132,251 B and the largest
    # live one 2,570,184 B, parsing in 0.38 ms and 7.55 ms (median of 7 in-process
    # calls). The peek costs 0.051 ms on a drained store — a lock and a parse of a
    # document whose steady state is `{"notes": []}`. The read exists for two
    # questions only: the plan-mode flag, which a caller that passed `plan_mode` has
    # already answered, and the platform gate below, which has no decision to make
    # while the store holds nothing.
    #
    # A store this cannot inspect counts as one that may hold a note, never as an
    # empty one. The failure mode a skip can introduce is an overnight brief that is
    # never drained, and that leaves no log — the #910 shape — so the uncertain case
    # does the work and the certain case does not.
    notes_pending = True
    try:
        from app.next_session_notes import peek_next_session_notes
        notes_pending = bool(peek_next_session_notes())
    except Exception:
        logger.warning("next-session notes: peek failed; treating the store as "
                       "non-empty", exc_info=True)

    # `None` here means "not read yet" and `{}` is the real answer for a session with
    # no JSON behind it. Conflating them would have the second reader re-read a file
    # that legitimately came back empty, so the sentinel is kept distinct and each
    # reader below does its own read-if-absent: whichever runs first pays for the
    # parse and the other reuses the answer. A turn with neither reader leaves the
    # file untouched, which is the whole of #3082.
    session_meta: dict | None = None

    # Then the next-session channel (#1516): a file, not a per-session dict, so a
    # note written at 03:00 by a pass that had no session to name is still here at
    # 08:00. Not swallowed into silence the way the ambient drain is — a note no
    # turn received is a signal nobody would learn went missing (#910), so an I/O
    # fault here says so.
    #
    # Gated on the draining session (#2598), because being global is exactly what
    # makes the queue's own safety unavailable: `drain_ambient_prefetch(session_id)`
    # can only ever take what was addressed to this turn, while this drain takes
    # whatever is waiting and consuming it IS deleting it. The write doors refuse a
    # machine session; that rule was held only at the door, and worker turns arrive
    # through the chat path for the Inner-Voice reason, so a run between the
    # overnight write and the first human turn read the brief into a transcript
    # nobody reads and left the store empty — invisible in both directions, the
    # #910 shape again. `is_user_session` is the same deny-list those doors apply,
    # so a session with no JSON, a platform nobody named, or no session id at all
    # still drains and still gets its note.
    notes: list = []
    if notes_pending:
        try:
            from app.sessions_io import is_user_session
            from app.next_session_notes import drain_next_session_notes
            if session_meta is None:
                session_meta = _read_session_meta(session_id)
            if is_user_session(session_meta):
                notes = drain_next_session_notes() or []
        except Exception:
            logger.warning("next-session notes: drain failed", exc_info=True)
            notes = []

    if len(text.strip()) < MIN_MESSAGE_LEN and not ambient_entries and not notes:
        return None

    # Update conversation focus tracker
    focus = _get_session_focus(session_id)
    if focus:
        focus.update(text)

    if plan_mode is None:
        if session_meta is None:
            session_meta = _read_session_meta(session_id)
        plan_mode = _plan_mode_from_meta(session_meta)

    return ambient_entries, notes, focus, bool(plan_mode)


def _prefetch_run(text: str, ambient_entries: list, notes: list,
                  focus: SessionFocus | None,
                  plan_mode: bool,
                  session_id: str | None = None,
                  message: str | None = None) -> str:
    """Blocking half of prefetch: budgeted parallel search + formatting.
    Safe to run in a worker thread.

    `session_id` is here for the #435 skill-match events, which are written to
    that session's own event log. Nothing else in this half needs it: the focus
    tracker arrives already resolved from `_prefetch_prepare`, which is why the
    turn's identity had to be threaded this far rather than re-read here.
    """
    # The query the facts and skills legs search (#4032). `config.yaml` ships
    # `prefetch.followup.focus_legs` ON, so a short follow-up gets the focus-enriched
    # query here and every other turn gets `text`. So does every turn under a config that
    # omits the key, because this module's own default is False — which is what makes the
    # shipped ON safe to read: the file decides it, not an absent key.
    leg_query = _facts_skills_query(text, focus)
    query_tokens = _query_tokens(leg_query)

    # Run skill, fact, vault, session, and backlog-ref search in parallel
    skills_result: list[tuple[float, dict]] = []
    facts_result: list[str] = []
    vault_lex_result: list[dict] = []
    vault_hybrid_result: list[dict] | None = None
    session_result: list[dict] = []
    backlog_result: list[str] = []
    dropped: list[str] = []
    failed: dict[str, str] = {}   # worker -> exception class it failed with
    landed: dict[str, int] = {}   # worker -> ms after t0 when its result landed
    t0 = time.monotonic()
    f_loops = _open_loops_submit(session_id)   # <open_loops>: own thread, same wall

    # Short messages still get ambient injection but skip the
    # skill/fact/vault search (too little signal to query with).
    if len(text.strip()) >= MIN_MESSAGE_LEN:
        # Note: pool is NOT used as a context manager. `with ThreadPoolExecutor`
        # blocks on __exit__ until every submitted future finishes — which
        # would defeat PREFETCH_BUDGET_MS for the slow vault vec leg.
        # Instead we submit, wait up to the budget, and leave stragglers
        # running in a daemon-like pool that GCs after their threads finish.
        budget_s = PREFETCH_BUDGET_MS / 1000.0
        pool = ThreadPoolExecutor(max_workers=6)
        f_skills = pool.submit(_tracked, _search_skills_for_turn, query_tokens, leg_query, session_id)
        f_facts = pool.submit(_tracked, _search_facts, leg_query)
        f_vault_lex = pool.submit(_tracked, _search_vault_lex_and_stash, text, focus,
                                  t0 + VAULT_LEX_STRAGGLE_MAX_S)
        f_vault_hybrid = pool.submit(_tracked, _search_vault_hybrid_and_stash, text, focus, f_vault_lex)
        f_sessions = pool.submit(_tracked, _search_recent_sessions, text)
        f_backlog = pool.submit(_tracked, _search_backlog_refs, text)
        named = (
            ("skills", f_skills), ("facts", f_facts), ("vault", f_vault_lex),
            ("vault_vec", f_vault_hybrid), ("sessions", f_sessions),
            ("backlog", f_backlog),
        )

        # Block at most `budget_s` total across every future. Any still
        # running at the deadline is abandoned for this turn. The hybrid
        # vault leg is waited on too since 2026-09-24: it costs ~55 ms after
        # the lex leg, not the 1.1-3.0 s that once made waiting on it pin
        # every turn at the full budget (20/20 logged turns at 300ms+ under
        # the old single-vault-future design). It still carries over when
        # a busy daemon makes it miss.
        pending = {f for name, f in named}
        soft_s = VAULT_LEX_SOFT_WAIT_MS / 1000.0
        while pending:
            elapsed = time.monotonic() - t0
            remaining = budget_s - elapsed
            if f_vault_lex in pending and pending <= {f_vault_lex, f_vault_hybrid}:
                # Everything else is in and the lex ladder is still running
                # (cold terms). The hybrid leg queues behind it at the
                # serializing daemon, so neither will land soon: give them
                # only the soft wait, then let both straggle and carry over.
                remaining = min(remaining, soft_s - elapsed)
            if remaining <= 0:
                break
            done, pending = wait(pending, timeout=remaining,
                                 return_when=FIRST_COMPLETED)
            if not done:
                break  # timed out
            now_ms = int((time.monotonic() - t0) * 1000)
            for future in done:
                fname = next(n for n, f in named if f is future)
                try:
                    res, fail = future.result()
                except Exception as exc:  # noqa: BLE001 — non-fatal, but named
                    failed[fname] = type(exc).__name__
                    continue
                landed[fname] = now_ms
                if fail:
                    failed[fname] = fail
                if future is f_skills:
                    skills_result = res
                elif future is f_facts:
                    facts_result = res
                elif future is f_vault_lex:
                    vault_lex_result = res
                elif future is f_vault_hybrid:
                    vault_hybrid_result = res
                elif future is f_sessions:
                    session_result = res
                elif future is f_backlog:
                    backlog_result = res

        # The hybrid leg may have finished between the last wait and here.
        if vault_hybrid_result is None and f_vault_hybrid.done():
            try:
                vault_hybrid_result, fail = f_vault_hybrid.result()
                if fail:
                    failed["vault_vec"] = fail
            except Exception as exc:  # noqa: BLE001
                failed["vault_vec"] = type(exc).__name__
                vault_hybrid_result = None

        # Record which required subtasks missed the budget for
        # observability. Both vault legs are allowed to straggle (their
        # results carry over), so they are reported in the debug line only.
        for name, fut in named:
            if not fut.done() and name not in ("vault_vec", "vault"):
                dropped.append(name)

        # shutdown(wait=False) lets stragglers (vault vec leg) complete
        # in the background without blocking the caller. Python will GC
        # the pool once every thread returns.
        pool.shutdown(wait=False)

        if dropped:
            logger.info("prefetch budget=%dms exceeded, dropped=%s",
                        PREFETCH_BUDGET_MS, ",".join(dropped))
        if failed:
            logger.info("prefetch failed=%s",
                        ",".join(f"{k}:{v}" for k, v in sorted(failed.items())))

    # Vault: this turn's landed legs fused (see `_fuse_fresh_vault`) plus
    # whatever the previous turn's stragglers stashed. A leg that landed
    # this turn also stashed itself; the merge dedupes by file so those
    # copies vanish rather than showing up as "carried".
    fresh = _fuse_fresh_vault(vault_lex_result, vault_hybrid_result)
    carried = focus.take_vault() if focus is not None else []
    # #1511: a transcript that echoes THIS message (or is this session's own
    # export) is dropped from both halves, the carried one included — a carry
    # from the last turn can be this session's own note too.
    fresh = _drop_self_transcripts(text, fresh, session_id)
    carried = _drop_self_transcripts(text, carried, session_id)
    vault_result = _merge_vault_results(fresh, carried)
    carried = [r for r in vault_result if r.get("carried")]

    # Suppress the no-match skill hint for continuation messages ("ok", "yes
    # please", "let's go", etc.) — they're never starting a new workflow, so
    # the nudge is pure noise.  Also suppress for very short messages (<15
    # chars) that lack enough signal to warrant a skills_search prompt.
    is_continuation = (
        len(text.strip()) < 15
        or bool(_CONTINUATION_RE.match(text.strip()))
    )

    # The scored list splits here. `injectable` is what the renderer may show —
    # the same `SKILL_THRESHOLD_FIRST` gate that was applied inside
    # `_search_skills` before #435, so what lands in the prompt is unchanged —
    # and `injection_plan` is the subset of it actually rendered, which is also
    # what the telemetry marks `landed`.
    # Plan B: in plan mode the drafting playbook is bound, not matched (below).
    if plan_mode and len(text.strip()) >= MIN_MESSAGE_LEN:
        skills_result = _pin_skill(skills_result, PLAN_MODE_SKILL)
    injectable = _injectable_skills(skills_result)
    injection_plan = _skill_injection_plan(injectable)

    context = _format_context(injectable, facts_result, vault_result,
                              session_result, ambient_entries=ambient_entries,
                              backlog_refs=backlog_result,
                              show_skill_hint=not is_continuation,
                              notes=notes)

    # A source that failed is said to have failed (2026-11-10), spliced into
    # the block like `<ide_state>` so it sits beside what did arrive.
    unavailable = _format_unavailable(failed, {
        "vault search": bool(vault_result), "entity facts": bool(facts_result),
        "recent-session search": bool(session_result),
        "skill matching": bool(skills_result), "backlog lookup": bool(backlog_result),
    })
    if unavailable:
        if context:
            context = context.rsplit("</context>", 1)[0] + unavailable + "\n</context>"
        else:
            context = "<context>\n" + unavailable + "\n</context>"

    # IDE state — what folder/file the user has open in the IDE tab. Tiny,
    # always-fresh, helps the agent answer "what file am I looking at?"
    # without needing a tool call. Folded into the existing <context>
    # envelope when present so it sits next to skills/facts/vault.
    # The IDE is the human's. A worker turn (four-part id, ~97% of prefetch
    # traffic) was handed whatever file Alan had open, unstamped, as if it were
    # that worker's context (2026-11-10).
    ide_block = ("" if session_id and is_background_session_name(session_id)
                 else _format_ide_state())
    if ide_block:
        if context:
            # Splice <ide_state>...</ide_state> just before the closing
            # </context> tag so the agent sees it as part of the same
            # injection block.
            context = context.rsplit("</context>", 1)
            context = context[0] + ide_block + "\n</context>"
        else:
            context = "<context>\n" + ide_block + "\n</context>"

    context = _splice_open_loops(context, f_loops, t0, session_id)

    # #435: the offer half of the turn, recorded after the block is final so a
    # writer that raises cannot alter what this turn was handed. `skills_result`
    # is the offer set, `injection_plan` what got rendered out of it.
    _emit_skill_match_events(session_id, skills_result, injection_plan)

    logger.debug(
        "prefetch %dms: skills=%d/%d offers facts=%d backlog=%d vault=%d(%s%s) sessions=%d ambient=%d landed=%s",
        int((time.monotonic() - t0) * 1000), len(injectable), len(skills_result),
        len(facts_result),
        len(backlog_result), len(vault_result),
        "lex+hybrid" if vault_hybrid_result is not None else ("lex" if "vault" in landed else "lex-straggling"),
        f"+{len(carried)} carried" if carried else "",
        len(session_result), len(ambient_entries),
        " ".join(f"{k}@{v}ms" for k, v in sorted(landed.items(), key=lambda kv: kv[1])),
    )

    # `text` is what was searched; `message` (when the caller passed one) is
    # what the model reads — a voice turn searches without its speaker tag.
    shown = text if message is None else message
    if not context:
        return shown

    return context + "\n\n" + shown


# ── Per-section injected size (#562) ─────────────────────────────────────────
#
# The tags `_format_context` renders, plus `ide_state`, which `_prefetch_run`
# splices in after the render. Explicit on purpose: a section not named here is
# one whose cost nobody measures, and it is still paid for on every turn.
CONTEXT_SECTION_TAGS = (
    # #1516: the next-session channel's part sits beside `ambient-signals` in the
    # block, so it is priced beside it here too. A part missing from this tuple is
    # not merely unlabelled — `injected_section_sizes` measures only what is named,
    # and a section whose cost nobody measures is one nobody ever trims.
    "ambient-signals", "next-session-notes", "skill", "backlog-refs", "facts",
    "vault-context", "recent-sessions", "skill-hint", "ide_state", "open_loops",
)

# The lookahead, not `\b`: `\b` matches between `skill` and `-hint`, which
# would read every `<skill-hint>` as a `<skill>`.
_SECTION_TOKEN_RE = re.compile(
    r"</?(" + "|".join(CONTEXT_SECTION_TAGS) + r")(?=[\s>/])[^>]*>"
)


def _section_spans(block: str) -> list[tuple[str, int, int]]:
    """(section, start, end) for every OUTERMOST section of a `<context>` block.

    Content inside a section belongs to it, so a SKILL.md body quoting a literal
    `<facts>` line is charged to the skill carrying it rather than inventing a
    facts section. A close tag cannot close a section that did not open, and a
    section whose close never arrived runs to the end of the block — its tokens
    were still sent.
    """
    spans: list[tuple[str, int, int]] = []
    opened: tuple[str, int] | None = None
    for match in _SECTION_TOKEN_RE.finditer(block or ""):
        tag = match.group(1)
        closing = block[match.start() + 1] == "/"
        if opened is None:
            if not closing:
                opened = (tag, match.start())
        elif closing and tag == opened[0]:
            spans.append((tag, opened[1], match.end()))
            opened = None
    if opened is not None:
        spans.append((opened[0], opened[1], len(block)))
    return spans


def injected_section_sizes(block: str) -> dict[str, int]:
    """Characters per rendered section of a prefetch `<context>` block.

    The one number the pipeline kept about the injected half of a turn was the
    total, which cannot attribute anything: a block that is all `<skill>` and
    one that is all `<vault-context>` need opposite fixes. Measured on the
    rendered string, after every truncation and the `ide_state` splice, because
    that is what was sent. The `<context>` envelope and anything outside a known
    section (the user's own message, when the caller passes the whole rendered
    turn) is attributed to no section.
    """
    sizes: dict[str, int] = {}
    for name, start, end in _section_spans(block):
        sizes[name] = sizes.get(name, 0) + (end - start)
    return sizes


def drop_sections(rendered: str, names) -> str:
    """`rendered` with every outermost section in `names` removed.

    The ablation half of the size map: the #562 cost eval renders a turn with
    one section taken out to price that section alone, and a trim knob would
    apply the same cut. The line a removed section occupied goes with it, and a
    `<context>` envelope left holding nothing is removed too, so the result is
    what `_format_context` would have produced had the section been empty.
    """
    drop = set(names or ())
    if not drop or not rendered:
        return rendered
    out, pos = [], 0
    for name, start, end in _section_spans(rendered):
        if name not in drop:
            continue
        out.append(rendered[pos:start])
        pos = end + 1 if rendered[end:end + 1] == "\n" else end
    out.append(rendered[pos:])
    result = "".join(out)
    if result.startswith("<context>\n</context>"):
        result = result[len("<context>\n</context>"):].lstrip("\n")
    return result


def split_injected(rendered: str, query: str) -> dict:
    """Split what `prefetch_context` returned back into block + query.

    `prefetch_context` hands back `context + "\\n\\n" + text`, so outside the
    request path the only measurable thing is the pair (rendered, query). The
    injected cost is the whole prefix, separators included. An empty block is a
    real zero, not a missing measurement.
    """
    rendered, query = rendered or "", query or ""
    prefix = ""
    if rendered != query and rendered.endswith(query):
        prefix = rendered[: len(rendered) - len(query)]
    sections = injected_section_sizes(prefix)
    return {
        "injected_chars": len(prefix),
        "injected_tokens": prompt_token_estimate(len(prefix)),
        "injected_sections": sections,
        "injected_section_tokens": {k: prompt_token_estimate(v)
                                    for k, v in sorted(sections.items())},
    }


def log_turn_prompt_budget(injected: str, *, session_id: str | None = None,
                           system_prompt_chars: int | None = None) -> dict:
    """Log this turn's injected-context size against the shared prompt budget.

    `build_system_prompt` logs the system half with its component breakdown
    (#466); this is the other half. Skills/vault/fact injection is where a turn
    actually grows — a 40 KB system prompt with a 60 KB `<context>` block is
    still 100 KB before the conversation starts, and until now neither half was
    ever measured. `system_prompt_chars` is optional so the two halves can be
    totalled by whoever has both.

    `context_sections` (#562) splits the block by section. It is exact even
    though the caller passes block + user message: the message sits outside
    every section, so it is attributed to none (#817 — `context_chars` itself
    still counts the message).
    """
    chars = len(injected or "")
    total = chars + (system_prompt_chars or 0)
    sections = injected_section_sizes(injected or "")
    report = {
        "context_chars": chars,
        "context_est_tokens": prompt_token_estimate(chars),
        "context_sections": sections,
        "system_chars": system_prompt_chars or 0,
        "turn_total_chars": total,
        "turn_total_est_tokens": prompt_token_estimate(total),
        "budget_chars": PROMPT_BUDGET_CHARS,
        "over_budget": total > PROMPT_BUDGET_CHARS,
    }
    logger.info(
        "PROMPT_BUDGET session=%s context=%dc/%dt  system=%dc  turn_total=%dc/%dt"
        "  budget=%dc  over_budget=%s  sections=%s",
        session_id or "-", chars, report["context_est_tokens"],
        report["system_chars"], total, report["turn_total_est_tokens"],
        PROMPT_BUDGET_CHARS, report["over_budget"],
        " ".join(f"{k}={v}c" for k, v in sorted(sections.items())) or "-",
    )
    return report


def prefetch_context(text: str, session_id: str | None = None,
                     plan_mode: bool | None = None,
                     query_text: str | None = None) -> str:
    """
    Return the user message with a <context> block prepended if relevant
    skill/fact/vault content was found. Returns original text unchanged if
    nothing matches or the message is too short to bother.

    If session_id is provided, maintains conversation focus state to improve
    vault search quality across turns. Short/vague messages benefit from
    accumulated topic keywords. Also drains the session's ambient prefetch
    queue (#295 Mechanism 1) so background producer signals are folded
    into this turn's context.

    `plan_mode` lets a caller that already loaded the session pass the flag
    through; when None it is read from the session JSON.

    `query_text` overrides what is searched (see `prefetch_context_async`).

    Blocks the calling thread for up to PREFETCH_BUDGET_MS. From coroutine
    code use `prefetch_context_async` instead.
    """
    q = text if query_text is None else query_text
    prep = _prefetch_prepare(q, session_id, plan_mode)
    if prep is None:
        return text
    try:
        return _prefetch_run(q, *prep, session_id=session_id, message=text)
    except Exception:  # noqa: BLE001
        return _recover_from_run_failure(text, prep, session_id)


async def prefetch_context_async(text: str, session_id: str | None = None,
                                 plan_mode: bool | None = None,
                                 query_text: str | None = None) -> str:
    """`prefetch_context` for coroutine callers: the cheap bookkeeping runs
    on the loop thread (in request order), the budgeted search phase runs
    in a worker thread so the event loop keeps serving other sessions,
    SSE streams, and Inner Voice while we wait.

    `query_text`, when given, is what retrieval searches and the focus tracker
    learns from; `text` is still what the returned message ends with."""
    q = text if query_text is None else query_text
    prep = _prefetch_prepare(q, session_id, plan_mode)
    if prep is None:
        return text
    try:
        return await asyncio.to_thread(_prefetch_run, q, *prep,
                                       session_id=session_id, message=text)
    except Exception:  # noqa: BLE001
        return _recover_from_run_failure(text, prep, session_id)


def _recover_from_run_failure(text: str, prep: tuple, session_id: str | None) -> str:
    """A crash in the budgeted half costs this turn its context, nothing more.

    Before 2026-11-10 an exception here reached the route as a 500 — after
    `_prefetch_prepare` had already drained the session's ambient queue and the
    next-session notes, and delivery consumes. The drained entries are put back
    so the next turn delivers them, and the turn goes ahead with the bare
    message.

    The notes go back through `restore_next_session_note`, which re-runs none of
    the store's admission checks: the store took this text the first time, and a
    rescue path that can refuse what it is rescuing turns a lost context block
    into a lost signal — quietly, because the `except` below is a log line. Each
    note keeps the `expires_at` it already had, so the failed turn neither extends
    a deadline nor shortens one; only a note whose deadline passed *while* the
    turn was running is left out, and that is the deadline doing its job.
    """
    logger.exception("prefetch: budgeted half raised; turn runs without context")
    ambient_entries, notes = prep[0], prep[1]
    if session_id and ambient_entries:
        try:
            from app.sessions_io import enqueue_ambient_prefetch
            for entry in reversed(ambient_entries):   # drained newest-first
                enqueue_ambient_prefetch(session_id, entry)
        except Exception:  # noqa: BLE001
            logger.warning("prefetch: could not re-queue %d ambient entries for %s",
                           len(ambient_entries), session_id, exc_info=True)
    if notes:
        try:
            from app.next_session_notes import restore_next_session_note
            now = time.time()
            for n in notes:
                if n.expires_at and n.expires_at <= now:
                    continue     # its deadline passed while the turn was running
                restore_next_session_note(n)
        except Exception:  # noqa: BLE001
            logger.warning("prefetch: could not restore %d next-session notes",
                           len(notes), exc_info=True)
    return text


def _format_ide_state() -> str:
    """Render the current IDE block as a compact tag, or "" if none.

    Reads the in-memory MC state mirror — same process as the FastAPI
    backend, no HTTP round-trip.
    """
    try:
        from app.mc_state import get_ide_snapshot
        snap = get_ide_snapshot()
    except Exception:
        return ""
    if not snap:
        return ""
    open_folder = snap.get("open_folder")
    visible_file = snap.get("visible_file")
    open_tabs = snap.get("open_tabs") or []
    lines = ["<ide_state>"]
    if open_folder:
        lines.append(f"  open_folder: {open_folder}")
    if visible_file:
        lines.append(f"  visible_file: {visible_file}")
    if open_tabs:
        lines.append(f"  open_tabs: [{', '.join(open_tabs)}]")
    if len(lines) == 1:
        return ""
    lines.append("</ide_state>")
    return "\n".join(lines)


# ── Dated fact lines ──────────────────────────────────────────────────────────
#
# A `<facts>` line used to carry no date, so a temporal question ("which did I
# mention first?", "how long ago?") had nothing in the block to reason from —
# LloydMemEval v1's temporal slice scored 0.21 under the prefetch arm. The date
# shown is the best one the record holds, in this order: `event_date` (when the
# thing happened), `valid_at` (when it became true), a date in `source_doc`
# (`memory/2026-11-30.md`, `sessions/20261130_…` — when it was said), and last
# `created_at` (when it was extracted, which a bulk re-extraction can put months
# after the fact). A record with none renders exactly as before. The suffix grows
# by five characters (`(2026-11-30, conf 0.9)` against `(confidence: 0.9)`), so
# six lines cost at most 30 more; `prefetch.facts.dates: false` restores the old form.

_SOURCE_DATE_RE = re.compile(r"(?<!\d)(20\d{2})-?(\d{2})-?(\d{2})(?!\d)")


def _facts_dates_enabled() -> bool:
    try:
        from app.config import CONFIG

        val = os.environ.get("LLOYD_PREFETCH_FACT_DATES") or ((CONFIG.get("prefetch") or {}).get("facts") or {}).get("dates", True)  # env: an eval arm's switch
    except Exception:  # noqa: BLE001
        return True
    return val is not False and str(val).strip().lower() not in ("0", "false", "off", "no")


def fact_date(fact: dict) -> str:
    """`YYYY-MM-DD` for a fact record, or "" when it carries no usable date."""
    from datetime import date as _date, datetime as _dt

    def _ok(y: str, m: str, d: str) -> str:
        try:
            return _date(int(y), int(m), int(d)).isoformat()
        except ValueError:
            return ""

    for key in ("event_date", "valid_at"):
        raw = str(fact.get(key) or "").strip()
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", raw)
        if m and _ok(*m.groups()):
            return _ok(*m.groups())
    m = _SOURCE_DATE_RE.search(str(fact.get("source_doc") or ""))
    if m and _ok(*m.groups()):
        return _ok(*m.groups())
    raw = str(fact.get("created_at") or "").strip()
    if raw:
        try:
            from zoneinfo import ZoneInfo
            stamp = _dt.fromisoformat(raw.replace("Z", "+00:00"))
            if stamp.tzinfo is not None:
                stamp = stamp.astimezone(ZoneInfo("America/Los_Angeles"))
            return stamp.date().isoformat()
        except ValueError:
            m = re.match(r"(\d{4})-(\d{2})-(\d{2})", raw)
            if m:
                return _ok(*m.groups())
    return ""


def _dated_fact_line(entity: str, fact_text: str, conf, fact: dict) -> str:
    """The `<facts>` bullet for one record: dated when the record has a date."""
    when = fact_date(fact) if _facts_dates_enabled() else ""
    if when:
        return f"- [{entity}] {fact_text} ({when}, conf {conf})"
    return f"- [{entity}] {fact_text} (confidence: {conf})"


# ── The <open_loops> leg (personal store) ─────────────────────────────────────
#
# `app.personal_surface.open_loops_block` decides what (if anything) a turn gets;
# this is only the plumbing that keeps it inside the turn's wall. It is submitted
# at t0 on its own one-thread pool (never the six-leg pool, whose width is the
# retrieval legs') and awaited only for what is left of `PREFETCH_BUDGET_MS` after
# the other legs; a leg that misses the wall is dropped for the turn. Spliced
# before `</context>` after `<ide_state>`, so a turn with no other context still
# gets a block of its own.

_open_loops_pool: ThreadPoolExecutor | None = None
_open_loops_pool_lock = threading.Lock()


def _open_loops_submit(session_id: str | None):
    if not session_id or is_background_session_name(session_id):
        return None
    try:
        from app.personal_surface import open_loops_enabled, pick_open_loops
        if not open_loops_enabled():
            return None
        global _open_loops_pool
        with _open_loops_pool_lock:
            if _open_loops_pool is None:
                _open_loops_pool = ThreadPoolExecutor(max_workers=1,
                                                      thread_name_prefix="open-loops")
        return _open_loops_pool.submit(pick_open_loops, session_id)
    except Exception:  # noqa: BLE001
        logger.warning("open_loops: could not start the leg", exc_info=True)
        return None


def _splice_open_loops(context: str, fut, t0: float, session_id: str | None = None) -> str:
    if fut is None:
        return context
    remaining = PREFETCH_BUDGET_MS / 1000.0 - (time.monotonic() - t0)
    try:
        got = fut.result(timeout=max(0.0, remaining))
    except Exception as exc:  # noqa: BLE001 — a timeout included: dropped, said so
        logger.info("prefetch open_loops dropped (%s)", type(exc).__name__)
        return context
    block, picked = got if isinstance(got, tuple) else (got, [])
    if not block:
        return context
    if picked and session_id:
        # Marked only now that the block is in the turn: a leg that missed the
        # wall above has shown nothing, and its items stay eligible next turn.
        from app.personal_surface import mark_shown
        mark_shown(session_id, picked)
    if context:
        head = context.rsplit("</context>", 1)
        return head[0] + block + "\n</context>"
    return "<context>\n" + block + "\n</context>"
