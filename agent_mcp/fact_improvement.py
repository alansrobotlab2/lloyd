#!/usr/bin/env python3
"""
Lloyd MCP Server: fact improvement — the feedback loop over the knowledge graph.

Backlog #376, Priority 1. Cognee ships an `improve` operation that learns from
feedback to refine memory quality; until now Lloyd had the *writers*
(`fact_invalidate`, `fact_resolve`) and no caller that knew when to use them.
`fact_resolve(auto_resolve=…)` had zero automated callers, and the one place
that claimed to learn from feedback — dream consolidation — is dead text (#463).

Why this is a module and not just a cron line over `fact_resolve`
----------------------------------------------------------------
The detector is not a verdict. `_detect_contradictions_sync` fires when two
facts of the same entity share >0.6 token overlap, which is *two facts phrased
alike*, not necessarily two facts that disagree — measured on `Lloyd`: 32,857
"contradictions" from 5,489 facts. That heuristic is exactly why
`fact_resolve`'s `auto_resolve` stopped defaulting to true. So a loop that
auto-resolved whatever the detector returned would be a fact-deletion machine
with extra steps.

Every action here therefore needs an independent reason *on top of* the
detector's pairing:

  confidence    the two sides' confidence differs by ≥ MIN_CONFIDENCE_GAP *and*
                the higher side is attributable — carries `source_doc` or
                `created_at`. A smaller gap is extraction noise, and on
                extracted facts confidence encodes capture kind, not truth
                (#701), so the 0.9 < 0.95 pair condemns nothing; and a row
                carrying neither field beating one that carries either is the
                extractor's default `1.0` beating a sourced claim (#1348), so
                that pair is reported too, never acted on. *And the gap is not
                the whole basis either* (#4490): this branch asks the SAME
                predicate question the one below asks, because for its first two
                months it asked only whether the two numbers differed, so a pair
                whose sole semantic link was an `opposing_terms:<a>/<b>` keyword
                hit expired a row as soon as its confidences differed by exactly
                the floor — the 2026-11-21 run's only planned action, a
                Streaming MCP failure-rate threshold expiring a structural-
                deviation claim from another document, both can be true, linked
                only by the words success/failure. Such a pair is now reported in
                the plan's and the record's `keyword_only_flags` too, never acted
                on; the field name, and `_keyword_only_age_flags`, both predate
                the confidence half of what they now report.
                *Attributable is not the same as independent*, and only one of
                the two was ever checked: a pair whose sides carry the SAME
                non-empty `source_doc`, or the same non-empty `source_hash`, is
                one document restated twice, and one document is one reason —
                not two that happen to disagree (#1941). Such a pair is flagged
                `shared_lineage` on the pair itself, counted in the record's
                `lineage_withheld_pairs`, and never acted on. This veto is on
                the confidence basis ONLY: on the `created_at` basis a later
                write inside the same document is the whole evidentiary value of
                write order, and vetoing it there is vetoing the basis.
  created_at    one was written ≥ MIN_STALE_GAP_DAYS after the other, so the
                older one is the one a later write superseded → expire it.
                *Write order alone is not a basis* (#2078): the pair also has to
                name one identifier-shaped PREDICATE TOKEN — `/rtx/dldenoiser/
                responsiveDenoising`, `sim.has_gui` — in BOTH facts, because
                otherwise the only evidence that the two rows are about the same
                thing is the keyword opposition that already paired them, which
                is #701's screen being read as an authority. A pair that clears
                the age test and fails the predicate test is reported in the
                plan's and the record's `keyword_only_flags`, never acted on.
                *And the shared token has to be a predicate, not the SUBJECT*
                (#2199): a fragment cut out of a longer identifier names nothing,
                and a token that is the entity's own name — or a prefix of it, or
                of a known alias for it — is what every pair in that entity's
                file shares anyway.
                *And the two texts have to value the shared token DIFFERENTLY*
                (#2310): co-naming `metadata.pinned` says the rows are ABOUT one
                field, not that they DISAGREE about it, and the pair this cost
                reads `metadata.pinned is true` against `metadata.pinned re-read
                as true` — one claim measured twice, 1 day apart, planned for
                expiry on 2026-10-06. A token both facts assert the SAME boolean
                value of is dropped from the basis, and the flag then names that
                token and its value instead of claiming the pair shares no token.
                The `reason` then names EVERY token that
                survives, not the alphabetically-first one.
  same day, same confidence → no basis. Reported, never acted on.

Each admitted action also names the detector's own trigger — the
`opposing_terms:<a>/<b>` the pair was classified by — so a reviewer reads the
specific pair that fired and can reject it (#701).

Writers are the existing tools, called as functions. This module never edits a
fact file: three writers of `expired_at` would be the same drift bug
`fact_profile` and the router already had (agent_mcp/facts.py:71-82), and
`fact_*` are the documented owners.

Dry-run by default. `apply=True` is opt-in, and each run writes a record under
`_pipeline/improvement/` with before/after active-fact counts so a run can be
audited or its reasoning re-read afterwards. That record also names the fact
tree, the store file and the code commit it acted on, and flags itself
`isolated` when those are not the production locations — without them, a
verification pass against a redirected copy and a real expiration are
byte-shape identical in the same directory (#700).
"""

from __future__ import annotations

import datetime
import json
import logging
import re
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

from app import paths as _paths
from app.gitinfo import head_commit as _head_commit
from app.paths import LLOYD_HOME, PIPELINE_DIR, VAULT_FACTS_ROOT, VAULT_ROOT
from agent_mcp._shared import _find_entity_dir
from agent_mcp.facts import (
    _apply_fact_marks,
    _CONTRADICTION_TRACE,
    _contradiction_trace,
    _detect_contradictions_sync,
)
from agent_mcp.retrieval import (
    FACT_GODNODE_THRESHOLD, get_facts_sync as _get_facts_sync)
from app.kg_store import StoreUnavailable as _StoreUnavailable, store as _store

logger = logging.getLogger("lloyd.improvement")

# Overridable module-level names: tests point these at a temp tree.
FACTS_ROOT = VAULT_FACTS_ROOT
# Three places a correction gets recorded, in three shapes. The compiled-in single
# path could see only the first: `memory/corrections.md`, whose newest heading
# was 2026-05-08 and whose file mtime was Aug 23, while the operator's live
# corrections — `## corrections_log` bullets in `lloyd/USER.md`, dated
# 09-07/08/09 — were invisible to the loop (no `.py` in the repo named
# `corrections_log` at all). Every shape gets a parser and every file gets read,
# because pointing the heading regex at a bullet list returns a silent
# zero, which is the old blindness with a new filename in the record. The third
# shape is the loaded-memory index (#2789), and it is the one the live channel
# runs through today: the USER.md ruling of 2026-09-14 moved per-run corrections
# out of that file, its `## corrections_log` is 2 standing bullets that can only
# be fallback-dated, and a `[feedback]` bullet added to `lloyd/MEMORY.md` was read
# by nobody — so the pass printed a dry channel while corrections were being
# honoured in the file it never opened.
CORRECTIONS_PATH = VAULT_ROOT / "memory" / "corrections.md"          # `## <date> — <text>`
CORRECTIONS_BULLETS_PATH = VAULT_ROOT / "lloyd" / "USER.md"          # `- 2026-09-11: <text>`
# The loaded-memory index, which is where a ruling that gets honoured actually
# lands now: its dated `[feedback]` bullets are the shape corrections took after
# `memory/corrections.md` stopped being written on 2026-05-08 and after
# `lloyd/USER.md`'s `## corrections_log` was reduced to standing prose by the
# 2026-09-14 ruling. Measured on the live vault: 87 tagged index bullets, 12 of
# them `[feedback]` and dated 2026-09-08 → 2026-09-30, so four of those twelve sit
# inside a 30-day window read from 2026-10-15 while the other two logs contribute
# zero — which is why the pass reported `no_entries_in_window` for 160 days with
# corrections in fact being recorded, and honoured, one file away.
CORRECTIONS_MEMORY_INDEX_PATH = VAULT_ROOT / "lloyd" / "MEMORY.md"   # `- [feedback] (2026-09-11): <text>`
CORRECTIONS_BULLETS_SECTION = "corrections_log"
# Overridable for tests, like FACTS_ROOT. None means "the three constants above",
# read at CALL time rather than import time: a caller that repoints
# `CORRECTIONS_PATH` — every test of this reader does — has to change what the
# read sees, and a list assembled here at import would have frozen the real
# paths before the first patch landed.
CORRECTIONS_SOURCES: list[Path] | None = None


def corrections_paths() -> list[Path]:
    """The correction logs this reader will consult, in order."""
    if CORRECTIONS_SOURCES is not None:
        return list(CORRECTIONS_SOURCES)
    # Read the module globals, so repointing any one constant repoints the read.
    return [CORRECTIONS_PATH, CORRECTIONS_BULLETS_PATH, CORRECTIONS_MEMORY_INDEX_PATH]


def corrections_source_label(path: Path) -> str:
    """The surface a corrections source is: its containing directory and its
    filename, `memory/corrections.md`, `lloyd/USER.md`, `lloyd/MEMORY.md`.

    Never absolute, so a label in a prompt or a report means the same thing under
    another `VAULT_ROOT` or in a `tmp_path` fixture, and the label a reader sees is
    the string that reader would grep for. The three live sources resolve to exactly
    those three strings because `lloyd/USER.md` and `lloyd/MEMORY.md` sit in the
    `lloyd/` directory beside the vault root and `corrections.md` in `memory/`.
    """
    return f"{path.parent.name}/{path.name}"


#: Stands in for a date on an entry whose source has none — a `## corrections_log`
#: section with no dated bullet is status `undated` and is still an operator ruling.
CORRECTIONS_UNDATED_STAMP = "[no date]"

#: Default cap on the rendered block. `scripts/autoresearch/hypothesis_generator.py`
#: is the caller this was sized for, and its own comment records why a cap is
#: load-bearing there: the whole rendered prompt measured 47,228 chars (~11.8k
#: tokens) against the live vault, of a 131,072-token engine context, and the block
#: this replaces was a `tail=2000` of ONE file. Three sources at 2,000 each would
#: have tripled it, so the bound is pinned by
#: `tests/test_memory_improvement.py::test_recent_corrections_text_is_bounded_by_limit_chars_and_keeps_labels`
#: rather than trusted.
CORRECTIONS_TEXT_BUDGET_CHARS = 2500


def recent_corrections_text(limit_chars: int = CORRECTIONS_TEXT_BUDGET_CHARS) -> str:
    """The operator's corrections from EVERY source, each line labelled with its
    source — for a reader that must not miss a ruling recorded somewhere other than
    `memory/corrections.md`.

    Renders `corrections_paths()` in order: `memory/corrections.md`,
    `lloyd/USER.md` `## corrections_log`, and the `lloyd/MEMORY.md` index's
    `[feedback]` bullets. Every returned line is prefixed by
    `corrections_source_label()` — `[memory/corrections.md]`, `[lloyd/USER.md]`,
    `[lloyd/MEMORY.md]` — then its date
    (or `CORRECTIONS_UNDATED_STAMP`), newest first, so a reader can attribute a
    ruling to the surface it was made on.

    Entries come from `_corrections_entries(path)`, the same shape-dispatching
    per-source parser `read_correction_signals` uses, NOT a raw tail of each file.
    That distinction is the point of the function: the MEMORY.md leg yields only
    `[feedback]` index bullets, so a `[project]` or `[reference]` bullet on that
    surface never reaches a prompt as though it were a correction, and no file's
    arbitrary standing prose reaches it either. A source that parses to no entries
    contributes nothing; a source that is absent, unreadable or `missing` contributes
    nothing and raises nothing — a reader is not the place to complain about a
    missing log.

    `limit_chars` bounds the RETURNED string. Overflow is dropped whole at an entry
    boundary, so a line is never cut mid-sentence and a label is never cut off. One
    deliberate exception: if the single newest entry is itself longer than the cap,
    its label survives and only its text is ellipsised — a caller asking for 40
    characters still gets an attributable correction instead of the first 40
    characters of an unattributed file.

    Deliberately does NOT apply `CORRECTIONS_WINDOW_DAYS`. That window is why
    `read_correction_signals` can report a stale log as stale; a proposer prompt that
    silently dropped a ruling the operator made 40 days ago would be worse than one
    that shows it. Recency here is the ordering (newest first) plus the byte budget.
    """
    rows: list[tuple[str | None, str, str]] = []
    for path in corrections_paths():
        entries, _status, _skipped = _corrections_entries(path)
        label = corrections_source_label(path)
        for d, text in entries:
            rows.append((d, label, text))
    # Newest first. An undated entry sorts last rather than first: "no date" is not
    # evidence of recency, and it is not evidence of long ago either.
    rows.sort(key=lambda r: r[0] or "", reverse=True)
    lines: list[str] = []
    for d, label, text in rows:
        head = f"[{label}] {d or CORRECTIONS_UNDATED_STAMP} "
        line = head + text
        if not lines and len(line) > limit_chars:
            # The newest entry alone busts the whole budget: keep the attribution,
            # ellipsize only the text.
            if limit_chars <= len(head):
                return line[:limit_chars]
            return head + text[: max(0, limit_chars - len(head) - 1)] + "…"
        if lines and len("\n".join(lines + [line])) > limit_chars:
            break                        # every remaining entry is at least as old
        lines.append(line)
    return "\n".join(lines)


# A correction is evidence about a *recent* mistake. Undated, a March heading fed
# the nightly loop forever and its two entities outranked every fresh drift write
# in every run, permanently. Entries outside the window are counted in the record
# and contribute no entity.
CORRECTIONS_WINDOW_DAYS = 30
RECORD_DIR = PIPELINE_DIR / "improvement"

# Entity dirs holding a fact whose own `created_at` is inside this window count
# as "a writer has been here recently, and that fresh claim is the one most
# likely to already be stale". Three days: the nightly extractor runs daily, so
# one cycle of slack.
DRIFT_WINDOW_DAYS = 3
# A drift pool this large a share of the entity dirs is not a recency slice, it
# is the corpus (#1461: 11,806 of 11,807 on 2026-09-25, off file mtimes the
# nightly rebuild resets). The run still scans its newest-created `limit`, but
# it says `sweep` beside the counts rather than letting `of 11806` read as a
# selection.
DRIFT_SWEEP_FRACTION = 0.9
# The one timestamp the drift signal reads: a fact row's own `created_at`, as
# the fact markdown's front matter carries it (`  created_at: '2026-09-23T…'`,
# one per row). Read by regex over the front matter rather than through YAML:
# the walk covers every fact file in the tree each run, and a YAML parse of
# ~31k files is the difference between a second and a minute.
_CREATED_AT_RE = re.compile(
    r"""^[ \t-]*created_at:[ \t]*['"]?([0-9][^'"\n#]*?)['"]?[ \t]*$""", re.M)
# The minimum age gap before "written later" is evidence of "superseded".
# Same-day pairs are re-phrasings, not corrections — that is the class that
# produced the 32,857 false positives.
MIN_STALE_GAP_DAYS = 1.0
# Act only on pairs the detector flagged for *opposing terms* (working/broken,
# enabled/disabled, true/false…). The detector's other trigger is
# `_token_overlap > 0.6` alone, which labels two facts that say nearly the same
# thing a contradiction — on this tree that is the dominant mode, and picking
# one of a near-duplicate pair to expire is a dedupe decision made by whichever
# fact happened to carry a lower confidence number. Measured: acting on those
# pairs is what moved `fact_entity_recall` 0.35 -> 0.30, i.e. it deleted useful
# facts. Near-duplicate pairs are reported, never acted on.
REQUIRE_OPPOSING_TERMS = True
# The smallest confidence difference that counts as evidence (#701). On this
# corpus a fact's confidence records *how it was captured*, not how true it is:
# vault-maintenance notes carry 1.0 and extracted content 0.9/0.95, so a 0.05
# gap is extraction noise — and the 2026-09-08 dry run condemned facts on
# exactly `0.9 < 0.95` and `0.85 < 0.9`, the two smallest gaps on the board.
# The pair worth acting on is the one where one side was confidently asserted
# and the other was barely believed.
#
# This floors the CONFIDENCE basis only. The equal-confidence path rests on a
# different basis — write order, via `_loser_by_age` and MIN_STALE_GAP_DAYS —
# and a pair with identical confidences reaches it exactly as it did before.
MIN_CONFIDENCE_GAP = 0.1
# Sub-trillion slack so the floor is `>=` and not `>`. Confidence values are one-
# and two-decimal, and `1.0 - 0.9` computes to 0.09999999999999998, which is
# below the constant it is compared against. No confidence on this corpus is
# specified finer than three decimals, so this cannot let a 0.0999999 pair
# through; it only undoes representation error.
_GAP_TOLERANCE = 1e-9
# The shape that makes an equal-confidence pair's age worth acting on (#2078):
# one identifier-shaped PREDICATE token that BOTH facts name. A fact that names
# a predicate — `/rtx/dldenoiser/responsiveDenoising`, `sim.has_gui` — is a
# claim about one named thing, so "the later write supersedes it" is a claim
# about that thing. A fact that names no predicate can only be paired by its
# wording, and wording is what `opposing_terms` already read: keyword opposition
# plus `created_at` order is the detector agreeing with itself, which is #701's
# ruling ("a required screen, not an authority").
#
# The shape is deliberately narrow: a SLASH PATH (`rtx/dldenoiser/
# responsiveDenoising`, `agent_mcp/fact_improvement.py`) or a DOTTED IDENTIFIER
# (`sim.has_gui`, `voice.log`), over `[A-Za-z0-9_]` segments. Hyphens are not
# joiners, on purpose — `connection-refused`, `read-only`, `state-of-the-art`
# are English compounds, and counting them is the "shared word is too loose"
# failure: both of the live false witnesses say "TTS", and a shared word would
# have paired them again. URLs are stripped before the read, so a shared
# citation cannot become a basis either — co-naming one source document is
# #1941's ONE reason, not a predicate.
#
# But "not a joiner" is not the same as "not a cut", and the difference was the
# hole (#2199): the pattern matches the part of `anthropic.claude-code` BEFORE
# the hyphen and returns it as if it were a whole identifier. `_predicate_tokens`
# drops such a truncated match — a fragment of one identifier names no predicate.
_URL_RE = re.compile(r"""\b(?:https?|ftp)://\S+""", re.I)
_PREDICATE_TOKEN_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*(?:(?:/|\.)[A-Za-z0-9_]+)+")
#: Shortest token counted. Below this a `.` or `/` in a sentence is more likely
#: punctuation than part of a name.
_MIN_PREDICATE_TOKEN_LEN = 4
# ── What a shared token's VALUE does to the basis (#2310) ───────────────────
#
# Co-naming a token says two facts are ABOUT one name; it does not say they
# DISAGREE, and #2078's bar asked only the first question. The live pair that
# this gap planned to expire reads `metadata.pinned is true` on one side and
# `metadata.pinned re-read as true` on the other: one claim, measured twice,
# admitted because both sentences contain the string `metadata.pinned`. So the
# token has to carry what each text PREDICATES of it before it can authorise an
# expiry. These two constants say where a value may be found and which words
# count as one.
#
# The vocabulary is the boolean half of `facts._OPPOSING_PAIRS` and nothing
# more, deliberately: those are the words the detector's own screen already
# reads as opposition, so a pair withheld here is a pair whose named predicate
# the screen and the token read the same way, and no new claim about English is
# being invented down here. A value outside the vocabulary (`gate = 30`,
# `mode fast`) reads as "no value asserted", which is #2078's answer — the pair
# stays admitted. The asymmetry is on purpose: this guard only ever withholds on
# the narrowest evidence there is, the same literal word on both sides.
#
# The window is what keeps a found value ATTACHED to the token it follows. The
# pair that motivated this all had its `false` three clauses after its own
# token, inside `ms-python.python (pinned false)` — another subject's control
# clause, which is exactly the token-with-the-wrong-argument case #2078's
# docstring said the basis had to rule out.
_PREDICATE_VALUE_RE = re.compile(r"\b(true|false|enabled|disabled)\b", re.I)
_PREDICATE_VALUE_WINDOW = 60
# The two fields that name WHERE a row came from, checked for agreement across a
# pair (#1941). Both are per-record fields on the fact markdown itself, read
# through the same YAML parse that produced the rows the plan loop is holding —
# verified on the live tree 2026-10-01: two rows of
# `_pipeline/vault-derived/facts/LLM Inference/LLM Inference-general.md` carry
# identical `source_hash` values, so the veto needs no new read. (The hash is
# quoted as a field name, not a value, because a bare hex run in a comment reads
# as a commit sha to anything that validates citations against this repo, where
# no such object exists.)
#
# Both are asked because neither is a superset of the other: the same document
# can be cited by two paths, giving two `source_doc` strings over one
# `source_hash`, and `source_hash` is missing on rows written before a writer
# stamped one (120,572 of the 121,112 active rows carry it, against 121,103
# carrying `source_doc`). That near-universality is what makes this veto
# reachable — 19,933 (entity, `source_doc`) groups hold ≥2 rows — and it is the
# same fact that makes the *presence* of these fields useless as a reason: the
# #1348 guard asks only whether a row has one, and on 2026-10-01 every active
# row does, because `created_at` is on 121,112 of 121,112.
_LINEAGE_FIELDS = ("source_doc", "source_hash")
# Cap per entity: a god-node's contradiction list is noise, and expiring 20
# facts because a heuristic shrugged is not an improvement.
MAX_ACTIONS_PER_ENTITY = 5
# Cap per run across all entities.
MAX_ACTIONS_PER_RUN = 25
# The two things `entry["stopped"]` can say about an entity's apply loop, named
# because the difference is the whole content of the alarm downstream: a budget
# stop is the ordinary end of a capped apply, while the blast-radius halt means
# one action marked more than one fact and the loop refused to keep deleting.
# `scripts/memory/fact-improvement.py` exits on the VALUE of the second one only
# (#3006) — keying on a `stopped` key being present at all would make every
# budget-limited run red, which is how an alarm gets ignored.
RUN_BUDGET_STOP = "run action budget"
BLAST_RADIUS_HALT = "blast radius exceeded one fact per action"
# Substring length used to aim `fact_invalidate` at one fact. The tool matches
# on a case-insensitive substring, so a 60-char prefix is specific in practice.
_SUBSTRING_LEN = 60

# Entity-shaped token in a corrections heading: capitalized word-run that is
# also a known entity, checked against the store — a heading alone is a guess.
_TOKEN_RE = re.compile(r"\b[A-Z][A-Za-z0-9][A-Za-z0-9._-]{1,}\b")
_DATE_IN_HEAD_RE = re.compile(r"\b20\d{2}-\d{2}-\d{2}\b|\b[A-Z][a-z]{2,8}\s+\d{1,2}\b")


# ── signal sources ───────────────────────────────────────────────────────────

def _store_probe() -> dict:
    """Whether the knowledge-graph store answers, from ONE probe.

    #1383: `_known_entities` and `_active_count` convert every store failure
    into the `{}` / `-1` sentinels by design — a missing count must never read
    as a zero — so `run_improvement` never sees the exception, and the
    2026-09-23 nightly ran with no `kg.sqlite` at all, printed
    `active -1 -> -1 (delta None)`, wrote a record saying
    `corrections_status: registry_unreadable`, and exited 0 as if the graph
    had been read and found clean. The sentinels stay; what must not stay
    silent is the verdict. The probe performs the same read `_active_count`
    makes — open the store, count active facts — so it describes the store
    this pass actually consults, and its error text names the failing class
    and the path it could not open (`StoreUnavailable: no knowledge-graph
    database at …`). Returns both keys always; a pass can never be silent
    about whether the store was seen.
    """
    try:
        _store().facts_idx.count(entity=None, active_only=True)
    except Exception as exc:  # noqa: BLE001 - StoreUnavailable and everything the driver raises
        return {"store_ok": False, "store_error": f"{type(exc).__name__}: {exc}"}
    return {"store_ok": True, "store_error": None}


def _known_entities() -> dict[str, str]:
    """lowercased entity name → canonical, from the entity registry.

    An empty map means the store is unreadable; callers must then decline to
    act rather than fall back to guessing from the heading's own capitalisation
    — that is how you end up expiring facts about a word.
    """
    try:
        return {name.lower(): name for name in _store().entities.all()}
    except Exception:  # noqa: BLE001 - a store that cannot answer must not become a guess
        return {}


_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_BULLET_DATE_RE = re.compile(
    r"^\s*[-*]\s*(?:\*\*)?\s*(\d{4}-\d{2}-\d{2})\s*(?:\*\*)?\s*[:.\-—]?\s*(.*)$")
_SECTION_HEAD_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.M)
# The bullet marker, stripped from an UNDATED bullet to recover its prose (#2198).
_BULLET_MARK_RE = re.compile(r"^\s*[-*]\s+")
# The loaded-memory index shape (#2789): every line of the index is a bullet led by
# one of three memory tags, and only `[feedback]` names a correction the operator
# made. `[project]` and `[reference]` are index lines about state and about where
# things live — counting them as corrections would credit the operator with 75
# mistakes they never made, which is the same class of falsehood as counting a
# heading's standing prose as an entry. Detection is by these tags appearing in the
# text, never by the filename, for the reason `_corrections_entries` states: shape
# picks the parser, so a test that repoints a path still parses what the file is.
_INDEX_TAG_RE = re.compile(r"^\s*[-*]\s*\[(feedback|project|reference)\](?![A-Za-z])",
                           re.I | re.M)
_INDEX_FEEDBACK_LINE_RE = re.compile(r"^\s*[-*]\s*\[feedback\](?![A-Za-z])(.*)$", re.I)
# The one tag class that class names a correction, published as a name so the record
# and the stdout line can state WHICH class a `skipped` count was taken against
# (#4681). It is `_INDEX_FEEDBACK_LINE_RE`'s own spelling, and the test
# `test_only_a_feedback_bullet_in_a_memory_index_counts_as_a_correction` is what keeps
# the two in step — this constant reports the rule, it does not set it.
_INDEX_ADMITTED_CLASS = "feedback"
# The date a memory bullet carries: `(2026-09-11)`, inline after the tag rather
# than leading the line, which is why `_entry_date`'s leading-date legs miss it and
# this shape needs its own leg. A stamp is what the operator wrote; without it the
# entry stays undated and takes the single documented fallback clock, never a guess.
_INDEX_INLINE_DATE_RE = re.compile(r"\((\d{4}-\d{2}-\d{2})\)")
# The log's own last-changed date, used to place an entry that carries none
# (#2198). Read from the front matter by regex over the leading `---` block, in
# the style of `_CREATED_AT_RE` above, and only in that block: the body of
# `lloyd/USER.md` is loaded into every system prompt and mentions dates
# everywhere, and a date from prose is not a date the file was updated.
_FRONT_MATTER_BLOCK_RE = re.compile(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(\r?\n|$)", re.S)
_FM_UPDATED_RE = re.compile(r"""^[ \t]*updated:[ \t]*['"]?([^'"\n]+?)['"]?[ \t]*$""", re.M)
_FM_TIMESTAMP_RE = re.compile(r"""^[ \t]*timestamp:[ \t]*['"]?([^'"\n]+?)['"]?[ \t]*$""", re.M)
_LEADING_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
# Where a fallback date came from, so a reader can weigh it: `front_matter:updated`
# and `front_matter:timestamp` are dates a writer recorded about the file;
# `mtime` is only "some process wrote these bytes", which the nightly reflection
# job does on its own schedule and which therefore says nothing about when the
# correction was made.
FALLBACK_ORIGINS = ("front_matter:updated", "front_matter:timestamp", "mtime")
# `2026-09-11 02:41 PDT — ` between a heading's date and its text. Stripped so a
# heading's entity is not competing with its own timestamp for the token scan.
_TIME_IN_HEAD_RE = re.compile(r"^\s*\d{1,2}:\d{2}(:\d{2})?\s*[A-Za-z]{1,4}?\s*[—–-]?\s*")

# What the last corrections read saw, per file. `read_correction_signals` is a
# pure list in, list out today, and a `[]` it returns means four different
# things: no log, an empty log, a log whose format it cannot parse, a log whose
# entries are all too old. The record has to say which, or a silent zero keeps
# reading as "no corrections tonight" — see the run that reported exactly that
# while reading a four-month-old file. Overwritten on every read; tests and the
# run record read it through `last_corrections_read()`.
# The shape of `last_corrections_read()["undated_fallback"]` when nothing was
# undated (#2198). A zero here means "every entry carried a date"; the `None`
# date and the `None` summary mean no fallback was consulted at all, which is a
# different fact from "the fallback was consulted and found nothing".
_UNDATED_FALLBACK_NONE: dict = {"undated": 0, "admitted": 0, "date": None,
                                "origin": None, "summary": None}
# What a source reports for its tag census (#4681) when it is NOT an index. A
# loaded-memory index admits one tag class and steps over the others; a heading log and
# a `## corrections_log` bullet log carry no tag on any line, so they admit no class and
# step over nothing. The zeros and `None`s are published rather than the keys omitted: a
# per-source block that carries `skipped` for one file and not for the next is a block
# whose reader has to know, per file, which shape it was.
#
# Three numbers reach a reader. `skipped` is how many tagged bullets the parser passed
# over, `newest_skipped` the newest inline date among them, and `admitted_class` which
# tag it took instead — the three that make `entries: 10` on an index of 101 tagged
# bullets a statement about the admitted class rather than a false statement about the
# file. `read_correction_signals` derives a fourth, `skipped_newer`: of the skipped
# bullets, how many are dated AFTER the newest admitted one. That is the number which
# turns `newest_entry: 2026-11-10` from "the operator has been quiet for 18 days" into
# "12 bullets have landed since, under a tag this reader does not admit", and it is
# `None` when the source admitted no dated bullet, because with nothing admitted there
# is no earlier date for a skipped bullet to be newer than.
#
# `dates` is the parser's working list, consumed for `skipped_newer` and not published
# into the record; here it is `None` rather than `[]` precisely so that the shared
# constant hands out no mutable list a caller could append through. Copy this dict with
# `dict(...)` at every use site as `_UNDATED_FALLBACK_NONE` above is copied — a
# shared dict is one mutation away from reporting zero skipped bullets for the rest of
# the process's life.
_NO_SKIPPED_TAGS: dict = {"admitted_class": None, "skipped": 0,
                          "newest_skipped": None, "dates": None}
# What a run record says when the corrections read never happened — a
# `--sources drift` pass consults no log, and `corrections_status: null` would
# read as "the log was empty", which is the same false verdict in a new costume.
_NOT_READ: dict = {"status": "not_read", "sources": {}, "paths_yielding_signals": [],
                   "window_days": None, "stale_since": None, "newest_entry": None,
                   "undated_fallback": dict(_UNDATED_FALLBACK_NONE)}
_LAST_CORRECTIONS_READ: dict = {}

# Every status the corrections read can report, best first. One vocabulary, so a
# zero in the record is never ambiguous: `empty` means the log is empty,
# `undated`/`no_section`/`unreadable`/`missing` mean the loop could not see the
# log, and the two middle ones say whether there was anything to see inside the
# window or inside the entity registry. `read_correction_signals` is where the
# file-level status (`_corrections_entries`) is combined with the window and the
# registry into one of these.
#
# `fallback_admitted` (#2198) sits between the dated outcomes and the unseen ones
# because it is neither: something landed inside the window, but on the LOG's own
# clock rather than a date the operator wrote (`_file_fallback_date`), so it is
# evidence worth scanning and not evidence worth trusting equally. It is never the
# status of a log whose in-window content also contains a dated entry — those keep
# `entries_no_entity` or `signals` — so a standing correction admitted on the
# file's date can never be read back as a correction the operator dated today.
# A log whose undated entries' fallback date fell OUTSIDE the window is reported
# `no_entries_in_window` with `fallback_date` naming the date that decided it: the
# same window verdict as a stale dated log, and the `fallback_date`/`newest_entry`
# pair says which kind it was.
CORRECTIONS_STATUSES = ("signals", "empty", "entries_no_entity", "fallback_admitted",
                        "no_entries_in_window", "undated", "no_section",
                        "registry_unreadable", "unreadable", "missing", "not_read")


def _entry_date(line: str) -> tuple[str | None, str]:
    """(iso date or None, entry text) for a corrections line.

    An undated line still returns its own prose (#2198). It used to return `""`,
    which threw the text away with the date: the consumer counted the entry
    `undated` and `continue`d before the token scan, so the prose was invisible
    not only to the window but to everything downstream of it. That made the
    undated shape permanent — no reader could ever be taught to place such an
    entry, because there was nothing left to place.
    """
    stripped = line.strip()
    m = _DATE_RE.match(stripped.lstrip("#").strip())
    if m:
        rest = stripped.lstrip("#").strip()[len(m.group(0)):].lstrip(" —–-\t")
        return m.group(1), rest
    m = _BULLET_DATE_RE.match(line)
    if m:
        return m.group(1), m.group(2)
    return None, _BULLET_MARK_RE.sub("", stripped).strip()


def _file_fallback_date(path: Path) -> tuple[str | None, str | None]:
    """(iso date, origin) for a corrections log's own last-changed date.

    The one documented clock for an entry that carries none (#2198), so that a
    standing correction — prose written to change future behaviour, in a section
    whose own header says it is standing corrections and not a write-changelog
    (`lloyd/USER.md:74`), written both by hand and by the nightly reflection job
    — can be placed in or out of the window at all. Fixed order, first source
    that parses wins, and the origin is returned with the date because the three
    are not equally trustworthy:

      1. front matter `updated:`    → origin `front_matter:updated`
      2. front matter `timestamp:`  → origin `front_matter:timestamp`
      3. the file's mtime           → origin `mtime`

    The mtime leg is the weakest and is last on purpose: the reflection job
    rewrites `lloyd/USER.md` on its own schedule, so a file touched tonight reads
    as "changed tonight" whatever the correction inside it is dated. That is why
    an entry admitted on this clock is counted and statused apart from one the
    operator dated (`fallback_admitted`, `CORRECTIONS_STATUSES`). A fallback date
    outside `window_days` still admits nothing — the point of the clock is to be
    able to say *no*, which is the answer `undated` could never give.

    `(None, None)` means no clock was available at all: no parseable front-matter
    date and no readable stat. Such entries stay `undated`, which is the honest
    verdict rather than a zero dressed up as a window decision.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    fm = _FRONT_MATTER_BLOCK_RE.match(text)
    if fm:
        for origin, rx in (("front_matter:updated", _FM_UPDATED_RE),
                           ("front_matter:timestamp", _FM_TIMESTAMP_RE)):
            m = rx.search(fm.group(1))
            if m:
                d = _LEADING_ISO_DATE_RE.match(m.group(1).strip())
                if d:
                    return d.group(1), origin
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None, None
    return (datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc)
            .date().isoformat()), "mtime"


def _index_feedback_entries(text: str) -> tuple[list[tuple[str | None, str]], str, dict]:
    """Parse a loaded-memory index into (dated entries, status, tag census).

    An index of the `lloyd/MEMORY.md` kind carries one bullet per remembered thing,
    each led by `[feedback]`, `[project]` or `[reference]`. Only a `[feedback]`
    bullet is a correction: it is the tag the memory writer gives a ruling the
    operator issued, while the other two index working state and file locations.
    So an index whose every bullet is `[project]` yields NO entries and status
    `empty` — nothing the operator corrected — and an index with 12 `[feedback]`
    bullets among 87 tagged lines yields exactly 12 (#2789). A run that counted the
    other 75 would be reporting corrections that were never made, and the number
    would look like a busy fortnight.

    That rule is unchanged. What this adds is the OTHER number, because the ruling
    was being read as a fact about the file rather than a fact about the admitted
    class: measured 2026-11-28, the live index holds 101 dated tagged bullets — 10
    `[feedback]`, 89 `[project]`, 2 `[reference]` — and the pass published
    `entries: 10, newest_entry: 2026-11-10` with nothing naming the 91 it stepped
    over, so a fortnight of corrections written under `[project]` printed exactly
    like a fortnight in which the operator said nothing. The census is that count
    (`skipped`), the newest inline date among the counted bullets
    (`newest_skipped`), and the class that WAS admitted (`admitted_class`) so a
    reader of the record learns which tag the number is about without re-reading
    this function (#4681). Counted here, in the loop that does the stepping over, so
    the count and the skip can never disagree by being written in two places.

    A bullet is dated by its own inline `(YYYY-MM-DD)` stamp, which is the date the
    operator's ruling was made. A bullet carrying none returns `(None, prose)` and
    takes the caller's single documented fallback clock — the same leg
    `_file_fallback_date` gives a standing bullet — and never a date invented here.
    The skipped bullets' dates are handed to the caller in `dates`, which needs them
    for `skipped_newer`; the list is not published into the record.
    """
    entries: list[tuple[str | None, str]] = []
    skipped_dates: list[str] = []
    skipped_total = 0
    for line in text.splitlines():
        if not _INDEX_TAG_RE.match(line):
            continue
        m = _INDEX_FEEDBACK_LINE_RE.match(line)
        if not m:
            # `[project]` / `[reference]`: not a correction — and now a counted
            # non-correction, which is the whole of #4681.
            skipped_total += 1
            d = _INDEX_INLINE_DATE_RE.search(line)
            if d:
                skipped_dates.append(d.group(1))
            continue
        d = _INDEX_INLINE_DATE_RE.search(line)
        text_only = _INDEX_INLINE_DATE_RE.sub("", line, count=1)
        text_only = _BULLET_MARK_RE.sub("", text_only.strip()).strip()
        text_only = re.sub(r"^\[(?:feedback|project|reference)\]\s*", "", text_only,
                           flags=re.I)
        entries.append(((d.group(1) if d else None), text_only.strip()))
    skipped = {"admitted_class": _INDEX_ADMITTED_CLASS, "skipped": skipped_total,
               "newest_skipped": max(skipped_dates) if skipped_dates else None,
               "dates": skipped_dates}
    if not entries:
        # Tagged lines exist and none of them is a correction. That is `empty`
        # ("nothing to correct"), not `undated` and not `no_section`: the reader
        # parsed the file fine, it just holds no operator ruling. `empty` stays the
        # status — a new one would re-state the admission rule the ruling settled —
        # and `skipped` is what separates this `empty` (91 bullets, none admitted)
        # from the `empty` of a file with no tagged bullet in it (#4681).
        return [], "empty", skipped
    return entries, ("undated" if not any(d for d, _ in entries) else "entries"), skipped


def _corrections_entries(path: Path) -> tuple[list[tuple[str | None, str]], str, dict]:
    """Parse one corrections log into (dated entries, status, tag census).

    The third value is the tag census of #4681: for an index-shaped source, how many
    tagged bullets the parser passed over as non-corrections and the newest inline date
    among them, plus the class it DID admit; for any other shape, `_NO_SKIPPED_TAGS` —
    no tag on any line, so no class admitted and nothing stepped over. It is returned
    rather than recomputed by the caller because the count is a statement about what
    THIS loop skipped: a second pass over the same bytes would be an agreement between
    two implementations rather than one measurement.

    Three shapes, because the three live logs use three shapes:
      * `memory/corrections.md` — one heading per entry, `## 2026-05-08 14:37 PDT
        — Tool calls without ToolSearch schema loading`;
      * `lloyd/USER.md` `## corrections_log` — bullets, `- 2026-09-11: …`, with
        standing prose between them that is not an entry;
      * `lloyd/MEMORY.md` — a tagged index, `- [feedback] (2026-09-11) …`, where a
        `[feedback]` bullet is an entry and a `[project]` or `[reference]` line is
        not (#2789).
    A heading-only parser pointed at the second returns zero, and zero from an
    unparseable format is the exact failure this module is here to make visible.

    Shape, not path, picks the parser: a file that carries a `## corrections_log`
    section is read as a bullet log, a file whose bullets are led by a memory tag
    is read as an index, and everything else as dated headings. Keying on
    the filename is the mistake one reversion made — it parses whatever the file
    is called instead of what it contains.

    Status meanings, so a zero in the record can be read:
      `missing`     the file is not there
      `unreadable`  it is there and cannot be read
      `no_section`  a bullet log whose `## corrections_log` section is absent
      `undated`     entries are present and none carries a date
      `empty`       it parsed cleanly and holds no correction at all
    `empty` is what an index reports when every tagged bullet it holds is
    `[project]`/`[reference]` AND what a file with no tagged bullet reports, and the
    census is what tells those two apart from the record alone: 91 bullets stepped over
    versus 0 (#4681). The status vocabulary is #2789's and stays as it was.
    Window-filtering happens in the caller, which knows the window; this reports
    what the file *is*, not what the run chose to use.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return [], "missing", dict(_NO_SKIPPED_TAGS)
    except OSError as exc:
        logger.debug("corrections log %s unreadable: %s", path, exc)
        return [], "unreadable", dict(_NO_SKIPPED_TAGS)

    # Checked FIRST, ahead of the `## corrections_log` section scan, and that
    # ordering is the deliberate one: a tagged bullet is a correction only when the
    # tag says `[feedback]`, and no enclosing heading can promote a `[project]`
    # index line into something the operator corrected. The two logs that already
    # worked are unaffected either way — `memory/corrections.md` carries no
    # memory-tagged bullet at all, and `lloyd/USER.md`'s `corrections_log` bullets
    # carry no tag either (measured: 0 tagged bullets in it), so neither reaches
    # this leg and both keep the parser they always had.
    if _INDEX_TAG_RE.search(text):
        return _index_feedback_entries(text)

    start = None
    for m in _SECTION_HEAD_RE.finditer(text):
        if m.group(2).strip().strip(":").strip("`").lower() == CORRECTIONS_BULLETS_SECTION:
            start = m.end()
            break
    if start is not None:
        # Bullet log: entries are `- 2026-09-11: …` lines; anything else in the
        # section (the `## corrections_log` header's own standing prose) is not an
        # entry, and a run that counted those as corrections would be crediting
        # the operator with a mistake they never made.
        nxt = _SECTION_HEAD_RE.search(text, start)
        body = text[start:nxt.start()] if nxt else text[start:]
        entries, bullets = [], 0
        for line in body.splitlines():
            if not line.strip().startswith(("-", "*")):
                continue
            bullets += 1
            date, rest = _entry_date(line)
            entries.append((date, rest))
        if not bullets:
            return [], "empty", dict(_NO_SKIPPED_TAGS)
        return (entries,
                ("undated" if not any(d for d, _ in entries) else "entries"),
                dict(_NO_SKIPPED_TAGS))

    heads = list(_SECTION_HEAD_RE.finditer(text))
    entries = []
    for m in heads:
        date, rest = _entry_date(m.group(2))
        if date:
            entries.append((date, _TIME_IN_HEAD_RE.sub("", rest) or m.group(2)))
    if not entries:
        # A file carrying only its own `# Title` is an empty log; one with real
        # sections that name no date is a log the reader cannot parse. The two
        # look identical to a caller that only sees `[]`, and they mean "nothing
        # to correct" and "I could not read you" — which is the whole
        # distinction this reader exists to make.
        return [], ("empty" if len(heads) <= 1 else "undated"), dict(_NO_SKIPPED_TAGS)
    return entries, "entries", dict(_NO_SKIPPED_TAGS)


def read_correction_signals(limit: int = 25, window_days: int = CORRECTIONS_WINDOW_DAYS,
                            now: datetime.datetime | None = None) -> list[dict]:
    """Entities named in the operator's own corrections logs.

    This function **is** the corrections → fact quality route, and the only one
    that exists: `collect_signals` puts what it returns first in the signal
    union (a user saying "that was wrong" is a better reason to look than a file
    being new), `run_improvement` scans exactly those entities for superseded and
    out-ranked claims, and the `improve` tool defaults to
    `sources=("corrections", "drift")`. The prose here used to claim the
    opposite — that `memory/corrections.md` fed only the behaviour/prompt loops
    and that no path into fact quality existed — while this function underneath
    it was that path. Prose that denies its own call graph is how the channel
    stayed unnoticed while it spent two entity slots every night on headings
    last written 2026-05-08 (#802).

    Recency is what makes a correction evidence rather than history, so
    `window_days` bounds it: `CORRECTIONS_WINDOW_DAYS` by default, threaded
    through from `collect_signals(corrections_days=…)` and
    `run_improvement(corrections_days=…)`. An entry older than the window names
    no entity but is counted in `outside_window`. When that filter empties a log,
    `last_corrections_read()` reports `no_entries_in_window` with the log's newest
    entry date, so a stale log is never reported as a quiet week.

    **An entry with no date on its line is not thrown away** (#2198). Its prose is
    returned by `_entry_date`, and it is placed in or out of the window by ONE
    documented fallback date — `_file_fallback_date`: the log's own front-matter
    `updated:`, else its front-matter `timestamp:`, else the file's mtime, first
    leg that parses winning. It is admitted only when that date falls inside
    `window_days`; a fallback date outside the window admits nothing and the block
    still reports `in_window: 0`. It is never counted as a dated entry: the block's
    `undated` counts the lines that carried no date, `fallback_admitted` counts how
    many of those the fallback placed inside the window, and a source whose only
    in-window content arrived that way reports the status `fallback_admitted`
    rather than `entries_no_entity` or `signals` — so a standing correction whose
    log was rewritten tonight cannot be read back as a correction made today. Why
    a fallback exists at all: `lloyd/USER.md`'s `## corrections_log` is a standing
    prose surface, not a dated record — `lloyd/USER.md:74` says the section holds
    standing corrections and not a write-changelog, and its bullets arrive both from
    a hand edit and from the nightly reflection job — whereas a dated ruling the
    operator issues lands in `lloyd/MEMORY.md`'s `[feedback]` index now. The reader
    therefore cannot require those bullets to carry a date.
    `last_corrections_read()["undated_fallback"]` states the count, the date and
    which leg of the waterfall supplied it.

    Reads every path in `corrections_paths()` — the compiled-in
    `memory/corrections.md`, `lloyd/USER.md`'s `## corrections_log`, and since
    #2789 `lloyd/MEMORY.md`, whose dated `[feedback]` index bullets are where a
    ruling the operator issued is recorded now.

    #2789's owed pass ruled on 2026-10-18 that `lloyd/USER.md` stays a corrections
    source, so this states the settled decision instead of deferring it: dropping the
    file would buy a measured zero and remove the surface the inline
    correction-handling route can still write. Read that as what each shape costs: a
    dated bullet in its `## corrections_log` is admitted on its own date exactly like
    any other entry, and the file's two standing bullets carry no date of their own,
    so they reach the window only through the `_file_fallback_date` leg above — whose
    winning source for that file is its front-matter
    `timestamp: '2026-07-11T18:49:41'`, far outside `CORRECTIONS_WINDOW_DAYS`. USER.md
    contributing 0 signals is therefore the design, not a channel that broke; the
    live dated channel is `lloyd/MEMORY.md`. An entry is credited to an entity only
    when a token in it is a registered entity name; dates and prose are stripped
    first, so "TTS service status" yields `TTS` and nothing else does.

    The `[]` case is where the honesty lives — see `last_corrections_read()`.
    """
    known = _known_entities()
    now = now or datetime.datetime.now(datetime.timezone.utc)
    read: dict[str, dict] = {}
    out: list[dict] = []
    seen: set[str] = set()
    for path in corrections_paths():
        entries, status, skipped = _corrections_entries(Path(path))
        in_window = 0
        outside = 0
        undated = 0
        # Entries placed inside the window on the LOG's clock rather than their
        # own (#2198). Counted separately for the same reason a witness statement
        # is weighted by who dated it.
        fallback_admitted = 0
        # Newest parseable entry date, window included. The stale marker is
        # "stale since <this date>", which cannot be recovered from a count:
        # `outside_window: 10` says nothing about when the log went quiet, and
        # the date is the part an operator can act on. Deliberately NOT fed by the
        # fallback date: that is a file's last-changed stamp, and publishing it
        # here would make "the operator stopped correcting things on X" out of a
        # timestamp no operator wrote.
        newest: str | None = None
        # One clock per file, read once, only if that file actually has an undated
        # entry to place. `origin` says which leg of the waterfall answered.
        fallback_date: str | None = None
        fallback_origin: str | None = None
        fallback_read = False
        for date, text in entries:
            via_fallback = False
            if date is None:
                undated += 1
                if not fallback_read:
                    fallback_date, fallback_origin = _file_fallback_date(Path(path))
                    fallback_read = True
                if fallback_date is None:
                    continue          # no clock at all: the entry stays `undated`
                when = datetime.datetime.fromisoformat(fallback_date).replace(
                    tzinfo=datetime.timezone.utc)
                via_fallback = True
            else:
                try:
                    when = datetime.datetime.fromisoformat(date).replace(
                        tzinfo=datetime.timezone.utc)
                except ValueError:
                    undated += 1
                    continue
                if newest is None or date > newest:  # ISO dates sort as strings
                    newest = date
            if abs((now - when).days) > window_days:
                outside += 1
                continue
            in_window += 1
            if via_fallback:
                fallback_admitted += 1
            if not known or len(out) >= limit:
                continue
            head = _DATE_IN_HEAD_RE.sub(" ", text)
            for token in _TOKEN_RE.findall(head):
                canonical = known.get(token.lower())
                if not canonical or canonical in seen:
                    continue
                seen.add(canonical)
                # One 200-character budget, shared: the provenance prefix spends
                # ~60 of it for a fallback-placed entry, so the standing prose it
                # carries is shorter than a dated entry's would be. That is the
                # deliberate trade — an admission whose clock is unknown is worth
                # less than the sentence, and a signal that silently lost its
                # prefix would read as a dated correction, which is the failure
                # #2198 is about. The budget is asserted in
                # tests/test_memory_improvement.py so the trade stays a choice.
                _prefix = (f"[standing correction; placed by {fallback_origin} "
                           f"date {fallback_date}] " if via_fallback else f"{date} ")
                out.append({"entity": canonical, "source": "corrections",
                            "evidence": (_prefix + text).strip()[:200],
                            "corrections_path": str(path),
                            # Provenance of the date that placed this entry, so
                            # the owed ruling on whether standing corrections ever
                            # yield a *useful* signal can be made from the records
                            # rather than by re-reading the logs: "entry" is a date
                            # the operator wrote, anything else is `_file_fallback_date`.
                            "entry_date_origin": (fallback_origin if via_fallback
                                                  else "entry")})
                break
        signals_here = sum(1 for s in out if s.get("corrections_path") == str(path))
        # Status, in the order that decides it. An undated log with no clock at all
        # stays `undated`, because the honest reason for its zero is that nothing
        # could be placed; once a clock exists, an empty window is the log's
        # staleness rather than the reader's blindness, and the block's
        # `fallback_date` names the date that decided it. A log whose only
        # in-window content came in on the file's clock gets its own status rather
        # than the dated one, so a fallback is never read back as a correction the
        # operator dated (#2198).
        if status == "entries" and not in_window:
            status = "no_entries_in_window"      # the log is fine; the window is not
        elif status == "undated" and fallback_date and not in_window:
            status = "no_entries_in_window"      # placed by the file's clock: outside
        elif fallback_admitted and in_window == fallback_admitted:
            status = "fallback_admitted"         # nothing dated got in; the clock did
        elif status == "entries" and not signals_here:
            status = "entries_no_entity"          # in-window entries name no entity
        # The tag census (#4681). `skipped_newer` is derived here and nowhere else
        # because the newest ADMITTED date, which is what "newer" is measured against,
        # only exists after the window pass above; the parser supplied the dates and
        # nothing else does. A source that admitted no dated bullet reports None: with
        # no admitted date there is nothing for a skipped bullet to be newer than, and
        # a 0 there would read as "nothing new arrived" rather than "cannot be said".
        skipped_dates = skipped.pop("dates", None)
        read[str(path)] = {"status": status, "entries": len(entries),
                           "in_window": in_window, "outside_window": outside,
                           "undated": undated, "signals": signals_here,
                           "newest_entry": newest,
                           **skipped,
                           "skipped_newer": (
                               sum(1 for d in skipped_dates if newest and d > newest)
                               if (skipped_dates and newest) else None),
                           # The clock that placed this log's undated entries, and
                           # how many of them it placed. `None` here means either
                           # there were none to place or none could be placed —
                           # `undated` and `fallback_admitted` tell those apart.
                           "fallback_date": fallback_date,
                           "fallback_origin": fallback_origin,
                           "fallback_admitted": fallback_admitted}
    global _LAST_CORRECTIONS_READ
    if not known and not out:
        # No registry means every token is a guess. Say the store is why the read
        # produced nothing, rather than reporting a log that is fine as empty.
        for info in read.values():
            if info["status"] in ("entries", "entries_no_entity", "empty",
                                  "no_entries_in_window", "fallback_admitted"):
                info["status"] = "registry_unreadable"
                info["why"] = "entity registry unreadable; no token can be resolved"
    # The one sentence that says what the undated entries were done with (#2198).
    # Built whenever ANY entry lacked a date, and populated on the zero-signal read
    # the item found silent: with only `signals: 0` a caller cannot tell "the
    # operator made no corrections" from "the corrections have no dates and the
    # clock I used to place them is the log's own, from the front matter / from the
    # file's mtime". The named date and origin are the whole product here — a
    # fallback the reader cannot see is the silent admission this item warned about.
    undated_all = sum(i["undated"] for i in read.values())
    admitted = sum(i["fallback_admitted"] for i in read.values())
    undated_fallback = dict(_UNDATED_FALLBACK_NONE)
    if undated_all:
        placed = [i for i in read.values() if i["undated"] and i["fallback_date"]]
        newest_fallback = max(placed, key=lambda i: i["fallback_date"]) if placed else None
        date = newest_fallback["fallback_date"] if newest_fallback else None
        origin = newest_fallback["fallback_origin"] if newest_fallback else None
        where = ({"front_matter:updated": "front matter (`updated:`)",
                  "front_matter:timestamp": "front matter (`timestamp:`)",
                  "mtime": "the file's mtime"}.get(origin) if origin else None)
        undated_fallback = {
            "undated": undated_all, "admitted": admitted,
            "date": date, "origin": origin,
            "summary": (
                f"{undated_all} undated {'entry' if undated_all == 1 else 'entries'}; "
                + (f"fallback date {date} from {where}; {admitted} admitted inside the "
                   f"{window_days}-day window" if date else
                   "no fallback date available (no front-matter date, no readable "
                   "mtime); 0 admitted")
                + f"; {undated_all - admitted} not placed"),
        }
    # The stale marker is computed after the registry fix-up above: a pass that
    # could not resolve any entity name did not establish that the log is stale,
    # it established that it could not read, and reporting a date in the same
    # breath would dress the second failure up as the first.
    stale_dates = [info["newest_entry"] for info in read.values()
                   if info["status"] == "no_entries_in_window" and info["newest_entry"]]
    _LAST_CORRECTIONS_READ = {"sources": read,
                              "paths_yielding_signals": sorted(
                                  {s["corrections_path"] for s in out}),
                              "status": _roll_up(read, bool(out), known),
                              # The window THIS read used, so a run that threaded
                              # its own still reports the one that filtered.
                              "window_days": window_days,
                              # Newest entry in a log whose every entry fell
                              # outside the window, else None. This is the half
                              # that makes "0 corrections" and "the log has been
                              # stale since 2026-05-08" different records.
                              "stale_since": max(stale_dates) if stale_dates else None,
                              "newest_entry": max(
                                  (i["newest_entry"] for i in read.values()
                                   if i["newest_entry"]), default=None),
                              # Names the undated count, the fallback date and where
                              # that date came from, on any read that saw an undated
                              # entry — the report a zero-signal night has to carry
                              # for the silence to be legible (#2198).
                              "undated_fallback": undated_fallback}
    return out


def _roll_up(read: dict[str, dict], got_signals: bool, known: dict) -> str:
    """One status for the whole read: signals beat everything, else the worst file."""
    if got_signals:
        return "signals"
    if not known:
        return "registry_unreadable"
    worst = "empty"
    for info in read.values():
        st = info.get("status", "missing")
        if st in CORRECTIONS_STATUSES and \
                CORRECTIONS_STATUSES.index(st) > CORRECTIONS_STATUSES.index(worst):
            worst = st
    return worst


def last_corrections_read() -> dict:
    """What the most recent `read_correction_signals()` call actually saw.

    `{status, sources: {path: {status, entries, in_window, outside_window,
    undated, signals, newest_entry, fallback_date, fallback_origin,
    fallback_admitted, admitted_class, skipped, newest_skipped, skipped_newer}},
    paths_yielding_signals, window_days, stale_since, newest_entry,
    undated_fallback}`. Per source, `fallback_date`/`fallback_origin`
    are the one clock that placed that log's undated entries and where it came from
    (`front_matter:updated`, `front_matter:timestamp` or `mtime` — see
    `_file_fallback_date`), and `fallback_admitted` is how many of them it placed
    inside the window; all three are `None`/0 when the log had no undated entry.
    Read-level, `undated_fallback` is `{undated, admitted, date, origin, summary}`,
    populated whenever any entry lacked a date, so a zero-signal night states the
    count, the date and its provenance instead of printing a bare 0 (#2198).
    The run record stores `corrections_path` from
    `paths_yielding_signals`, `corrections_window_days` from `window_days`, and
    `corrections_stale_since` from `stale_since`, so a zero in the record can be
    told apart from an unread file and from a dead log — the distinction the
    compiled-in constant destroyed by naming itself whether or not it had been
    read. `stale_since` is the newest entry of a log whose every entry fell
    outside the window, which is what makes "no corrections tonight" and "the
    corrections log last heard from the operator on 2026-05-08" two records.

    Every per-source block also carries the tag census of #4681, because `entries`
    alone states a fact about the ADMITTED class as though it were a fact about the
    file: `admitted_class` (the one tag an index takes — `feedback`; `None` for a shape
    with no tags at all), `skipped` (tagged bullets parsed and passed over as
    non-corrections — 91 on the live `lloyd/MEMORY.md`, which holds 10 admitted bullets
    among 101 tagged ones), `newest_skipped` (the newest inline date among those,
    2026-11-27 measured against the 2026-11-10 `newest_entry` in the same block) and
    `skipped_newer` (how many of them post-date that `newest_entry` — 12 measured — or
    `None` when the source admitted no dated entry, since then there is no earlier date
    for a skipped bullet to be newer than). These four report and none of them admits:
    the admission rule is #2789's, untouched, and an index whose bullets are all
    `[project]`/`[reference]` still yields 0 entries and 0 signals here. What the count
    buys is the one distinction the statuses cannot make — this source's `empty` ("91
    tagged bullets, none of them a correction") versus another source's `empty` ("no
    tagged bullet in the file") — which is what the item means by a channel that reads
    stale for a labelling reason and is reported as a quiet fortnight.

    Before any read has happened it reports `not_read`: a pass that consulted no
    log has to be able to say so, and it must not inherit the shape of a pass
    that read one and found nothing.
    """
    return dict(_LAST_CORRECTIONS_READ) if _LAST_CORRECTIONS_READ else dict(_NOT_READ)


def _newest_fact_created(entity_dir: Path) -> datetime.datetime | None:
    """The newest per-fact `created_at` in one entity dir's fact files, or None.

    Front matter only: the body is rendered prose and names no timestamps, but
    a stray `created_at:` line in it must not become evidence either.
    """
    newest: datetime.datetime | None = None
    for path in entity_dir.glob("*.md"):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not text.startswith("---"):
            continue
        end = text.find("\n---", 3)
        front = text[3:end] if end != -1 else text[3:]
        for m in _CREATED_AT_RE.finditer(front):
            when = _iso(m.group(1))
            if when is not None and (newest is None or when > newest):
                newest = when
    return newest


def _drift_scan(days: int = DRIFT_WINDOW_DAYS,
                now: datetime.datetime | None = None) -> tuple[list[dict], dict]:
    """(`_drift_candidates`, census of the tree it was selected from).

    The census is `{corpus, undated, newest_fact, pool, fraction, status,
    window_days}`: `corpus` is every entity dir walked, `undated` those whose
    fact rows carry no parseable `created_at` (never candidates — a row that
    cannot say when it was written cannot say it is recent), `newest_fact` the
    newest `created_at` anywhere in the tree, and `status` one of

      slice         the pool is a strict, discriminating subset of the corpus
      sweep         pool >= DRIFT_SWEEP_FRACTION of the corpus: a rebuild
                    re-stamped the tree, so the window selects everything
      stale         nothing was created inside the window — `newest_fact` says
                    since when (the drift twin of `corrections_stale_since`)
      empty_corpus  no entity dirs at all
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(days=days)
    census = {"corpus": 0, "undated": 0, "newest_fact": None, "pool": 0,
              "fraction": None, "status": "empty_corpus", "window_days": days}
    try:
        entries = list(FACTS_ROOT.iterdir())
    except OSError:
        return [], census
    newest_all: datetime.datetime | None = None
    ranked: list[tuple[datetime.datetime, str]] = []
    for child in entries:
        try:
            if not child.is_dir() or child.name.startswith((".", "_")):
                continue
        except OSError:
            continue
        census["corpus"] += 1
        newest = _newest_fact_created(child)
        if newest is None:
            census["undated"] += 1
            continue
        if newest_all is None or newest > newest_all:
            newest_all = newest
        if newest < cutoff:
            continue
        ranked.append((newest, child.name))
    ranked.sort(key=lambda pair: (-pair[0].timestamp(), pair[1]))
    census["pool"] = len(ranked)
    census["newest_fact"] = newest_all.isoformat() if newest_all else None
    if census["corpus"]:
        census["fraction"] = round(len(ranked) / census["corpus"], 4)
        census["status"] = ("stale" if not ranked else
                            "sweep" if len(ranked) >= DRIFT_SWEEP_FRACTION * census["corpus"]
                            else "slice")
    candidates = [{"entity": name, "source": "drift",
                   "evidence": ("fact created "
                                f"{newest.astimezone(datetime.timezone.utc):%Y-%m-%d %H:%M}Z")}
                  for newest, name in ranked]
    return candidates, census


def _drift_candidates(days: int = DRIFT_WINDOW_DAYS) -> list[dict]:
    """Every entity with a fact row created inside `days`, newest first.

    This is the whole ranked candidate pool, untruncated, and it exists as a
    function of its own so a run can name the denominator it selected from:
    `read_drift_signals` returns a `limit`-sized prefix of this list, and
    #699's complaint was that nothing in the record said what the prefix was a
    prefix *of*. `_drift_scan` returns the same list with the census that says
    what the pool is a share of.

    Per-fact `created_at`, not file or directory mtimes (#1461). The nightly
    rebuild rewrites the whole fact tree, so every file's mtime sat inside a
    3-day window by construction: on 2026-09-25 11,806 of 11,807 entity dirs
    were "drift", the pool was the corpus, and the 40 scanned were whichever
    dirs the rebuild wrote last. A row's `created_at` moves only when a writer
    adds that row. A full re-extraction still re-stamps every row — then the
    pool really is the corpus, and the census names it a `sweep` rather than
    letting it pass as a selection. The walk reads the fact files' front
    matter by regex, not the store's `facts_idx`, so the signal follows
    `FACTS_ROOT` wherever a test or a rebuild points it and needs no store.

    Order is newest `created_at` first, ties broken by name so the ranking is
    reproducible across runs. Sorting by name and truncating — which is what
    this did until #699 — made the nightly `--limit 40` the ASCII-earliest 40 of
    the drifted pool (1,594 entities measured 2026-09-15), the same 40 on three
    consecutive nights (records 20260912-210116, 20260913-210013 and
    20260914-210026 are set-identical), and that drift slice shared 0 of 38
    entities with the 38 most-recently-written ones.
    """
    return _drift_scan(days)[0]


def read_drift_signals(days: int = DRIFT_WINDOW_DAYS, limit: int = 50) -> list[dict]:
    """The `limit` entities whose newest fact row was created most recently.

    This is the only automatic quality signal the store itself emits: a fact
    written this week is a claim about a world that has moved since. It is not
    a verdict either — it selects *where to look*, and the contradiction
    pairing plus the `created_at` ordering decides whether anything is stale.

    Ranked newest-first because the point of the signal is recency: the
    entities a writer touched today are the ones whose newest claim is most
    likely already stale, and an alphabetical slice could not see them (see
    `_drift_candidates`). Callers that report coverage need the size of the
    pool this slice came from: use `_drift_candidates(days)` for that, or read
    `drift_candidates_total` off a run record.
    """
    return _drift_candidates(days)[:limit]


def _collect_signals(sources=("corrections", "drift"), days: int = DRIFT_WINDOW_DAYS,
                     limit: int = 40,
                     corrections_days: int = CORRECTIONS_WINDOW_DAYS,
                     ) -> tuple[list[dict], dict]:
    """`collect_signals` plus what it selected from.

    The tally is read off the same tree walk that produced the slice, so the
    denominator cannot disagree with the entities the run actually scanned.
    `drift_candidates_total` is None when drift was not consulted at all — a
    run over `--sources corrections` did not measure a drift population, and 0
    would be a number it never measured.

    `days` windows drift and `corrections_days` windows corrections. They were
    once one argument threaded to the drift branch alone, which is why a
    five-month-old correction outranked every fresh write: the corrections
    branch received no window at all (#802).
    """
    wanted = set(sources)
    out: list[dict] = []
    seen: set[str] = set()
    drift_candidates_total: int | None = None
    census: dict | None = None
    if "corrections" in wanted:
        out.extend(read_correction_signals(limit=limit, window_days=corrections_days))
    if "drift" in wanted:
        candidates, census = _drift_scan(days)
        drift_candidates_total = len(candidates)
        out.extend(candidates[:limit])
    deduped = []
    for sig in out:
        if sig["entity"] in seen:
            continue
        seen.add(sig["entity"])
        deduped.append(sig)
        if len(deduped) >= limit:
            break
    return deduped, {"drift_candidates_total": drift_candidates_total,
                     **_drift_tally(census)}


def _drift_tally(census: dict | None) -> dict:
    """The drift census as run-record keys; every value None when drift was not
    consulted, because a run that walked no tree measured no corpus (#1461)."""
    census = census or {}
    return {"drift_corpus_total": census.get("corpus"),
            "drift_pool_fraction": census.get("fraction"),
            "drift_status": census.get("status"),
            "drift_newest_fact": census.get("newest_fact"),
            "drift_undated_dirs": census.get("undated"),
            "drift_window_days": census.get("window_days")}


def collect_signals(sources=("corrections", "drift"), days: int = DRIFT_WINDOW_DAYS,
                    limit: int = 40,
                    corrections_days: int = CORRECTIONS_WINDOW_DAYS) -> list[dict]:
    """Union of the enabled sources, deduped by entity, corrections first.

    Corrections outrank drift because a user saying "that was wrong" is a
    better reason to look than a file being new — and drift is ranked
    newest-write-first within its own block (see `read_drift_signals`).

    Two windows, one per source: `days` bounds drift writes and
    `corrections_days` bounds correction entries (default
    `CORRECTIONS_WINDOW_DAYS`) and is passed to `read_correction_signals`, which
    is the only thing that decides whether an old log contributes entities.
    """
    return _collect_signals(sources=sources, days=days, limit=limit,
                            corrections_days=corrections_days)[0]


# ── the plan ─────────────────────────────────────────────────────────────────

def _normalise(text: str) -> str:
    """Whitespace/case/punctuation-collapsed fact text, for uniqueness counts."""
    return " ".join(str(text or "").lower().split())


def _iso(value) -> datetime.datetime | None:
    """Parse a fact timestamp. Values arrive as ISO strings or dates, and the
    tree holds both naive and offset-bearing stamps."""
    if not value:
        return None
    if isinstance(value, datetime.datetime):
        return value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)
    try:
        parsed = datetime.datetime.fromisoformat(str(value).strip().rstrip("Z") + (
            "+00:00" if str(value).strip().endswith("Z") else ""))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)


def _has_attribution(fact: dict) -> bool:
    """Whether one facts-view row can say where it came from.

    Read with `.get()` and nothing else. `_read_facts_cached` returns the parsed
    YAML entries verbatim, so a fact whose file never carried `created_at` or
    `source_doc` is a dict with NO such key rather than one carrying `None`: the
    2026-09-21 `pass@k` winner row (#1348) came back with keys `['category',
    'confidence', 'entity', 'event_date', 'fact', 'id', 'provenance',
    'source_file']` while its loser's carried both. `fact["created_at"]` raises
    `KeyError` on the winner — the one row this guard exists to catch — and
    `provenance` is no substitute for the field: both rows read `'EXTRACTED'`,
    which is why the guard tests attribution and not provenance.
    """
    return bool(fact.get("source_doc")) or bool(fact.get("created_at"))


def _unattributed_winner(winner: dict, loser: dict) -> bool:
    """True when the higher-confidence row carries no evidence the lower one does.

    Asymmetric on purpose, because the unattributed side is the majority class:
    measured through `app.kg_store` on 2026-09-21, 204,706 of 321,252 active
    rows carry neither `source_doc` nor `created_at`, and 162,175 of those sit at
    confidence >= 0.95. A rule barring an unattributed row from winning at all
    would suppress most of the actions this loop can take — the pass would report
    every entity and plan nothing, which reads as a healthy night. Two rows
    nobody can source are still decided on confidence, the only signal left to
    decide on. What is refused here is the one-sided contest: a bare `1.0` with
    no date and no source document demoting a claim that can name either.
    """
    return not _has_attribution(winner) and _has_attribution(loser)


def _shared_lineage(f1: dict, f2: dict) -> str | None:
    """Which field names ONE origin for both rows of a pair, or None.

    The question `_has_attribution` never asked (#1941). That predicate is about
    whether a row can say where it came from; this one is about whether the two
    rows came from *different* places. A pair sourced to the same document on
    both sides is that document said twice, and one document is one reason — it
    cannot be the independent second reason this pass's whole thesis requires
    ("every action here therefore needs an independent reason *on top of* the
    detector's pairing", module docstring). Confidence is what makes the pair
    look decidable: the witness on the live tree is entity `LLM Inference`, two
    rows both sourced to
    `projects/lloyd/channel-eval/ai-engineer.md`, at 0.95 against 0.85 — a gap
    of exactly `MIN_CONFIDENCE_GAP`, cleared only because `_GAP_TOLERANCE` makes
    the floor `>=`.

    Returns the field name that agreed, not just a bool, so a reader of the pair
    can tell a shared document from a shared content hash. Compares stripped
    strings and refuses to call two empty values shared: `source_doc: None` on
    both sides says nothing about where either came from, which is the #1348
    shape and is already refused on its own grounds — treating "neither knows"
    as "same source" would silently swallow the unattributed-winner guard and
    every row written without attribution.
    """
    for field in _LINEAGE_FIELDS:
        v1, v2 = str(f1.get(field) or "").strip(), str(f2.get(field) or "").strip()
        if v1 and v2 and v1 == v2:
            return field
    return None


def _loser_by_age(f1: dict, f2: dict) -> tuple[dict, dict, str] | None:
    """Return (loser, winner, reason) when write order is evidence."""
    t1, t2 = _iso(f1.get("created_at")), _iso(f2.get("created_at"))
    if not t1 or not t2:
        return None
    gap = abs((t2 - t1).total_seconds()) / 86400
    if gap < MIN_STALE_GAP_DAYS:
        return None
    loser, winner = (f1, f2) if t1 < t2 else (f2, f1)
    return loser, winner, (
        f"contradiction detector paired it with {winner.get('fact', '')[:70]!r}, "
        f"written {gap:.1f} days later; created_at order makes the older claim the superseded one")


def _predicate_tokens(text: str) -> set[str]:
    """The identifier-shaped tokens one fact's own wording names (#2078).

    Lowercased, because the same flag reaches a fact as `/RTX/DLDenoiser/…` in
    one note and `responsiveDenoising` in another, and the basis has to survive
    the casing. URLs go first: two facts citing one page share
    `github.com/isaac-sim/…`, which is a shared source, not a shared predicate.

    A match that STOPS inside a longer identifier is not a token (#2199).
    Hyphens are not joiners on purpose, but that also cuts `anthropic.claude-code`
    at its hyphen and hands back `anthropic.claude` — a FRAGMENT of one
    identifier, which names no predicate. On the live corpus the fragment named
    everything: it is a prefix of the extension id the pair's entity is written
    by, so any two facts about that extension co-named it and cleared #2078's bar
    for free. The character the match ends on tells a fragment from a token —
    prose (a space, a comma, a sentence period, a backtick) follows a token, and
    the hyphen it was cut at follows a fragment.
    """
    stripped = _URL_RE.sub(" ", text or "")
    out: set[str] = set()
    for m in _PREDICATE_TOKEN_RE.finditer(stripped):
        tok = m.group(0)
        if len(tok) < _MIN_PREDICATE_TOKEN_LEN:
            continue
        if m.end() < len(stripped) and stripped[m.end()] == "-":
            continue                        # truncated mid-identifier (#2199)
        out.add(tok.lower())
    return out


def _name_form(name: str) -> str:
    """A name reduced to the characters a token can carry: `[a-z0-9]` only.

    `anthropic.claude` vs `anthropic.claude-code` vs `Claude Code` differ only in
    punctuation and case, and a prefix test on the raw strings would compare
    spellings that are the same name.
    """
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def _store_alias_surfaces(entity: str) -> list[str]:
    """Every alias surface the store routes to `entity`; [] when there is no store.

    The alias table is what says `claude.code` and `anthropic.claude-code` are one
    entity written two ways, so it is the only place "a known alias for it" has a
    definition. `StoreUnavailable` is a real state on this box (#1236), and the
    answer there is no aliases rather than a crash: the guard loses its alias half
    and keeps the half it can read off the entity name it was handed.
    """
    try:
        return [r["surface"] for r in _store().aliases.for_canonical(entity)]
    except (_StoreUnavailable, OSError, sqlite3.Error):
        return []


def _entity_name_forms(entity: str | None,
                       aliases: Iterable[str] = ()) -> set[str]:
    """Every spelling of the pair's OWN subject, as `_name_form`s.

    Three sources: the entity name the caller is holding, the aliases the caller
    supplies, and every alias surface the store routes to that entity. The entity
    itself is in here because it is the case that matters: #2078's bar asks
    whether the two rows name one thing PREDICATED of a subject, and a token that
    IS the subject answers a different question — a fact in an entity's own file
    naming that entity's identifier is what every pair in that file does.
    """
    forms: set[str] = set()
    for name in (entity, *aliases):
        form = _name_form(name or "")
        if form:
            forms.add(form)
    if entity:
        for surface in _store_alias_surfaces(entity):
            form = _name_form(surface)
            if form:
                forms.add(form)
    return forms


def _names_the_entity(token: str, forms: set[str]) -> bool:
    """True when `token` is the pair's subject, not something predicated of it.

    Prefix, not equality, because the whole defect is a truncated name: a guard
    matching only the WHOLE alias would still let `anthropic.claude` through as a
    prefix of `anthropic.claude-code`. What it deliberately does not match is a
    token LONGER than the name — under an entity named `sim.has_gui`,
    `sim.has_gui.enabled` is a field of the subject, which is exactly the
    predicate the bar is asking for.
    """
    if not forms:
        return False
    form = _name_form(token)
    return bool(form) and any(form == f or f.startswith(form) for f in forms)


def _asserted_predicate_values(text: str, token: str) -> set[str]:
    """The value words this text asserts beside `token`, one per occurrence.

    Forward-only from each occurrence, and the FIRST value word in that window
    is the one attributed to the token. Forward because a flag value follows its
    name in every witness in this file (`<token> is true`, `<token> re-read as
    true`, `<token> is disabled`), and first-wins because the next value word
    along the sentence can belong to a different subject: the live loser's
    `false` sits in `ms-python.python (pinned false)`, three clauses after its
    own `metadata.pinned is true`, and a backward or last-wins read would have
    paired those two subjects.

    An occurrence with no value word in its window contributes nothing, so a
    token that is NAMED but not VALUED (`metadata.pinned says …`, a bare
    citation of the field) yields the empty set — which the caller reads as "no
    value asserted" and treats as no evidence either way, exactly the #2078
    state. Two occurrences asserting two different values yield both, and a
    multi-valued side can never equal the other side, so a text that hedges
    toward disagreement is never called an agreement.
    """
    src = text or ""
    if not token:
        return set()
    rx = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])", re.I)
    out: set[str] = set()
    for m in rx.finditer(src):
        found = _PREDICATE_VALUE_RE.search(src, m.end(), m.end() + _PREDICATE_VALUE_WINDOW)
        if found:
            out.add(found.group(1).lower())
    return out


class _PredicateBasis(NamedTuple):
    """What a pair's shared tokens amount to (#2310, widened by #2366).

    `witness` is #2078's basis string: the co-named tokens still standing as a
    basis, or None. `agreement` is what this function withheld as a
    re-measurement, as `(token, value)` pairs in the sorted order the witness
    would have used. `unvalued` is #2366's addition: the co-named tokens with no
    value to compare at all, as `(token, who)` pairs where `who` is `"neither"`
    when both texts name the token without asserting a value of it and `"one"`
    when exactly one side asserts one.

    The three are independent, not complements: a pair can share one flag whose
    values differ, another whose values match and a file both rows merely
    mention, and then it is admitted on the first while the other two are named
    anyway, because the reviewer reading the record is entitled to know which of
    the co-named tokens the guard looked at and what it found.
    """
    witness: str | None
    agreement: tuple[tuple[str, str], ...] = ()
    unvalued: tuple[tuple[str, str], ...] = ()


def _compare_predicates(t1: str, t2: str, entity: str | None = None,
                        aliases: Iterable[str] = ()) -> _PredicateBasis:
    """The pair's shared tokens, split into basis, agreement and valueless.

    Three exclusions decide what a co-named token is worth. #2078 asked whether
    the two texts name ONE identifier-shaped thing, which is a property of the
    pair and not of either side's wording — the live false witness contains its
    own "flipped … from false to true" and would have authorised its own expiry
    under a one-sided test. #2199 removed the token that is the pair's own
    SUBJECT (`_names_the_entity`), since an entity-scoped scan co-naming the
    entity proves nothing. #2310 added the third exclusion, which asks what the
    two texts SAY ABOUT the token, and #2366 widened that one from the case it
    happened to name to the whole property it was reaching for.

    The rule is now a single condition: a token counts as the basis only when
    BOTH sides yield a non-empty value set and those sets DIFFER. Everything else
    is reported and nothing is planned.

    Identical values on both sides (`pinned is true` against `pinned re-read as
    true`) are one claim written twice, so the age basis under them is the pair's
    clock and not a correction; those go in `agreement`. A value on one side
    only, or on neither side, is the absence of a comparison rather than a
    difference — `upda-015` and `upda-024` both mention `extensions.json` and
    neither values it, and once #2310 dropped the token they did agree on, that
    file name was the sole surviving witness expiring a behavioural finding.
    Those two shapes go in `unvalued`. #2310's own docstring argued the
    one-sided case should stay admitted because "the older row said nothing
    checkable" is no reason to expire it either; on the live corpus it expired it
    anyway, one shape over. The guard's cost when it is unsure is a reported
    flag, and the cost when it is wrong in the other direction is a deleted fact,
    so both absences now fall on the reporting side of that asymmetry.
    """
    shared = _predicate_tokens(t1) & _predicate_tokens(t2)
    forms = _entity_name_forms(entity, aliases)
    shared = {t for t in shared if not _names_the_entity(t, forms)}
    admitted: set[str] = set()
    agreed: list[tuple[str, str]] = []
    unvalued: list[tuple[str, str]] = []
    for token in sorted(shared):
        v1 = _asserted_predicate_values(t1, token)
        v2 = _asserted_predicate_values(t2, token)
        if not (v1 and v2):
            unvalued.append((token, "neither" if not v1 and not v2 else "one"))
        elif v1 == v2:
            agreed.append((token, ", ".join(sorted(v1))))
        else:
            admitted.add(token)
    return _PredicateBasis(", ".join(sorted(admitted)) if admitted else None,
                           tuple(agreed), tuple(unvalued))


def _agreement_phrase(agreement: tuple[tuple[str, str], ...]) -> str:
    """Why a co-named pair was withheld, naming the token and the one value.

    The sentence this replaces — "neither fact names an identifier-shaped
    predicate token the other also names" — is FALSE for a pair withheld on
    agreement, and it was the only `basis` a flag could carry. A record that
    publishes the wrong reason for its own refusal cannot be reviewed against
    the pair: the reader checks the texts, finds `metadata.pinned` in both, and
    has to conclude the tool is lying about its own guard. So the withheld case
    says what was withheld on, and the old sentence stays for the pairs it is
    actually true of (#2310 clause 4).
    """
    quoted = ", ".join(f"`{token}` ({value})" for token, value in agreement)
    pronoun = "it" if len(agreement) == 1 else "them"
    return (f"both facts name {quoted} and assert the same value of {pronoun}, "
            f"so the co-naming is one claim measured twice, not a correction")


def _unvalued_phrase(unvalued: tuple[tuple[str, str], ...]) -> str:
    """Why a co-named pair was withheld on tokens that carry no value (#2366).

    This is NOT `_agreement_phrase` reused: that sentence asserts a shared value
    was measured twice, and the pair that motivated #2366 has no value on either
    side of the token it co-names. Publishing it there would move the false
    reason #2310 clause 4 exists to stop one case along — the reader checks the
    two texts, finds no value at all beside `extensions.json`, and concludes the
    tool is lying about its own guard again. So the sentence says which side
    asserted nothing: `neither` for a token both rows merely mention, `one` for a
    token valued on one side and named without a value on the other.
    """
    neither = [t for t, who in unvalued if who == "neither"]
    one = [t for t, who in unvalued if who == "one"]
    clauses: list[str] = []
    if neither:
        pronoun = "it" if len(neither) == 1 else "them"
        clauses.append("both facts name "
                       + ", ".join(f"`{t}`" for t in neither)
                       + f" but neither asserts a value of {pronoun}")
    if one:
        pronoun = "it" if len(one) == 1 else "them"
        clauses.append("only one fact asserts a value of "
                       + ", ".join(f"`{t}`" for t in one))
    return (", and ".join(clauses)
            + ", so the co-naming is a shared name with no assertion behind it, "
              "not a correction")


def _withheld_clauses(basis: _PredicateBasis) -> tuple[str, ...]:
    """Every truthful sentence about a declined pair's co-named tokens (#2366).

    Both seams read the refusal through here, because both used to pick one
    sentence out of an `if` and could therefore publish a claim the pair does not
    support: a pair with one agreed token AND one valueless token is neither the
    agreement case nor the no-shared-token case, and the flag that reported only
    one of them was half a reason. Empty means there is nothing co-named to talk
    about, which is the one state #2078's original sentence is true of; the two
    callers keep their own wording for it, since the planner's sentence is
    byte-pinned by #2078's fixtures and the writer's is a different string.
    """
    clauses: list[str] = []
    if basis.agreement:
        clauses.append(_agreement_phrase(basis.agreement))
    if basis.unvalued:
        clauses.append(_unvalued_phrase(basis.unvalued))
    return tuple(clauses)


def _shared_predicate_reason(shared: str) -> str:
    """The witness half of an admitted action's `reason`, plural-safe.

    Single token: byte-identical to the sentence #2078 shipped. Several: every
    one is named, because the point of #2199's change is that the reviewer sees
    the whole shared set, not one member of it.
    """
    tokens = shared.split(", ")
    if len(tokens) == 1:
        return f"both facts name `{tokens[0]}`, so the later write is about that predicate"
    quoted = ", ".join(f"`{t}`" for t in tokens)
    return (f"both facts name {quoted}, so the later write is about "
            f"{len(tokens)} predicates both facts name")


def _shared_predicate(t1: str, t2: str, entity: str | None = None,
                      aliases: Iterable[str] = ()) -> str | None:
    """Every identifier-shaped predicate token BOTH texts name, else None.

    A property of the PAIR, which is the whole point (#2078). A basis keyed on
    ONE side's wording is unsafe: the live false witness's own loser reads
    "flipped `/rtx/dldenoiser/responsiveDenoising` from false to true", so it
    contains an explicit supersession statement and would authorise its own
    expiry. Two texts agreeing on one name cannot do that to each other.

    Two exclusions decide what the intersection counts (#2199), and both are
    about what a shared token is a NAME of. A fragment cut out of a longer
    identifier never enters the intersection (`_predicate_tokens`). And a token
    that is, or is a prefix of, the entity's own name or one of its known aliases
    is the SUBJECT the two facts share rather than a predicate about it: this
    scan is already entity-scoped, so co-naming the subject proves nothing the
    caller did not know, and on `Claude Code` it proved everything — the
    truncated extension id let the pair planned in
    `backlog/data/20261004-210010-dryrun.json` clear the bar on a token that was
    part of the entity's own identifier. Excluding it narrows the basis without
    silencing it: a genuine predicate both facts name about that same entity
    still stands, and is reported beside whatever else they share.

    A THIRD exclusion now applies (#2310, widened by #2366), and it is about the
    token's VALUE rather than its name: a token counts only where BOTH texts
    assert a value for it and those values DIFFER, so a re-measurement and a
    co-naming with no assertion behind it both fail to count. See
    `_compare_predicates`, which is where all three exclusions live; this is the
    thin read of its result, kept as the module's basis question because the
    planner, the flag counter and the write seam all ask exactly that one — which
    was a sentence about the `created_at` basis alone until #4490 put it on the
    confidence branch and the confidence arm of the seam as well. Read as a claim
    about both bases, it is now true; read as it was written, it was the reason the
    gap-only class survived: a reader who believes the guard is universal does not
    go looking for the branch that skips it.

    ALL surviving tokens are named, sorted and comma-joined. `sorted(shared)[0]`
    reported `anthropic.claude` for a pair that also shared the real field
    `metadata.pinned`, so the witness a reviewer reads in `reason` was always the
    weakest candidate on the pair — #701's "name what admitted it" was implemented
    as "name one thing that admitted it", and the alphabet chose it. With exactly
    one token the returned string is that token, unchanged.
    """
    return _compare_predicates(t1, t2, entity, aliases).witness


def _keyword_only_age_flags(entity: str, pairs: list[dict]) -> list[dict]:
    """Pairs whose ONLY basis for an expiry is a keyword opposition plus one number.

    Reported, never acted on (#2078). A pair is flagged when it reached one of the
    two expiry bases and nothing under that basis was the pair's own wording
    except the trigger string. Both bases are asked now; until #4490 only one was,
    and the name of this function and of the record's `keyword_only_flags` field
    both date from that narrower version:

    * equal confidences → the `created_at` basis. `_loser_by_age` must find an age
      basis, or nothing was ever going to happen to this pair and calling it a
      withheld expiry would report a veto that was never exercised — the #1348
      lesson about a zero that reads as a clean night;
    * unequal confidences (#4490) → the confidence basis. The pair must have
      cleared `MIN_CONFIDENCE_GAP`, must not be `shared_lineage`, and must not be
      an `_unattributed_winner` contest. Those three refusals are replayed HERE, in
      the planner's OWN order and by the same functions, because each belongs to a
      different cause: a pair the floor declined is `MIN_CONFIDENCE_GAP`'s answer,
      one the lineage veto declined is #1941's, one attribution declined is
      #1348's, and reporting any of them here as a withheld basis would count one
      decline under two causes. This is also why the `!=` first filter that used to
      open this loop is gone: it skipped the entire second class, so the class
      #4490 is about could never be named by the very report whose job is to name
      withheld expiries.

    Then `_compare_predicates` must find nothing left standing as a basis. That
    condition has three shapes, and the flag's `basis` says which, in the words
    that are true of it: no token named by both facts at all; tokens both facts
    VALUE the same way (#2310); tokens both facts name but neither, or only one,
    VALUES (#2366).

    The two shapes of entry differ by exactly the fields that name the pair, and
    that is deliberate: the age basis decides which row is OLDER, so its entry says
    `older_fact`/`newer_fact`, while the confidence basis decides which row holds
    the lower number — writing the loser of a confidence pair into `older_fact`
    would publish a falsehood about its clock, which is the exact defect #2310
    clause 4 exists to prevent. `Anomaly Detection` `stat-017`, the #4490 witness,
    is the NEWER of its pair and the LOWER of its confidences.

    Computed over every actable pair, not over the action loop, so the figure
    does not depend on `max_actions`: an entity whose first five pairs filled
    the cap still reports the keyword-only pairs behind them.
    """
    flags: list[dict] = []
    for item in pairs:
        f1 = item.get("fact1") or {}
        f2 = item.get("fact2") or {}
        if not f1.get("fact") or not f2.get("fact"):
            continue
        c1 = float(f1.get("confidence") or 0.5)
        c2 = float(f2.get("confidence") or 0.5)
        by_age = c1 == c2                 # the planner's own branch test
        if by_age:
            ordered = _loser_by_age(f1, f2)
            if ordered is None:
                continue
            loser, winner, _ = ordered
            prefix = "opposing_terms keyword plus created_at order only; "
        else:
            # Same three refusals, same order, same functions as the planner's
            # confidence branch — see the list in the docstring.
            if abs(c1 - c2) + _GAP_TOLERANCE < MIN_CONFIDENCE_GAP:
                continue
            if item.get("shared_lineage"):
                continue
            loser, winner = (f2, f1) if c1 > c2 else (f1, f2)
            if _unattributed_winner(winner, loser):
                continue
            prefix = "opposing_terms keyword plus a confidence gap only; "
        # `entity` so a token that is the subject itself cannot count as the
        # predicate (#2199). Same argument, same entity, as the planning site
        # below — the two must decline the SAME pairs or the flag list reports a
        # withheld expiry that the planner was about to take. `_compare_predicates`
        # rather than `_shared_predicate` because the refusal needs a REASON, not
        # just a verdict: a pair declined because both sides assert the same value
        # of one token is a different fact about the corpus from a pair that shares
        # no token at all, and both used to print the same sentence (#2310). A pair
        # declined because the token it co-names carries no value is a third, and
        # #2366's whole reporting half is that it must not borrow either of the
        # first two's sentences.
        basis = _compare_predicates(str(loser.get("fact") or ""),
                                    str(winner.get("fact") or ""), entity)
        if basis.witness:
            continue
        clauses = _withheld_clauses(basis)
        withheld = ("; ".join(clauses) if clauses
                    else "neither fact names an identifier-shaped predicate token "
                         "the other also names")
        flag: dict = {"entity": entity,
                      "trigger": str(item.get("reason") or "").strip()}
        if by_age:
            flag["older_fact"] = loser.get("fact", "")
            flag["older_created_at"] = loser.get("created_at")
            flag["newer_fact"] = winner.get("fact", "")
            flag["newer_created_at"] = winner.get("created_at")
        else:
            flag["lower_confidence_fact"] = loser.get("fact", "")
            flag["lower_confidence"] = loser.get("confidence")
            flag["higher_confidence_fact"] = winner.get("fact", "")
            flag["higher_confidence"] = winner.get("confidence")
        # Byte-identical to the shipped sentence for an age pair that shares no
        # token; names the token and the shared value for a pair declined on
        # agreement (#2310 clause 4); names the token and WHICH SIDE said
        # nothing for a pair declined on a valueless co-naming (#2366). The
        # prefix says which number was the basis, so an age withhold and a
        # confidence withhold are told apart without re-reading the two facts.
        flag["basis"] = prefix + withheld
        flags.append(flag)
    return flags


#: How a plan's pair counts were produced. `entity` is one whole-entity
#: pairwise scan, which is the only scope that can pair two facts living in
#: different category files. `by_category` is the retry below, reached only by an
#: entity the whole-entity scan refused: it covers every fact in every
#: category-sized piece, and it cannot cross a category boundary.
SCAN_ENTITY = "entity"
SCAN_BY_CATEGORY = "by_category"
#: A third answer to the same refusal, reached only by a corrections-sourced
#: signal whose own `evidence` names one of the entity's categories: the detector
#: runs on that category's facts and nothing else (#3820). The partition above
#: answers a correction with whichever categories happen to sit under the bound —
#: measured on the live tree, `decision` (35), `capability` (36) and `overview`
#: (17) of `Lloyd`'s 5,831 facts, and none of the seven categories a human
#: correction is written about — so a hub row reading `contradictions: 0` was a
#: verdict about facts the correction never touched. This scope is a precision
#: change, not a coverage one: it reads FEWER facts than the partition and reads
#: the ones the operator named. The bound is untouched either way — the same
#: check in `_detect_contradictions_sync` still refuses a piece over
#: `FACT_GODNODE_THRESHOLD`, so a correction naming a category that is itself over
#: the bound is answered by that SAME category narrowed to the correction's own
#: keywords, capped at the threshold and named in `corrections_filter` (#4067).
#: Only when there is nothing to narrow with — no category resolved, no
#: discriminating word in the line, or none of them carried by any fact in it —
#: does the row fall back to the partition, and then `scan_scope_fallback` says
#: which of the three it was.
SCAN_CORRECTIONS_EVIDENCE = "corrections_evidence"

#: The category a fact row lands in when it carries none. Same default
#: `facts.py::_get_all_facts` gives a row it groups for display, so the
#: partition the scan uses and the profile an operator reads agree.
_NO_CATEGORY = "general"


def _facts_by_category(facts: list[dict]) -> dict[str, list[dict]]:
    """One entity's fact rows, grouped by the `category` each row carries.

    There is no category listing to call. `fact_profile` gets its per-category
    view by grouping the rows it already fetched (`facts.py::_get_all_facts`), and
    a retry that instead enumerated `FACTS_ROOT/<entity>/*.md` would judge a
    different set of rows than the read that produced the refusal — the one
    situation in this module where the facts being planned against and the facts
    that were scanned could disagree. So the partition comes from the refusal's own
    input list, and a row with no category is grouped under `_NO_CATEGORY` exactly
    as the display path groups it.
    """
    groups: dict[str, list[dict]] = {}
    for fact in facts:
        groups.setdefault(str(fact.get("category") or _NO_CATEGORY), []).append(fact)
    return groups


def _rescan_by_category(entity: str, facts_view: list[dict],
                        focus_category: str | None = None,
                        focus_keywords: list[str] | None = None,
                        widen_keywords: list[str] | None = None) -> dict:
    """Apply the remedy the refusal itself names, once per category.

    `focus_category` (#3820) narrows the remedy to ONE category — the one a
    correction's own words named — and every other category goes down the same
    skip-and-name path the bound already forces: counted into `facts_excluded`,
    listed in `categories_skipped`, never scanned. It is one function rather than
    a second one because the denominator has to come from one place: #3007 landed
    `facts_excluded` off `groups[category]`, the very list whose refusal produced
    the name beside it, and a narrowed scan that computed its own exclusion some
    other way would publish a coverage figure that disagreed with its own category
    names while both looked plausible. With a focus set, `categories_skipped`
    stops meaning only "over the bound" and starts meaning "not this scan's
    scope", and `scan_scope` plus `corrections_category` on the plan say which of
    the two a row is. `focus_refused` is True when the focused category was itself
    refused by the bound, which is the caller's signal to fall back to the whole
    partition rather than report a scan of nothing.

    `focus_keywords` (#4067) narrows WITHIN the focused category: the detector sees
    only that category's facts whose own text carries one of the correction's
    keywords, so a correction about a category too big to scan is answered by the
    facts it was about rather than by the partition's under-bound leftovers. The
    slice is capped at `FACT_GODNODE_THRESHOLD` rows — the number the detector
    refuses above — and `focus_filter` names the keywords, plus the cap when it
    bit, so a keyword-filtered row can never be read as a whole-category scan. A
    filter that matches no fact at all scans nothing and sets
    `focus_matched_nothing`, which is the caller's signal to fall back: an empty
    slice reported as scanned would be the did-not-measure-read-as-measured-zero
    this module keeps having to unlearn.

    What a focus does NOT change is the denominator: the entity's other
    categories are excluded, not forgotten, so `facts_total` (derived downstream
    as `checked + facts_excluded`) is still the entity's full fact count and a hub
    read at the narrowed scope cannot publish 100% coverage. That is the exact
    false green #3007 exists to prevent, and it is why narrowing reduces what is
    DETECTED and never what is COUNTED.

    `widen_keywords` (#4679) is the other narrowing, and the opposite one: it is set
    when the correction named NO category, so a focus cannot exist. A partition on
    its own then reads only the entity's small files — measured on the live `Alan`
    hub, 56 facts of 810 with `preference` (207) and `state` (183) in
    `categories_skipped`, which is where a `[feedback]` ruling's own facts live — so
    here the under-bound categories are still scanned WHOLE and every category the
    bound would skip is scanned at `_keyword_slice(its facts, widen_keywords)`
    instead. A category none of the keywords reach stays skipped exactly as before:
    nothing was gained, so nothing is claimed. One the keywords reach joins
    `categories_scanned` and leaves `categories_skipped`, and the rows its slice set
    aside join `facts_excluded`, so the denominator is still the entity's whole count
    (#3007) and a hub widened by keywords cannot publish 100% coverage either. The
    note comes back in `focus_filter` as `keywords:a,b` with one
    `;<category>_bounded_at_50_of_<n>` tail per category the cap cut, because five
    categories capped separately cannot be reported by one unqualified `bounded_at`.

    `_detect_contradictions_sync` ends its refusal with "Pass a narrower
    `category`" (#1251). No caller ever had: `plan_entity` scanned at the coarsest
    possible scope, took the refusal, and returned the entity with zero actions —
    so the entities this pass most wants were the ones it was structurally blind
    to. A big entity is big *across* its category files, not inside each one:
    measured on the live tree 2026-09-20, `Assistant` is 55 facts over 5 files
    (largest 26) and `code4AI` is 109 over 4 (largest 39), and both were dropped
    whole while every file in them sat under the bound.

    The bound still holds, because it is applied by the same check in the same
    place rather than re-derived here: each piece goes through the detector, which
    refuses a piece larger than `FACT_GODNODE_THRESHOLD`, so a category over the
    bound is skipped and named instead of scanned. The cost follows: the
    whole-entity scan is n² comparisons, the partition is Σn_c² ≤
    `FACT_GODNODE_THRESHOLD` × n — linear in the entity, not quadratic. What that
    buys in coverage, not cost, is what `facts_excluded` and `facts_total` carry:
    `QMD` re-measured 2026-12-17 on the derived tree is 9 category files, `state`
    and `event` over the bound and skipped, so the partition reaches under 5% of
    the entity. The two row counts behind that share are not quoted here either:
    they move with every re-extraction exactly as the whole-entity pair counts do
    that #3007 filed as unreadable, and this sentence and the one in
    `architecture/memory.md` §2 were re-typed together by three rounds in 27 days
    before #5282 took the numbers out of both. The fields named above are
    republished by every run, so what a copy of this measurement may state is the
    names, the file count, its stamp and the share they divide to.

    What the partition cannot do is pair a fact with one in a *different*
    category, so this is a coverage change and not only a cost change. That is why
    it runs only on the refusal path: an entity at or under the bound is still
    scanned whole and keeps its cross-category pairs, and an entity that reaches
    here had nothing scanned at all before — it loses no pair it ever had.

    Returns a detection-shaped dict so the pair-handling in `plan_entity` below is
    untouched, plus the fields that make the result readable:
    `categories_scanned` (what the numbers cover), `categories_skipped` (what they
    do not) and `facts_excluded` — the facts in the skipped categories, so the
    names come with a denominator (#3007). `refused` is True only when nothing at
    all could be scanned.
    """
    groups = _facts_by_category(facts_view)
    scanned: list[str] = []
    skipped: list[str] = []
    contradictions: list[dict] = []
    checked = 0
    excluded = 0
    focus_refused = False
    focus_matched_nothing = False
    focus_filter: str | None = None
    # The widening's note, in two pieces because the keywords are the same for every
    # category and the cap is not: `widened_head` is `keywords:a,b` and
    # `widened_tails` one `<category>_bounded_at_<bound>_of_<matched>` per category
    # the cap cut (#4679).
    widened_head: str | None = None
    widened_tails: list[str] = []
    for category in sorted(groups):
        if focus_category is not None and category != focus_category:
            # Out of scope, not over the bound: set aside and counted, exactly as
            # a refusal sets a category aside, because the number that matters to
            # a later reader is how many of the entity's facts this scan did NOT
            # compare (#3007). `scan_scope` names this reason; the category list
            # stays the same kind of list.
            skipped.append(category)
            excluded += len(groups[category])
            continue
        piece_facts = groups[category]
        if focus_keywords:
            # Narrowed within the focused category, not across the entity: the
            # correction named `state`, `state` is over the bound, and these are
            # the rows of `state` its own words reach (#4067).
            piece_facts, focus_filter = _keyword_slice(piece_facts, focus_keywords)
            if not piece_facts:
                # Nothing in the category carries any of the keywords. Running the
                # detector on an empty list would put this category into
                # `categories_scanned` with `checked: 0` — a scan that reads as
                # having compared the correction's facts and found them clean,
                # which is the exact false green the fallback path exists to
                # avoid. Set it aside unscanned and let the caller say why.
                skipped.append(category)
                excluded += len(groups[category])
                focus_matched_nothing = True
                continue
        elif widen_keywords and len(piece_facts) > FACT_GODNODE_THRESHOLD:
            # #4679: the category a correction's ruling actually landed in, read at
            # the correction's own words instead of skipped for size. Over the bound
            # is the DETECTOR's test (`len(facts) > FACT_GODNODE_THRESHOLD`, taken on
            # the same list it would be handed) applied here so the slice crosses the
            # detector already inside the bound rather than being refused first. An
            # UNDER-bound category is deliberately not widened: it is scanned whole
            # two lines below, so narrowing it would throw away coverage the
            # partition gets for free. Nothing matched is nothing claimed —
            # `piece_facts` stays the whole category, the detector refuses it as it
            # always did, and the category stays in `categories_skipped`.
            kept, widened_note = _keyword_slice(piece_facts, widen_keywords)
            if kept:
                piece_facts = kept
                head, _, bounded = widened_note.partition(";")
                widened_head = head
                if bounded:
                    widened_tails.append(f"{category}_{bounded}")
        piece = _detect_contradictions_sync(entity, category, facts=piece_facts)
        if piece.get("refused"):
            # The size is read off `groups[category]` — the very list whose refusal
            # produced the name two lines below — and not off a file listing or the
            # fact store (#3007). Naming a skipped category while its size went
            # unread is what let a hub scanned at 3.5% of its facts publish a
            # `pairs_before` that read as a clean entity, and a count taken from a
            # second source could disagree with the names while both looked
            # plausible. Every category reaching here is over the bound by
            # construction, since the bound is what refused it.
            skipped.append(category)
            excluded += len(groups[category])
            focus_refused = (category == focus_category)
            continue
        contradictions.extend(piece.get("contradictions", []))
        checked += piece.get("checked", 0)
        # Facts of THIS category the keyword filter set aside (#4067). Counted from
        # the same `groups[category]` the scan sizes everything else from, and
        # against the detector's own `checked`, so `facts_total` = `checked` +
        # `facts_excluded` stays the entity's full size through a narrowed AND a
        # filtered scan: 4 facts compared out of a 132-fact hub is a 4/132 row,
        # never a 4/4 one. For an unfiltered scan this term is 0 by construction.
        excluded += len(groups[category]) - piece.get("checked", 0)
        scanned.append(category)
    # One key names whichever keyword filter narrowed THIS scan, because the caller
    # publishes it as `corrections_filter` either way and two keys meaning the same
    # thing is how one of them gets forgotten. The two are mutually exclusive by
    # construction: a focus narrowing needs `focus_category`, the widening never has
    # one. The widening's own caps are per category, so each gets its named tail
    # rather than one `bounded_at` that would not say which file it was about.
    if focus_filter is None and widened_head is not None:
        focus_filter = widened_head + (";" + ";".join(widened_tails)
                                       if widened_tails else "")
    return {"entity": entity, "category": None, "contradictions": contradictions,
            "checked": checked, "refused": not scanned,
            "categories_scanned": scanned, "categories_skipped": skipped,
            "facts_excluded": excluded, "focus_category": focus_category,
            "focus_refused": focus_refused,
            "focus_filter": focus_filter,
            "focus_matched_nothing": focus_matched_nothing}


_NON_WORD_RE = re.compile(r"[^a-z0-9]+")


def _evidence_words(text: str) -> str:
    """Lowercased text with every run of non-alphanumerics collapsed to a space.

    The evidence and the category names go through the SAME normaliser, so a
    hyphenated category (`session-extracted`) is matchable, and so is a correction
    that points at a category the way an operator actually points at one — by its
    file (`Lloyd-state.md`) or its path-ish spelling. Splitting on the hyphen
    instead would answer both of those with nothing.
    """
    return _NON_WORD_RE.sub(" ", (text or "").lower()).strip()


def _category_from_evidence(evidence: str, groups: dict[str, list[dict]]) -> str | None:
    """The one category of THIS entity that `evidence` names, or None.

    The candidates are the entity's own categories as the read grouped them
    (`_facts_by_category`, the same partition the scan walks), never a listing of
    `FACTS_ROOT/<entity>/*.md`: an evidence string naming a category the entity
    does not carry resolves to nothing here and takes the documented fallback,
    rather than aiming the scan at an empty slice and reading it as a clean
    verdict on the correction.

    The match is a whole word, and the longest name wins (`session-extracted`
    before a bare `session` would ever be considered, ties by name), so
    `preference` and `state` in one sentence pick the more specific of the two
    that are actually present.

    This is deliberately literal, and it is therefore wrong in one direction in
    the ordinary prose of a correction: "the state of the index is wrong" names
    the word `state`, and this resolver reports `state`. What that can cost is
    which slice the detector compared, and nothing more — an expiry still needs
    the pair-level basis #701 and #2078 require, and `corrections_category` on the
    record row names the scope it picked, so the reviewer sees the scope that was
    used and can reject it. The failure mode of the alternative — resolve nothing,
    scan whichever small files happen to exist — is the live condition this
    (#3820) was filed for.
    """
    text = _evidence_words(evidence)
    if not text:
        return None
    candidates = [(_evidence_words(category), category) for category in groups]
    hits = [(len(needle), name) for needle, name in candidates
            if needle and re.search(rf"(?:^|\s){re.escape(needle)}(?:\s|$)", text)]
    if not hits:
        return None
    longest = max(needle_len for needle_len, _ in hits)
    return min(name for needle_len, name in hits if needle_len == longest)


#: Words a correction uses ABOUT the record rather than about the world. The
#: entity is already the scan's scope, the category is already the slice, and every
#: correction in the log says something is wrong. Left in, each of these matches
#: every fact in the file — the entity name above all, since the rows conventionally
#: repeat it — and a filter that selects an entire over-bound category is the
#: partition with extra steps and a bound that silently bites (#4067 clause 3).
_EVIDENCE_NON_DISCRIMINATORS = frozenset({
    "fact", "facts", "row", "rows", "entry", "entries", "note", "notes",
    "file", "files", "log", "logs", "line", "lines", "key", "keys",
    "wrong", "incorrect", "inaccurate", "stale", "outdated", "obsolete",
    "correct", "right", "fixed", "update", "updates", "updated", "record",
    "records", "recorded", "says", "said", "say", "tell", "told", "shows",
    "show", "shown", "reads", "read", "reading", "memory", "memories",
    "correction", "corrections", "applied", "apply", "applies", "unapplied",
    "booked", "listed", "list", "lists", "still", "also", "just", "only",
    "ever", "never", "always", "now", "then", "here", "there", "where",
    "when", "why", "how", "which", "what", "that", "this", "these", "those",
    "the", "and", "are", "was", "were", "been", "being", "have", "has",
    "had", "will", "would", "should", "could", "does", "did", "done",
    "with", "from", "before", "after", "about", "because", "while",
    "into", "onto", "over", "under", "again", "true", "false", "none",
    "null", "one", "two", "three", "first", "second", "next", "previous",
})

#: How many keywords the filter may carry. The evidence is one heading's words;
#: past this the filter is the sentence again and the slice is everything it can
#: possibly touch.
MAX_FILTER_KEYWORDS = 8

#: A keyword shorter than this is a fragment or an initial, and whole-word
#: matching on it selects facts by spelling rather than by subject.
_MIN_KEYWORD_LEN = 3


def _keywords_from_evidence(evidence: str, *, entity: str,
                            category: str | None,
                            also_skip: tuple[str, ...] = ()) -> list[str]:
    """The correction's own discriminating words, in order of appearance.

    These are matched whole-word against FACT text, so a usable keyword has to be
    a word a fact could carry. Dropped: the entity's name, the category's name and
    every name in `also_skip` (all of them are the scope this scan is already
    inside, and every row in the slice repeats them — keeping the entity name would
    select a whole over-bound category and make the cap, not the correction, decide
    what got compared), everything in `_EVIDENCE_NON_DISCRIMINATORS`, every run of
    digits, and anything under `_MIN_KEYWORD_LEN`. For "HUBW event facts about the
    mqtt broker handshake are wrong" that leaves mqtt, broker, handshake.
    `also_skip` is what the no-category widening (#4679) hands it: with no one
    category in focus, every category the entity has is scope, so all of their names
    drop too and a keyword can only ever be a subject word.

    A line made only of dropped words yields nothing, and the caller reports the
    over-bound category it then is instead of scanning the whole file — see
    `_scoped_retry`.
    """
    skip = set(_EVIDENCE_NON_DISCRIMINATORS)
    skip.update(_evidence_words(name)
                for name in (entity, category or "", *also_skip))
    taken: list[str] = []
    for word in _evidence_words(evidence).split():
        if len(word) < _MIN_KEYWORD_LEN or word.isdigit() or word in skip:
            continue
        if word in taken:
            continue
        taken.append(word)
        if len(taken) >= MAX_FILTER_KEYWORDS:
            break
    return taken


def _keyword_slice(facts: list[dict],
                   keywords: list[str]) -> tuple[list[dict], str]:
    """The facts whose own text carries a keyword, capped at the scan bound.

    Ranked by how many keywords a row carries so the cap keeps the rows the
    correction spoke to most directly, with the row's normalised text and then its
    position as tie-breakers — a stable order, because the same tree has to yield
    the same record when a reader re-derives it. The cap is
    `FACT_GODNODE_THRESHOLD`, the number `_detect_contradictions_sync` refuses
    above, so the slice handed over is always one the detector will accept: the
    bound is respected by construction rather than discovered by a refusal.

    Returns the kept rows and the note that names the filter —
    `keywords:mqtt,broker,handshake`, with `;bounded_at_50_of_56` appended when the
    cap actually cut. The suffix is the point of returning a note at all: a row
    that dropped 6 matching facts has to say so beside the number it scanned,
    the same way `facts_excluded` says it beside the total.
    """
    scored: list[tuple[int, str, int, dict]] = []
    for position, fact in enumerate(facts):
        text = _evidence_words(str(fact.get("fact") or ""))
        hits = sum(1 for keyword in keywords
                   if re.search(rf"(?:^|\s){re.escape(keyword)}(?:\s|$)", text))
        if hits:
            scored.append((-hits, text, position, fact))
    scored.sort(key=lambda row: (row[0], row[1], row[2]))
    kept = [row[3] for row in scored[:FACT_GODNODE_THRESHOLD]]
    note = "keywords:" + ",".join(keywords)
    if len(scored) > FACT_GODNODE_THRESHOLD:
        note += f";bounded_at_{FACT_GODNODE_THRESHOLD}_of_{len(scored)}"
    return kept, note


def _scoped_retry(entity: str, facts_view: list[dict],
                  signal: dict | None) -> dict:
    """Answer an over-bound entity at the scope ITS OWN signal implies (#3820).

    `plan_entity` chose a scan purely from the detector's refusal, so an entity
    reached by a human correction was checked against whichever of its categories
    sat under the bound — on the live `Lloyd` hub, `decision`, `capability` and
    `overview`, 35 of 5,831 facts, while the seven categories a correction names
    were all skipped for size. The correction's text was already on the signal
    (`evidence`, from `read_correction_signals`) and nothing read it.

    Four outcomes, and the record distinguishes all four:

      * evidence names a category the entity has, and that category is under the
        bound → scan it alone. `category` names it, `scan_scope` becomes
        `corrections_evidence`, and every other category is excluded and counted
        so `facts_total` is still the entity's size (clause 2).
      * evidence names a category the entity has but the bound will not scan whole
        (on the live `Lloyd` hub `state` runs to tens of thousands of lines) →
        scan THAT category's facts whose own text carries the correction's
        keywords, capped at the bound, and name both the category and the filter
        (`filter`) (#4067 clause 3). This is the case the live nightly sits in:
        the correction reached the hub, named a category, and the pass answered it
        with 35 facts from three files the correction never mentioned.
      * the category is over the bound AND the narrowing yields nothing to compare
        — no discriminating word in the line, or none carried by any fact in the
        category → fall back to the partition and record which of the two it was,
        naming the category that was tried.
      * evidence names no category at all — the live shape, and the common one: all
        14 corrections rows in the 16 records before #4679 took this branch, every
        one of them on `Alan`. The reason is `corrections_evidence_names_no_category`
        because `_category_from_evidence` matches a CATEGORY NAME whole-word and a
        `[feedback]` line's prose almost never contains one — but the partition this
        miss used to fall through to reads only the entity's small files, and a
        behavioural ruling's own facts are in its big ones, so the row reported
        `actions=0` about 56 of `Alan`'s 810 facts while `preference` and `state` sat
        in `categories_skipped`. Now the same words that failed to name a category
        narrow it instead: every over-bound category is read at `_keyword_slice` of
        its own facts (#4067's slice, applied to all of them), `filter` names the
        keywords, and the denominator still counts what was set aside. Where the
        keywords reach no fact anywhere, the partition answers unchanged — same 22
        of 132, same skipped names, and the miss still recorded.

    What the fallbacks share is that none of them is silent: `fallback` is set
    whenever the narrowed scan did not run, so a scope-resolution miss reads as a
    recorded fallback rather than as an entity that was checked and found clean.
    A widened row carries the miss AND a non-null `filter` together, which is what
    tells it apart from a plain partition fallback: the miss is about which CATEGORY
    was resolved, and the filter is about what was compared anyway.

    A drift-sourced or caller-named signal has nothing to resolve and gets the
    partition with `fallback: None`: this is the corrections leg's scoping rule,
    not a new behaviour for every signal.
    """
    category: str | None = None
    fallback: str | None = None
    retry: dict | None = None
    keyword_filter: str | None = None
    if signal and signal.get("source") == "corrections":
        evidence = str(signal.get("evidence") or "")
        groups = _facts_by_category(facts_view)
        category = _category_from_evidence(evidence, groups)
        if category is None:
            # The miss stands: the evidence named no category, and `fallback` says so
            # whether or not the widening below found anything to compare.
            fallback = "corrections_evidence_names_no_category"
            # #4679: but the partition this fell through to is not an answer to the
            # correction either. It reads only the entity's UNDER-bound files — on the
            # live `Alan` hub 56 of 810 facts, with `preference` (207), `state` (183),
            # `event` (206), `relationship` (105) and `skill` (53) skipped — and a
            # `[feedback]` ruling is written INTO those files, so the row printed
            # `actions=0` as a verdict about facts the correction never touched. All
            # 14 corrections rows in the 16 records before this item were this shape.
            # The correction's words are still on the signal, so slice every
            # over-bound category by them — #4067's slice, applied to all of them
            # rather than to the one named file. Every category name is scope here, so
            # all of them drop out of the keyword list, and a row that yields nothing
            # anywhere leaves `retry` None and is today's row in every field.
            keywords = _keywords_from_evidence(evidence, entity=entity,
                                               category=None,
                                               also_skip=tuple(groups))
            widened = (_rescan_by_category(entity, facts_view,
                                           widen_keywords=keywords)
                       if keywords else None)
            if widened is not None and widened["focus_filter"]:
                retry = widened
                keyword_filter = widened["focus_filter"]
        else:
            attempt = _rescan_by_category(entity, facts_view, focus_category=category)
            if attempt["categories_scanned"]:
                retry = attempt
            else:
                # The category is over the bound, so the whole-file focus read
                # nothing. The answer is the same category narrowed to the
                # correction's words, not the partition's under-bound leftovers.
                # `retry` is left as None through this branch: the failed focus
                # scanned nothing, and handing it to `plan_entity` as the answer
                # would skip the partition and publish the godnode refusal for an
                # entity whose small categories are still scannable.
                keywords = _keywords_from_evidence(evidence, entity=entity,
                                                   category=category)
                narrowed = (_rescan_by_category(entity, facts_view,
                                                focus_category=category,
                                                focus_keywords=keywords)
                            if keywords else None)
                if narrowed is not None and narrowed["categories_scanned"]:
                    retry = narrowed
                    keyword_filter = narrowed["focus_filter"]
                else:
                    # Nothing to narrow with, or nothing the narrowing kept: the
                    # partition answers and the reason names which miss it was.
                    # `category` goes back to None so `corrections_category` keeps
                    # meaning "the category this scan compared", never "the
                    # category an evidence string resembled".
                    fallback = (f"corrections_keywords_matched_no_facts:{category}"
                                if narrowed is not None
                                else f"corrections_category_over_bound:{category}")
                    category = None
    if retry is None:
        retry = _rescan_by_category(entity, facts_view)
    return {"retry": retry, "category": category, "fallback": fallback,
            "filter": keyword_filter}


def plan_entity(entity: str, max_actions: int = MAX_ACTIONS_PER_ENTITY,
                signal: dict | None = None) -> dict:
    """Decide what — if anything — to change about one entity's facts.

    Reads through the same `_get_facts_sync` the recall path uses, so the plan
    is made on the facts a query would actually have been answered with — and
    read WITH a file attribution, because a plan that cannot name the file its
    loser lives in cannot be executed safely: fact ids are a per-file counter
    (`app.fact_ids.next_fact_id`), so one id is one fact in this view and
    several facts on disk. The detector is handed that same list instead of
    re-reading, so what gets judged and what gets written come from one read.

    `signal` (#3820) is what changed an over-bound entity's scan from a function
    of its SIZE alone into a function of why it was visited. The planner used to
    see only a name, so an entity reached by a human correction was answered by
    whichever of its category files happened to sit under the bound — the live
    `Lloyd` hub's `decision`, `capability` and `overview`, 35 of 5,831 facts — and
    the correction's own words, which were on the signal all along, were never
    read. Passing it changes one decision (which slice answers a refusal) and no
    rule about what may be done with the result; omit it, and the plan is exactly
    what this function produced before.

    #4679 widens the one shape #3820 could not reach: an evidence line that names NO
    category of the entity, which is what the corrections leg keeps producing (14 of
    the 14 corrections rows in the 16 records before this item, every one of them on
    `Alan`). The miss then fell through to the size-only partition and reported
    `actions=0` over 56 of `Alan`'s 810 facts while `preference` (207) and `state`
    (183) — the two categories a `[feedback]` ruling is written into — sat in
    `categories_skipped`. The correction's own words now slice each over-bound
    category instead, and `corrections_filter` names the slice. Still one decision
    about which facts are COMPARED, and no new authority to expire anything.

    Two rules decide whether a classified pair becomes an action (#701). Only a
    pair the detector classified as opposing terms is eligible —
    `REQUIRE_OPPOSING_TERMS` — and that classification now means whole-word
    agreement on one of the seven pairs, not bare substring containment. And a
    pair whose sides differ in confidence needs a difference of at least
    `MIN_CONFIDENCE_GAP` to be condemned; a smaller gap says the two facts were
    captured differently, not that one is weaker. Each action's `reason` names
    the trigger that admitted it, so a reviewer can reject the specific pair.

    A third rule (#2078, from #701's owed ruling) narrows the equal-confidence
    path: **a keyword-opposition match is a screen, never a sole authority to
    expire.** `created_at` order says only which row was written last, and the
    `opposing_terms:<a>/<b>` trigger that got the pair into this loop was read
    off the two sentences' wording, so keyword opposition plus write order is
    the detector agreeing with itself. A `superseded` action therefore needs a
    non-lexical, pair-level basis: both facts must name one identifier-shaped
    predicate token (`/rtx/dldenoiser/responsiveDenoising`, `sim.has_gui`).
    Without it the pair plans nothing and is reported in `keyword_only_flags`.
    The basis is keyed on the PAIR, not on one side's wording, because a
    one-sided "explicit supersession" test is self-authorising — the second
    witness below is itself a sentence saying something was "flipped … from
    false to true".

    Both actions this guard planned after #701 landed are false, and both are
    what the new basis rejects. `opposing_terms:success/failure` paired "TTS
    success JSON response reads were bounded in commit #96984." (2026-09-26)
    with "TTS failure during an outage results in a connection-refused error and
    leaves only a `voice.log` line." (2026-09-29, 3.4 days later) — a
    success-path claim and a failure-path claim about one subsystem, where the
    older row names no predicate at all. `opposing_terms:true/false` paired the
    Kit row recording that `/rtx/dldenoiser/responsiveDenoising` was flipped
    from false to true (2026-09-28) with "The sim.has_gui property is always
    False in Isaac Lab 3.0.0-beta2.patch1, leading to a missing IsaacLab GUI
    tab." (2026-09-30, 1.7 days later) — two unrelated subsystems, each naming
    its own identifier and neither naming the other's. Records:
    `_pipeline/improvement/20260930-210019-dryrun.json` and
    `20261001-210151-dryrun.json`; both rows are on disk under
    `_pipeline/vault-derived/facts/`, and both pairs are rebuilt as fixtures in
    `tests/test_memory_improvement.py`.

    An entity too big for one pairwise scan is not skipped: it is scanned in
    category-sized pieces, which is what the detector's own refusal tells the
    caller to do. See `_rescan_by_category` for why that is a coverage fix and not
    a cost fix, and for what it cannot see.
    """
    facts_view = _get_facts_sync(entity, with_source_file=True).get("facts", [])
    detection = _detect_contradictions_sync(entity, facts=facts_view)
    scan_scope = SCAN_ENTITY
    categories_scanned: list[str] = []
    categories_skipped: list[str] = []
    # Facts set aside by the bound. 0 for a whole-entity scan — nothing was
    # skipped, so `facts_total` below equals `checked` and the whole-scan row is
    # visibly the 100% case a partial row is measured against (#3007).
    facts_excluded = 0
    # Scope decided by the signal that produced this entity, and the reason it
    # was not, when it was not (#3820). `corrections_category` is the category the
    # scan actually compared at the corrections scope — never a category an
    # evidence string merely resembled — and `scan_scope_fallback` names why the
    # narrowed scan did not run, so a resolution miss is a recorded fallback and
    # not a silent return to the partition.
    corrections_category: str | None = None
    scan_scope_fallback: str | None = None
    # And, when the category itself was too big to scan, how it was narrowed
    # (#4067): the keywords and the cap, so `corrections_category: event` beside
    # `checked: 4` cannot be read as "all of event was compared".
    corrections_filter: str | None = None
    if detection.get("refused"):
        scoped = _scoped_retry(entity, facts_view, signal)
        retry = scoped["retry"]
        corrections_category = scoped["category"]
        scan_scope_fallback = scoped["fallback"]
        corrections_filter = scoped["filter"]
        if not retry["categories_scanned"]:
            # Every category is itself above the bound: the godnode shape the
            # threshold exists for. The entity-level refusal stands exactly as it
            # was — nothing about this entity is scanable, so there is no partial
            # coverage to report and no scope to name beyond the refusal.
            # `checked` on this branch is the size of the read that was NOT
            # scanned (`facts.py` returns `checked=len(facts)` with `refused:
            # True`), so it goes to `facts_excluded` and nothing counts as
            # scanned (#3007). A fraction that read `checked` as coverage would
            # report 100% of an entity it never compared — the same "did not
            # measure recorded as measured zero" error the partition exists to
            # remove, arriving from the other side. `categories_skipped` stays
            # empty because the entity-level refusal stands: no scope could scan
            # it, so `refused` and `skipped_reason` are the qualifier this number
            # reads against, not a category list.
            refused_size = detection.get("checked", 0)
            return {"entity": entity, "refused": True, "checked": refused_size,
                    "contradictions": 0, "actions": [],
                    "scan_scope": SCAN_ENTITY,
                    "categories_scanned": [], "categories_skipped": [],
                    "facts_excluded": refused_size, "facts_total": refused_size,
                    # No category was compared, so there is no category to name —
                    # but the reason the narrowed scan did not run is still what a
                    # reader needs next to `refused: True`, which is otherwise
                    # byte-identical to the same refusal on a night nobody filed a
                    # correction (#702's shape again).
                    "corrections_category": None,
                    "corrections_filter": None,
                    "scan_scope_fallback": scan_scope_fallback,
                    "before_active": _active_count(entity),
                    "skipped_reason": detection.get("hint", "entity too large to scan")}
        # Some part of the entity was scanned. `refused` stays False for it and
        # `categories_skipped` names what was not, so a partial scan reads as
        # partial — never as the whole-entity refusal it replaced, and never as a
        # complete scan whose pair count is a coverage claim.
        detection = retry
        # The scope name says which of the two remedies answered the refusal, and it
        # is derived from the same two variables that describe the scan, so a future
        # edit cannot publish `scan_scope: corrections_evidence` while naming nothing:
        # a corrections-evidence row names the ONE category it compared, or — the
        # widening of #4679, where no category was resolved — the keywords it sliced
        # the over-bound categories by. A row naming neither is the partition, which
        # is all `scan_scope: by_category` has ever meant.
        scan_scope = (SCAN_CORRECTIONS_EVIDENCE
                      if (corrections_category or corrections_filter)
                      else SCAN_BY_CATEGORY)
        categories_scanned = retry["categories_scanned"]
        categories_skipped = retry["categories_skipped"]
        facts_excluded = retry["facts_excluded"]

    contradictions = detection.get("contradictions", [])
    # The lineage flag goes on EVERY pair the detector returned, before the
    # opposing-terms filter runs (#1941): "these two rows are one document
    # restated" is a property of the pair, and a pair the filter sets aside has
    # it as plainly as one it keeps. Emitting it before the veto is what keeps
    # the two halves of clause 5 apart — `lineage_pairs` is exposure, and
    # `lineage_withheld` is what the veto cost. A withheld count of 0 means
    # nothing until the exposure beside it says whether there was anything to
    # withhold.
    for pair in contradictions:
        if _shared_lineage(pair.get("fact1") or {}, pair.get("fact2") or {}):
            pair["shared_lineage"] = True
    lineage_pairs = sum(1 for c in contradictions if c.get("shared_lineage"))
    lineage_withheld = 0
    if REQUIRE_OPPOSING_TERMS:
        actable = [c for c in contradictions
                   if str(c.get("reason", "")).startswith("opposing_terms")]
    else:
        actable = list(contradictions)
    actions: list[dict] = []
    planned_against: set[str] = set()
    for item in actable:
        if len(actions) >= max_actions:
            break
        f1 = item.get("fact1") or {}
        f2 = item.get("fact2") or {}
        if not f1.get("fact") or not f2.get("fact"):
            continue
        # The detector's own classification of THIS pair, verbatim:
        # `opposing_terms:working/broken` (or `high_overlap_potential_update`
        # when `REQUIRE_OPPOSING_TERMS` is off). Carried into the action's
        # reason (#701): the 2026-09-15 planned actions read only
        # "contradiction detector paired it with '…'; confidence 0.9 < 1.0", so
        # nothing on the page said which of the seven opposing pairs fired, and
        # a reviewer could not reject the one pair that was wrong.
        trigger = str(item.get("reason") or "").strip()
        c1 = float(f1.get("confidence") or 0.5)
        c2 = float(f2.get("confidence") or 0.5)
        if c1 != c2:
            # `+ _GAP_TOLERANCE`: confidences here are one- and two-decimal
            # numbers, and `1.0 - 0.9` is 0.09999999999999998 in binary floating
            # point. Without it a gap of exactly the floor is declined —
            # including the 2026-09-15 working/broken hit at 0.9 against 1.0 —
            # so the constant would enforce "strictly more than 0.1" while
            # reading as "at least 0.1". The floor means what it says.
            if abs(c1 - c2) + _GAP_TOLERANCE < MIN_CONFIDENCE_GAP:
                # 0.9 vs 0.95 is two facts captured two ways, not two claims
                # of differing strength. No basis, so no action — the pair
                # stays in `contradictions` and is reported (#701).
                continue
            if item.get("shared_lineage"):
                # One document, two rows → no action, pair still reported
                # (#1941). Placed after the gap floor because the floor is what
                # the clause's "differ by >= MIN_CONFIDENCE_GAP" refers to, and
                # before the #1348 contest because the lineage question is the
                # earlier one and does not depend on which side holds the higher
                # number. The two refusals are disjoint on the `source_doc` half:
                # two rows sharing a non-empty `source_doc` makes the winner
                # attributed by that fact alone, so `_unattributed_winner` is
                # False for any pair this vetoes.
                lineage_withheld += 1
                continue
            loser, winner = (f2, f1) if c1 > c2 else (f1, f2)
            if _unattributed_winner(winner, loser):
                # #1348. The winner's only advantage is a number, and the
                # loser's is a file or a timestamp. On 2026-09-21 the pass's one
                # planned action demoted `stat-009` — conf 0.9, `created_at`
                # 2026-09-21T17:50:12Z, sourced to
                # `knowledge/youtube/AI_Engineer/20260820-your-agent-evolved-
                # your-evals-didnt-ameya-bhatawdekar-braintrust.md` — to a row at
                # conf 1.0 whose `created_at` and `source_doc` are both NULL. A
                # provenance-free row cannot win that contest on the bare
                # comparison, so the pair yields no action and stays in
                # `contradictions`, exactly as a sub-floor gap does (#701): "no
                # basis to act" is not a verdict that the pair is agreeable.
                continue
            if _shared_predicate(str(loser.get("fact") or ""),
                                 str(winner.get("fact") or ""), entity) is None:
                # #4490. The SAME basis question the age branch below asks, on the
                # branch that never asked it. Everything between here and
                # `kind = "confidence"` is a property of the two NUMBERS and of
                # where they came from: the floor, `shared_lineage`,
                # `_unattributed_winner`. None of it asks whether the two rows are
                # about ONE NAMED THING, so a pair whose only semantic link is an
                # `opposing_terms:<a>/<b>` keyword hit reached a planned expiry the
                # moment its confidences differed by `MIN_CONFIDENCE_GAP`. On the
                # 2026-11-21 dry run the only planned action of 40 entities was
                # `Anomaly Detection` `stat-017` ("Anomaly detection flags
                # structural deviations like skipped or late steps in runs
                # reporting success.", 0.85, `projects/lloyd/channel-eval/
                # ai-engineer.md`) expired in favour of `stat-001` ("Anomaly
                # detection in Streaming MCP uses a 30% failure threshold in a
                # 100-event sliding window.", 0.95, `knowledge/ai/streaming-mcp-
                # real-time-agent-monitoring.md`) — a gap of exactly the floor,
                # between a failure-rate threshold inside Streaming MCP and
                # structural-deviation flagging on runs that report success. Both
                # can be true; the only link is the words success/failure.
                #
                # `shared_lineage` cannot save this class, and its ABSENCE is what
                # admits it: the veto fires when the two rows come from one
                # document, and these two come from different ones — so the veto
                # structure let the cross-subsystem coincidence through and spent
                # itself on the same-document re-extractions (830 of 873 pairs that
                # run). Worse direction: `stat-017` is the newest of ten
                # corroborated copies of one claim, so the expiry removed a
                # corroborated claim's latest copy in favour of another system's
                # threshold.
                #
                # A guard on only one of two surfaces is not a guard, and here the
                # class rule fires twice — planner and flag counter, planner and
                # write seam — while this module's own sentence at
                # `_shared_predicate` ("the planner, the flag counter and the write
                # seam all ask exactly that one") was true only of the `created_at`
                # basis until this line.
                #
                # Last of the four refusals, in the same order as
                # `_keyword_only_age_flags`' confidence arm, so a pair declined by
                # the floor, by lineage or by attribution is counted under THAT
                # cause and never also as a withheld basis (#2078's flag list stays
                # one cause per pair).
                continue
            kind = "confidence"
            reason = (f"{trigger}; contradiction detector paired it with "
                      f"{winner.get('fact', '')[:70]!r}; confidence "
                      f"{loser.get('confidence')} < {winner.get('confidence')}")
        else:
            ordered = _loser_by_age(f1, f2)
            if ordered is None:
                continue          # equal confidence, no age basis → leave it
            loser, winner, age_reason = ordered
            # #2078: a keyword-opposition match is a screen, never a sole
            # authority to expire. Everything above this line is a property of
            # the pair's WORDING (`opposing_terms:<a>/<b>`) or of the fact
            # layer's clock, and the two false witnesses this guard was filed
            # from both passed all of it: the TTS pair's older row names no
            # identifier at all, and the Kit/Isaac pair names two DIFFERENT
            # ones (`responsiveDenoising` against `sim.has_gui`, two unrelated
            # subsystems). So the age basis needs something under it that is
            # not the pair's wording: one identifier-shaped predicate token
            # both facts name. Absent it, no action — and the pair is reported
            # in `keyword_only_flags`, where `_keyword_only_age_flags` counts
            # exactly the pairs declining here.
            #
            # `entity` is what makes the token a PREDICATE rather than the
            # subject re-named (#2199): a shared token that is the entity's own
            # name, or a prefix of it or of a known alias, proves only that both
            # rows live in that entity's file.
            shared = _shared_predicate(str(loser.get("fact") or ""),
                                       str(winner.get("fact") or ""), entity)
            if shared is None:
                continue
            kind = "superseded"
            # Same rule on this basis: the trigger that admitted the pair is
            # part of the record, and `MIN_CONFIDENCE_GAP` does not apply here
            # — this pair's basis is write order, not a confidence gap. The
            # token that makes the write order about one named thing is named
            # beside it (#701's rule that an admitted action says what admitted
            # it, now applied to the non-lexical half of the basis too), so a
            # reviewer can reject the co-naming without re-reading both files.
            # EVERY token that survives the entity-name exclusion is named, not
            # one of them: a witness that quietly reported the alphabetically-
            # first member hid the real field behind the entity fragment (#2199).
            reason = f"{trigger}; {age_reason}; {_shared_predicate_reason(shared)}"
        action = {"kind": kind, "entity": entity,
                  "category": loser.get("category"),
                  "loser_fact": loser.get("fact", ""), "loser_id": loser.get("id"),
                  # Where the loser is, not only what it is called. The writer
                  # marks inside this file, which is what turns "one action, one
                  # fact" from an aim the scan may overshoot into a scope. An
                  # action planned against a view that carried no attribution
                  # gets "" and the writer says so rather than guessing.
                  "loser_source_file": loser.get("source_file") or "",
                  # And the same for the WINNER, because a contradiction has two
                  # facts and the loser's own record cannot name the one it lost
                  # to. The plan step computed this record three lines above and
                  # until #1817 let it escape only as prose inside `reason`, which
                  # is why the daily writer's marks carried no
                  # `conflicts_with` field while the nightly count of that field
                  # read `0 of 119,167 fact records`: apply-time had a text and a
                  # sentence, and a trace needs a file and an id.
                  "winner_id": winner.get("id"),
                  "winner_source_file": winner.get("source_file") or "",
                  # Whole, not the 70-character excerpt `reason` carries for the
                  # reader: a trace's `fact` is what a later reader reads instead of
                  # opening the winner's file, and it must be the claim, not a cut.
                  "winner_fact": winner.get("fact", ""),
                  "reason": reason}
        # Dedupe on the fact text, not the id: ids are per-file counters, so
        # `fact-001` in three category files is three different facts and one
        # condemned claim must not silence the other two.
        key = (action["category"], _normalise(action["loser_fact"]))
        if key in planned_against:
            continue
        planned_against.add(key)
        actions.append(action)

    # The class this round narrowed, stated as a number beside the pairs it was
    # computed over (#2078). Read off `actable` — every pair the opposing-terms
    # screen let through — and not off the action loop above, so an entity whose
    # cap filled on its first `max_actions` pairs still reports the keyword-only
    # pairs that sat behind them. With `REQUIRE_OPPOSING_TERMS` on, which is the
    # only shipped setting, every entry here carries an `opposing_terms:*`
    # trigger by construction; flipping that screen off would widen this list to
    # the near-duplicate class as well, which is one more reason it stays on.
    keyword_only_flags = _keyword_only_age_flags(entity, actable)

    return {"entity": entity, "refused": False, "checked": detection.get("checked", 0),
            "contradictions": len(contradictions),
            # The number this mechanism can move, which `fact_entity_recall` is
            # not. That metric scores whether an entity an eval query names wins
            # one of ten ranked fact slots, so retiring one side of a pair leaves
            # the claim retrievable through its twin and the number is
            # bit-identical after a correction — while expiring an entity's
            # best-scoring fact ejects it from the pool and the number drops for
            # a reason that is blast radius, not quality. The pair count over the
            # entities this pass scanned is the loop's own denominator: retiring
            # a superseded claim takes a pair with it, and nothing else moves it.
            #
            # Exactly `len(contradictions)`: one pair, one count. An earlier
            # revision of this line added the near-duplicate count again
            # (`C + (C - actable)`), so a pair the loop declines to touch was
            # counted twice — once as a pair and once as a near-duplicate — and
            # the number named in the field's own comment was not the number in
            # the field. `pairs_after` is computed from this same expression, so
            # the inflation was invisible in the delta and visible only in the
            # absolute count, which is the half anyone reads.
            "pairs_before": len(contradictions),
            # The pairs that reached this loop with an age basis and nothing
            # else (#2078), reported beside that denominator rather than summed
            # into it: a flagged pair is still a contradiction the detector
            # found, and `pairs_before` is the loop's own denominator, so
            # removing them would move the denominator to match the guard and
            # leave nothing to compare a future run against. Each entry names
            # both facts and both timestamps, because the thing an operator has
            # to be able to check is whether the guard's judgement that these
            # two facts are about different things is right.
            "keyword_only_flags": keyword_only_flags,
            # Reported so the near-duplicate class stays visible: it is the
            # auto-capture noise this loop declines to delete, and the reason
            # the metric does not move. A subset of `pairs_before`, never added
            # to it.
            #
            # Counted off the detector's CLASSIFICATION, not off `actable`.
            # Those two sets stopped being the same in #701: an opposing-terms
            # pair can now be declined for a confidence difference below
            # `MIN_CONFIDENCE_GAP`, and such a pair is not a near-duplicate —
            # it was classified as an opposition and left alone for a reason
            # that is a property of the threshold, not of the pair. Deriving the
            # figure from `actable` would have reported the loop's own floor as
            # a count of auto-capture noise.
            "near_duplicates": sum(
                1 for c in contradictions
                if not str(c.get("reason", "")).startswith("opposing_terms")),
            # Exposure and cost, stated separately (#1941). `lineage_pairs` is
            # how many of THIS entity's pairs share an origin — the number that
            # says whether the veto below had anything to bite on.
            # `lineage_withheld` is how many of those the confidence basis was
            # about to act on and did not. The second is the one an action-rate
            # drop is read from; the first is what stops a zero in the second
            # from being read as a clean night, which is the #1348 lesson this
            # item names. Both are per-entity, and a refused entity reports
            # neither, because it was never scanned.
            "lineage_pairs": lineage_pairs, "lineage_withheld": lineage_withheld,
            "actions": actions, "before_active": _active_count(entity),
            # Coverage, stated. `pairs_before` on a `by_category` plan counts the
            # pairs inside each scanned category and nothing across one, and
            # `categories_skipped` names the files that were too large even for a
            # piece of the scan — so an entity scanned in pieces cannot be read as
            # one scanned whole, and neither can be mistaken for the whole-entity
            # refusal, which reports `refused: True` with no scope to name.
            "scan_scope": scan_scope,
            "categories_scanned": categories_scanned,
            "categories_skipped": categories_skipped,
            # The denominator the names need (#3007). `categories_skipped` says
            # which files the bound set aside; these two say how much of the
            # entity that was, over the same per-category read: `facts_total` is
            # `checked` (the facts the detector actually compared) plus
            # `facts_excluded`, so a hub whose 36 scanned facts sit against 992
            # excluded ones can no longer be read as an entity scanned whole and
            # found clean. `before_active` beside it is the index's own count and a
            # different reader of a different tree — deliberately not this total.
            "facts_excluded": facts_excluded,
            "facts_total": detection.get("checked", 0) + facts_excluded,
            # How much of the entity the scan covered is `scan_scope`'s half of
            # this; #3820 adds which facts it was aimed at. Both are needed
            # because a corrections-sourced row can now be small AND pointed: 12
            # facts of a 132-fact hub, chosen by the correction rather than by
            # file size, which is a different claim from the partition's 22 of 132
            # and reads as such in the record.
            "corrections_category": corrections_category,
            # Set only when the named category was over the bound and the scan was
            # its keyword-filtered slice: `keywords:mqtt,broker` or
            # `keywords:mqtt;bounded_at_50_of_56`. Null for an unfiltered scan, so
            # a row is either whole-category or says how it was cut.
            "corrections_filter": corrections_filter,
            "scan_scope_fallback": scan_scope_fallback}


# ── applying a plan (through the existing writers) ───────────────────────────

def _active_count(entity: str | None = None) -> int:
    """Active facts in the index. -1 when the store cannot answer, so a
    missing count is never mistaken for a zero."""
    try:
        return _store().facts_idx.count(entity=entity, active_only=True)
    except Exception:  # noqa: BLE001 - StoreUnavailable and everything the driver raises
        return -1


def _aim_substring(entity: str, action: dict) -> str | None:
    """A substring that identifies exactly one current fact, or None.

    `fact_invalidate` matches case-insensitively over a category file, so a
    prefix is only safe once counted. If the full fact text still matches more
    than one stored fact, the two are indistinguishable to the writer and the
    action is dropped — a plan may not take out a fact it did not condemn, and
    on this tree that is not hypothetical: fact ids are per-file counters
    (`Assistant` has 19 facts sharing id `fact-001`), which is the same
    collateral-damage shape that made `fact_resolve(auto_resolve=true)`
    invalidate 25 facts to change 2.
    """
    target = _normalise(action["loser_fact"])
    if not target:
        return None
    facts = _get_facts_sync(entity, action.get("category")).get("facts") or []
    lowered = [(f.get("fact") or "", (f.get("fact") or "")) for f in facts]
    for length in (_SUBSTRING_LEN, 120, len(action["loser_fact"])):
        probe = action["loser_fact"][:length]
        if not probe.strip():
            continue
        hits = [t for t, _ in lowered if probe.lower() in t.lower()]
        if len(hits) == 1:
            return probe
    return None


def apply_action(action: dict, now_iso: str) -> dict:
    """Retire exactly one condemned fact. Returns the facts it marked.

    One action, one fact — by scope, not by aim. The mark names the FILE the
    plan read the loser in and the writer scans that file only, so a phrase that
    also appears in a sibling category file cannot reach it, and the scan stops
    at the first hit inside the file it does scan.

    What this replaced was a phrase aimed at the whole entity: `_aim_substring`
    picked a prefix unique across the entity and `fact_invalidate` marked
    whatever matched it, so the loop's idea of its own blast radius was the plan
    (`expired_count` came back from a scan of every category file), and the
    guard against over-reach was to halt the entity when `expired_count > 1` —
    which stopped the damage while still reporting the wrong number for it.
    `fact_resolve` selecting losers by bare id is what made that necessary: ids
    count within one file, so 2 planned actions became 25 invalidated facts on
    the live `Assistant` entity (29 active → 4). That selection is now scoped to
    (file, id) too, so this loop's writer and that tool's share one loop again.

    The field carries the reason, per the semantics `facts.py` documents: a
    contradiction pair decided on stored confidence condemns a claim that should
    never have been recorded, so its loser gets `invalid_at`; an ordering pair
    retires a claim that was true and has since been replaced, so its loser gets
    `expired_at`. The first round of this item wrote `expired_at` for both and
    recorded the mismatch as a finding — which is the kind of thing a record can
    say about itself while the code keeps doing the opposite.
    """
    is_confidence = action["kind"] == "confidence"
    if is_confidence:
        field, reason_field = "invalid_at", "invalid_reason"
    else:
        field, reason_field = "expired_at", "expire_reason"
    # The entity travels with the action, so this seam asks the SAME question the
    # planner asked (#2199). Without it the two could disagree on one pair: the
    # plan declines a supersession whose only co-naming is the entity's own name
    # or an alias for it, and a record carrying that same pair would be written
    # here on the strength of the token the plan had just excluded. The question
    # is now `_compare_predicates`, the planner's own function including its value
    # rule (#2310's same-value exclusion, widened by #2366 to every co-named token
    # without a differing value on both sides), so the seam cannot write a pair the
    # plan would not have planned — whichever of the three refusals it is.
    # `if not is_confidence else None`, which is how this read until #4490, was the
    # second open surface of the same class: the planner, the flag counter and this
    # seam were said to "all ask exactly that one" question, and a `kind:
    # "confidence"` record skipped the seam's copy of it entirely — so a
    # hand-assembled or older-revision confidence record wrote unguarded even after
    # the planner learned to ask. One cause, three surfaces (planner, flag counter,
    # write seam), and a guard on one of them is not a guard.
    basis = _compare_predicates(
        str(action.get("loser_fact") or ""),
        str(action.get("winner_fact") or ""),
        str(action.get("entity") or "") or None)
    if basis.witness is None:
        # #2078 at the write seam, not only the plan seam, and for BOTH kinds since
        # #4490. `plan_entity` cannot produce such an action any more, so this
        # refuses the shapes that reach a writer without one: a record written by an
        # older revision and hand-applied later, an action dict assembled by hand, or
        # a plan built against a tree whose guard was not yet deployed. It reads the
        # two FACT TEXTS the action itself carries rather than re-planning, so it
        # asks the same question the planner asked and cannot be talked out of it by
        # the plan that brought the action here. Fails closed on a missing
        # `winner_fact`: no second text, no co-naming, no write — and that sentence,
        # not one naming a co-named token, because with no second text nothing was
        # ever compared. For a confidence action that is a tightening beyond the
        # basis itself: an unattributed view emits no `winner_*` key at all
        # (#1817), so such a record is now refused here rather than written on the
        # bare gap. That is the point of the seam — the number is not the basis.
        clauses = _withheld_clauses(basis)
        return {"expired_count": 0,
                "skipped": (("confidence basis is keyword opposition plus a "
                             "confidence gap only — " if is_confidence else
                             "supersession basis is keyword opposition plus write "
                             "order only — ")
                            + ("; ".join(clauses) if clauses
                               else "no predicate token named by both facts")),
                "field": field, "traces_written": 0, "traces": [], "untraceable": 0}
    aim = _aim_substring(action["entity"], action)
    if aim is None:
        # Same keys as every other return, so a caller summing a run's actions reads a
        # measured zero rather than a missing one it has to guess the meaning of.
        return {"expired_count": 0, "skipped": "no unique match for the condemned fact",
                "field": field, "traces_written": 0, "traces": [], "untraceable": 0}
    entity_dir = _find_entity_dir(action["entity"])
    if entity_dir is None:
        return {"expired_count": 0, "skipped": "entity directory not found"}
    # Two writers stamp contradiction-loser semantics onto `invalid_at`, and only one
    # of them left a trace: `facts._fact_resolve_apply` (the MCP tool, no automated
    # caller) marks by (file, id) and passes `extra_fields`, while this daily loop
    # marked the same field through a text match with no extras at all, so its losers
    # were unanswerable and the nightly `conflicts_with` count stayed blind to the
    # only writer that runs. A `superseded` action is a different judgment — write
    # order, not a contradiction — so it keeps `expired_at`/`expire_reason` and gains
    # no trace. #1817 closes the gap by making the confidence route aim by identity,
    # the route that can carry one.
    # The attribution is relative to FACTS_ROOT (`Entity/Entity-usage.md`), so
    # it resolves against the root — joining it to the entity dir would name a
    # path one level too deep and match nothing.
    scope = ([FACTS_ROOT / action["loser_source_file"]]
             if action.get("loser_source_file")
             else list(entity_dir.glob("*.md")))
    # #1817: a `confidence` action whose loser carries an attribution is aimed by
    # (file, id) — the one route `_apply_fact_marks` will attach an extra field on
    # (`facts.py`, `if how == "identity" and extra:`, a documented restriction this
    # change honours rather than widens). The trace is built BEFORE the call and
    # travels inside the same atomic write as the mark: mark-then-field could leave a
    # trace naming a winner on a fact whose mark then failed, and a mark with no trace
    # is the state #1817 was filed to end. A `superseded` action, and a `confidence`
    # loser planned against a view that carried no file, keep the text route exactly
    # as before — re-aiming an id-less action at the WINNER's file could stamp the
    # winner invalid by text match, which costs more than the trace it would buy.
    key = None
    if is_confidence and action.get("loser_id") and action.get("loser_source_file"):
        key = (action["loser_source_file"], action["loser_id"])
    trace = _confidence_trace(action) if (is_confidence and key) else None
    reason = f"improve {action['kind']}: {action['reason']}"
    marks = {key: [reason]} if key else {}
    extras = {key: {_CONTRADICTION_TRACE: trace}} if trace else None
    applied = _apply_fact_marks(
        marks, scope,
        field=field, stamp=now_iso, reason_field=reason_field,
        text_matches=None if key else {aim.lower(): ("phrase", reason)},
        stop_after_first=True, extra_fields=extras)
    if applied["marked"] == 0 and applied["unapplied"]:
        # The accounting keys travel with EVERY return, including this one: a caller
        # summing `traces_written` across a run's actions must not read a missing key
        # as a zero it never measured, and an action that marked nothing has by
        # definition written no trace and condemned nothing it cannot name.
        return {"expired_count": 0, "field": field, "traces_written": 0,
                "traces": [], "untraceable": 0,
                "error": str(applied["unapplied"][0]["reason"])}
    # Counted from what the write REPORTS, not from what was asked for, which is how
    # `_fact_resolve_apply` counts its own (`traces_written = sum(... if key in
    # traces)`, over `matched_facts`): an already-invalid fact lands in
    # `already_marked` instead of `matched_facts` and gets no second trace, and an
    # action that marked nothing has an empty `matched_facts`, so a rerun over one
    # pair cannot inflate the nightly figure that reads this field.
    # The record this action aimed, that the writer says it touched: the same test
    # `_fact_resolve_apply:906-907` applies (`key in traces` over `matched_facts`), made
    # per-record because this writer has exactly one key. A rerun lands the loser in
    # `already_marked` instead, so it contributes nothing, and a report that names some
    # other record cannot raise the count either — which keeps `len(traces) ==
    # traces_written` true, the invariant a caller has to be able to rely on when it
    # sums these across a run.
    traces_written = (1 if trace is not None and key is not None and any(
        (m.get("file"), m.get("id")) == (str(key[0]), str(key[1]))
        for m in applied["matched_facts"]) else 0)
    return {"expired_count": applied["marked"], "field": field,
            # What the nightly line counts, per action. The counter sums these, so the
            # figure in the report and the figure in this run record are one
            # measurement of one store rather than two claims about it.
            "traces_written": traces_written,
            "traces": ([trace] if traces_written else []),
            # The #1817 name for the same fact as `_fact_resolve_apply`'s
            # `untraceable`: a confidence pair that marked something but cannot name
            # its winner is counted here, not silently absent from `traces_written`.
            "untraceable": (1 if (is_confidence and trace is None
                                  and applied["marked"]) else 0),
            "marked": applied["matched_facts"]}


def _confidence_trace(action: dict) -> dict | None:
    """The `conflicts_with` record for one planned `confidence` action, or None.

    Rebuilds the winner as a fact view from the three keys the plan step now carries
    (`winner_source_file`, `winner_id`, `winner_fact`) and hands it to
    `facts._contradiction_trace`, the function that produced the record before — so
    there is still exactly ONE builder of this shape in the tree, and the two writers
    cannot drift into two spellings of a resolution.

    None is the caller's `untraceable` case, and it is reached the same way
    `_fact_resolve_apply:888-890` reaches it: a winner with neither a file nor an id
    cannot be pointed at, and a trace naming nothing would be a record asserting a
    resolution nobody can check. It is NOT an empty-string file — `_aim_identity`'s
    spelling of that pair is a mark aimed at a directory, which is a bug, not a gap.
    """
    # Both halves or neither, which is `fact_identity`'s rule (`facts.py:296-300`
    # returns None unless id AND source_file are present): an id with no file names
    # every fact sharing that per-file counter, so it is not an address (#874).
    if not (action.get("winner_source_file") and action.get("winner_id")):
        return None
    return _contradiction_trace(
        {"source_file": action.get("winner_source_file"),
         "id": action.get("winner_id"),
         "fact": action.get("winner_fact")},
        action["entity"], action.get("reason", ""), "")


def _recall_detail(records: list[dict], summary: dict,
                   run_config: dict | None = None) -> dict:
    """The evidence behind the score, from what `run_eval` already returned.

    The record used to keep only `fact_entity_recall_avg` and discard the
    per-query rows, so two apply runs that expired 24 and 8 facts both reported
    a bare 0.375 and the artifact could not say whether the eval ran, how many
    queries answered, or which entity moved (#702). A per-query
    `fact_entity_recall` of None is a query with no expected entities — not
    run, not zero — and stays None here; `queries_answered` counts the rest.

    `run_config` is the same argument for the other half of the question: a score
    that names no knobs cannot be compared with next month's, and #843, #1000 and
    #1486 all moved a knob this scorer reads (`RECALL_SEED_TOP_K` 5→10, the
    `expand_graph` parity field, semantic seeding) while this record's shape stayed
    identical. It is `eval/run_eval.py::build_run_config`'s own dict, passed in by
    `_fact_entity_recall_detail` — this function never derives it, so there is one
    builder of the shape in the tree and the two artifacts cannot drift into two
    spellings of one configuration. A caller that ran the scorer passes the dict it
    ran with; None is a detail nobody should be reading a score out of, which is why
    the measured path returns no score at all rather than one whose arm it cannot
    name.
    """
    per_query = [{"id": r.get("id"),
                  "fact_entity_recall": (r.get("scoring") or {}).get("fact_entity_recall"),
                  "fact_entities_matched": list((r.get("scoring") or {}).get("fact_entities_matched") or []),
                  "expected_entities": list((r.get("expected") or {}).get("entities") or []),
                  "error": r.get("error")}
                 for r in records]
    return {"score": round(summary["overall"]["fact_entity_recall_avg"], 4),
            "queries": len(records),
            "queries_answered": sum(1 for q in per_query if q["fact_entity_recall"] is not None),
            "errors": int(summary["overall"].get("errors") or 0),
            "per_query": per_query,
            # Beside the score it describes, so the artifact that the apply-mode
            # decision is argued from can be asked which arm produced this number
            # without re-running anything (#3009).
            "run_config": run_config}


def _fact_entity_recall(limit: int = 20) -> float | None:
    """`_fact_entity_recall_detail`'s score alone — the CLI's before-value and
    the shape every reader of the metric had before the detail was kept."""
    detail = _fact_entity_recall_detail(limit)
    return None if detail is None else detail["score"]


def _load_run_eval():
    """`eval/run_eval.py` loaded by path, because it is a script and not a package.

    A function rather than the four inline lines it replaces because it is the one
    boundary between this pass and a retrieval run: a reader that wants to see which
    configuration crosses it — as `tests/test_memory_improvement.py` now does — has
    to be able to stand at the seam instead of patching `importlib`.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "lloyd_run_eval", LLOYD_HOME / "eval" / "run_eval.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _note_eval_refusal(status_out: dict | None, reason: str) -> None:
    """Put the arm's refusal reason where the CALLER can still see it (#3008).

    Every None path in `_fact_entity_recall_detail` already knows its reason —
    it logs one — but a `logger.warning` is gone by the time anyone reads a
    record, and the null pair it left behind was byte-identical to a pass that
    never asked for the eval. The operation hands a dict in; the sentinel
    (None) stays and the reason is quoted into the artefact beside it, the
    shape `store_ok`/`store_error` (#1383) and `writes_refused_reason` (#1654)
    established in this same record.
    """
    if status_out is not None:
        status_out["reason"] = reason


def _fact_entity_recall_detail(limit: int = 20,
                               status_out: dict | None = None) -> dict | None:
    """Score the live fact tree with the eval's own scorer, on production knobs.

    `eval/run_eval.py` is a script, not a package, so it is loaded by path. Two
    traps, both documented in that file and both hit here on the first try:

      * `run_eval()`'s **signature** defaults are production's, because they are
        the same `agent_mcp.vault.RECALL_*` constants its argparse defaults use
        (#498). They used to be restated literals, and one of them —
        `rerank_alpha=0.5` against production's 0.3 — was stale, so calling
        `run_eval(queries)` directly measured a configuration nothing serves;
        this function's first version reported such a number. Every knob is now
        taken from `build_parser()`'s own defaults and passed explicitly, so the
        measurement never depends on the pinning test holding and the record's
        `run_config` is stamped from the same namespace the call was made with
        (#3009). `expand_graph=True` is the one knob deliberately
        not production's (the eval runs the graph leg expanded; #1000 owns that
        claim), and it is what `expand_graph_matches_production` says so.
      * the corpus underneath must be readable. Measured rather than assumed:
        a failure to score returns None, not 0.0.

    Returns None when it could not be measured, so "did not run" can never be
    read as "measured zero"; otherwise `_recall_detail`'s dict — the score with
    the query count, how many answered, and the per-query hits behind it.

    `status_out`, when the caller hands one in, receives the reason for a None
    under key `reason` (#3008), so the improvement record can say WHICH state
    its null pair is in instead of leaving four of them — never asked, queries
    errored, fact leg read nothing, arm raised — to one byte-identical shape.
    See `_note_eval_refusal` for why the log line is not the answer.
    """
    try:
        import yaml

        module = _load_run_eval()
        queries = (yaml.safe_load(
            (LLOYD_HOME / "eval" / "vault_recall_queries.yaml").read_text()) or {}).get("queries") or []
        # One namespace for the measurement and for the claim about it (#3009).
        # `build_parser()`'s defaults ARE the live `RECALL_*` constants — that is
        # #498's fix living inside `run_eval.py` — so parsing no arguments yields the
        # arm that script's own CLI would run. Every knob it names is then passed
        # explicitly, which used to stop at five: `seed_top_k` and `djev_rerank` were
        # left to `run_eval`'s signature defaults, correct by silence and invisible
        # in the record, so a move of either redefined the metric while the record
        # shape stayed byte-identical. Passing them is a no-op against the same
        # constants and is what lets `build_run_config(args)` below describe THIS run
        # rather than today's constants. `expand_graph` is the one deliberate
        # divergence from production, and it is the parser's default too: the eval
        # scores the graph leg expanded on purpose (#1000), and says so in
        # `expand_graph_matches_production` rather than in the parity flag.
        args = module.build_parser().parse_args([])
        knobs = {"expand_graph": not args.no_graph,
                 "graph_rerank": args.graph_rerank,
                 "rerank_alpha": args.alpha,
                 "graph_top_k": args.graph_top_k,
                 "graph_hops": args.graph_hops,
                 "seed_top_k": args.seed_top_k,
                 "djev_rerank": args.djev_rerank,
                 "djev_rerank_top": args.djev_rerank_top,
                 "report_dups": not args.no_dup_metrics,
                 "collapse_dups": args.collapse_dups}
        # Built before the run, not after it: if the arm cannot be named, the honest
        # answer is no score at all (the handler below returns None), not a number
        # whose configuration is discovered only if the retrieval happens to finish.
        run_config = module.build_run_config(args)
        records = module.run_eval(queries[:limit], limit=limit, **knobs)
        summary = module.summarize(records)
        if summary["overall"]["errors"]:
            logger.warning("improve: %d eval queries errored; not reporting the metric",
                           summary["overall"]["errors"])
            _note_eval_refusal(
                status_out,
                f"{summary['overall']['errors']} of {len(records)} eval queries "
                "errored; not reporting the metric")
            return None
        if summary["overall"]["fact_entity_recall_avg"] is None:
            # #1250 clause 3, and the reason this is not the last consumer to
            # teach: clause 3 makes `run_eval`'s OWN WRITER record null instead of
            # 0.0, and a `round()` of that raises `TypeError: type NoneType
            # doesn't define __round__` — which this function's blanket handler
            # below reported as "fact_entity_recall could not be measured: …",
            # discarding the real reason (the leg read nothing) inside a message
            # that reads like a broken harness. Testing for null before the
            # `round()`, and asking the shared `fact_leg_read_nothing` why, names
            # the real condition in the log — the same words the eval artifact's
            # own warning uses. A null metric is a non-measurement, and this
            # function returns null for one; a null it cannot explain is raised
            # rather than rounded, so it cannot silently become a 0.0.
            if module.fact_leg_read_nothing(records, module._corpus_provenance()):
                logger.warning(
                    "improve: the fact leg read nothing while the store indexes facts; "
                    "fact_entity_recall is not a measurement here — reporting None, not 0.0")
                _note_eval_refusal(
                    status_out,
                    "the fact leg read nothing while the store indexes facts; "
                    "fact_entity_recall is not a measurement here")
                return None
            raise TypeError("fact_entity_recall_avg is null but the fact leg measured "
                            "facts — run_eval nulled it for a reason this reader cannot see")
        return _recall_detail(records, summary, run_config)
    except Exception as exc:  # noqa: BLE001 - a metric that cannot run is not a zero
        logger.warning("improve: fact_entity_recall could not be measured: %s", exc)
        # The quote is `str(exc)`, not just the class: #1250's whole complaint
        # was this handler swallowing the `TypeError` text and reporting a
        # generic anomaly. The record gets the same words the log got.
        _note_eval_refusal(status_out,
                           f"fact_entity_recall could not be measured: {exc}")
        return None


# ── what a record has to say about itself (#700) ─────────────────────────────

def run_provenance() -> dict:
    """Which fact tree, which store and which commit this pass is acting on.

    `RECORD_DIR` is code-relative, while the tree and the store are
    env-overridable (`LLOYD_FACTS_ROOT`, `LLOYD_KG_DB` in `app.paths`). So code
    aimed at a copy wrote a byte-shape-identical record into the live audit
    trail: five `--apply` records from 2026-09-09 report 32 expirations that
    never reached the live knowledge graph — all 32 condemned facts are still
    active, and `facts_idx` holds no row stamped 09-09 — and nothing in the
    JSON said which store they described. A deletion loop's audit trail must not
    be able to look like a deletion that did not happen.

    `isolated` is what separates the two readings, and it compares against the
    BUILT-IN defaults (`VAULT_FACTS_ROOT_DEFAULT`, `VAULT_KG_DB_DEFAULT`), not
    against `VAULT_FACTS_ROOT`/`VAULT_KG_DB`: those are precisely the constants
    the environment moves, so a run checked against them would report a redirected
    copy as production. The commit is read from the tree the CODE runs from
    (`LLOYD_HOME`), which is also what distinguishes a worktree run from a live
    one; `app.gitinfo.head_commit` returns None rather than raising, so the key
    is stamped `"unknown"` rather than going missing.
    """
    facts_root = Path(FACTS_ROOT)
    try:
        kg_db = Path(_store().path)
    except Exception:  # noqa: BLE001 - StoreUnavailable and anything the driver raises
        # Name the file it would have written, rather than losing the key.
        kg_db = Path(_paths.VAULT_KG_DB)
    isolated = (facts_root.resolve() != Path(_paths.VAULT_FACTS_ROOT_DEFAULT).resolve()
                or kg_db.resolve() != Path(_paths.VAULT_KG_DB_DEFAULT).resolve())
    return {
        "facts_root": str(facts_root),
        "kg_db": str(kg_db),
        "git_head": _head_commit(LLOYD_HOME) or "unknown",
        "isolated": bool(isolated),
    }


# ── the operation ────────────────────────────────────────────────────────────

def run_improvement(apply: bool = False, sources=("corrections", "drift"),
                    entities=None, days: int = DRIFT_WINDOW_DAYS,
                    corrections_days: int = CORRECTIONS_WINDOW_DAYS,
                    limit: int = 40, report_eval: bool = False,
                    eval_limit: int = 20, record: bool = True,
                    max_actions: int = MAX_ACTIONS_PER_RUN) -> dict:
    """One improvement pass. Dry-run unless `apply=True`.

    `days` is the drift window and `corrections_days` the corrections window
    (default `CORRECTIONS_WINDOW_DAYS`); both are threaded to the reader that
    consults them, and the record reports the corrections window it ran with as
    `corrections_window_days` so a zero in the record is reproducible.

    `report_eval` scores the fact tree and rides the score in the record, and
    `--report-eval` is an apply-time operator act (#3008): the only shipped
    invocation — task #84's nightly, `--limit 40 --days 3` per
    `skills/fact-improvement/SKILL.md` — never passes it, so the fleet never
    takes this score. The standing daily measurement of `fact_entity_recall`
    is autonomy task #82's arm (`retrieval-eval`, writing
    `summary.overall.fact_entity_recall_avg` to
    `~/lloyd-data/eval/baselines/nightly-*.json`), not this flag. Whether a
    pass never asked, measured, or asked and failed is stated by the record's
    own `fact_entity_recall_status` / `fact_entity_recall_status_reason`,
    beside the null pair they explain (#702 keeps its spelling). #376's bar —
    a change which cannot move that metric is not this feature — is read from
    #82's arm, not from a pass that did not score.
    """
    started = datetime.datetime.now(datetime.timezone.utc)
    now_iso = started.isoformat()
    # ONE probe sets the store verdict (#1383): the flag and the error text
    # the record carries below must come from the same read, so the record
    # cannot be silent about a store this pass consulted.
    store_verdict = _store_probe()
    before = _active_count()

    if entities:
        signals = [{"entity": e, "source": "explicit", "evidence": "named by caller"}
                   for e in entities]
        tally = {"drift_candidates_total": None, **_drift_tally(None)}
    else:
        signals, tally = _collect_signals(sources=sources, days=days, limit=limit,
                                          corrections_days=corrections_days)

    # #1654: the store verdict gates the WRITES, not the plan. Everything this
    # pass reads from a dead store comes back as a sentinel (-1, {}), and the
    # apply path never touches the store at all — `apply_action` stamps
    # `expired_at`/`invalid_at` into the MARKDOWN fact files under FACTS_ROOT and
    # aims through `_get_facts_sync`, which is the markdown read path too. So
    # before this an `--apply` run during a store outage retired facts anyway and
    # then reported `actions_taken` beside `before_active: -1`: a record that
    # cannot show what it deleted, over an index still serving those facts as
    # active until a rebuild. Only an explicit `store_ok: False` refuses, so this
    # is an outage gate and not an unconditional stop. The dry run is deliberately
    # NOT gated (#1383): a pass that cannot see the graph must still be able to
    # say what it would do, and the wrapper's exit 2 stays reachable.
    writes_refused = bool(apply) and store_verdict.get("store_ok") is False
    apply_writes = bool(apply) and not writes_refused

    planned = taken = 0
    per_entity: list[dict] = []
    budget = max_actions
    for signal in signals:
        entity = signal["entity"]
        try:
            # The signal travels with the entity (#3820): the only thing that can
            # scope a scan on an over-bound entity to the facts a human correction
            # named is the correction itself, and until now the planner saw the
            # entity's name and nothing else, so it chose the scan purely from the
            # detector's refusal. A caller-named entity (`--entity`) passes None and
            # gets the same whole-entity-then-partition path it always got.
            plan = plan_entity(entity, signal=signal)
        except Exception as exc:  # noqa: BLE001 - one bad entity must not stop the run
            per_entity.append({"entity": entity, "error": str(exc)})
            continue
        # A refused entity was never scanned, so its pair counts are null, not
        # 0 (#702): `contradictions: 0, refused: true` was byte-identical to a
        # scanned-and-clean entity once the flag was overlooked, and the seven
        # god-nodes a night that read that way held 1,048 unscanned facts.
        # `checked` (the facts the detector saw) and `skipped_reason` (its own
        # hint) come off the plan, which had carried both since #1251 while the
        # copy here dropped them.
        entry = {"entity": entity, "signal": signal["source"],
                 "contradictions": None if plan["refused"] else plan["contradictions"],
                 "near_duplicates": None if plan["refused"] else plan.get("near_duplicates", 0),
                 # Null for a refused entity for the same #702 reason as
                 # `near_duplicates`: it was never scanned, so its lineage is
                 # unknown, not clean.
                 "lineage_pairs": None if plan["refused"] else plan.get("lineage_pairs", 0),
                 "lineage_withheld": None if plan["refused"] else plan.get("lineage_withheld", 0),
                 "refused": plan["refused"],
                 "checked": plan.get("checked", 0),
                 # The facts the pair counts were computed over, and the facts
                 # they were not (#3007). Both sit on this row beside `checked` and
                 # `pairs_before`, so one row read out of the nightly JSON shows
                 # its own numerator and denominator and a 27%-covered hub stops
                 # reading as a clean entity. `facts_excluded` is the plan's, from
                 # the same per-category read that produced `categories_skipped`
                 # below it — never a store count, which the row already carries
                 # separately as `before_active`. On a refused row `checked` is the
                 # size of the read that was NOT scanned, so `facts_excluded`
                 # repeats it and nothing counts as scanned; that inversion is why
                 # the CLI's aggregate fraction skips refused rows rather than
                 # dividing by them.
                 "facts_excluded": plan.get("facts_excluded", 0),
                 "facts_total": plan.get("facts_total", 0),
                 "skipped_reason": plan.get("skipped_reason") if plan["refused"] else None,
                 # Coverage, carried from the plan. `refused: False` stopped
                 # meaning "scanned whole" the moment an over-bound entity could
                 # be scanned in category-sized pieces, so the record has to say
                 # which it got — `scan_scope` is `entity` or `by_category`, and
                 # `categories_skipped` names the categories too large even for a
                 # piece. Without these two the record's own refusal flag becomes
                 # ambiguous, which is the one thing it cannot afford.
                 "scan_scope": plan.get("scan_scope"),
                 "categories_skipped": plan.get("categories_skipped", []),
                 # #3820: which slice a corrections signal was checked against,
                 # and why not, so the human-feedback half of the pass is readable
                 # from the record alone. `corrections_category` is the ONE
                 # category the detector compared when the correction's own
                 # evidence resolved to it; null when it did not, including when
                 # the evidence named a category the bound will not scan — that
                 # case names the category inside the reason instead, so this key
                 # never claims a scan that did not happen.
                 # `scan_scope_fallback` is the reason the narrowed scan did not
                 # run, and it is what distinguishes "the correction's facts were
                 # compared" from "the correction was routed to whichever small
                 # files existed", which is the condition this item was filed for.
                 "corrections_category": plan.get("corrections_category"),
                 # #4067: how a named category was cut down to what the correction
                 # could actually reach. `corrections_category` names the file and
                 # this names the slice of it, so a 4-of-57 read on a 57-fact
                 # category of a 132-fact hub is legible from the row alone. Since
                 # #4679 it does a second job on the no-category path, where no
                 # `corrections_category` will ever appear: a row carrying
                 # `scan_scope_fallback: corrections_evidence_names_no_category` AND a
                 # non-null filter compared the correction's keyword slice of the
                 # over-bound categories, while the same fallback with a NULL filter
                 # is the old partition-only row. Those two rows were otherwise
                 # byte-identical, which is how 14 straight nights of `checked: 56` on
                 # `Alan` read as a hub checked and found clean.
                 "corrections_filter": plan.get("corrections_filter"),
                 "scan_scope_fallback": plan.get("scan_scope_fallback"),
                 # The loop's own denominator, before its writes. `pairs_after`
                 # is measured the same way after them.
                 "pairs_before": plan.get("pairs_before", 0),
                 # The #2078 class, per entity, beside that denominator. Null for
                 # a refused entity on the same #702 reasoning as
                 # `lineage_pairs`: it was never scanned, so how many of its
                 # pairs rested on keyword-plus-write-order alone is unknown, not
                 # zero. A `planned: 0` night is otherwise indistinguishable from
                 # one where the guard refused everything it saw — which is the
                 # exact shape #1348 and #1941 each had to be filed for.
                 "keyword_only_flags": (None if plan["refused"]
                                        else plan.get("keyword_only_flags", [])),
                 "planned": len(plan["actions"]), "taken": 0, "actions": []}
        planned += len(plan["actions"])
        if apply_writes:
            for action in plan["actions"]:
                if budget <= 0:
                    entry["stopped"] = RUN_BUDGET_STOP
                    break
                result = apply_action(action, now_iso)
                changed = int(result.get("expired_count") or 0)
                # One action, at most one fact. `stop_after_first=True` caps the
                # text route at ONE MARK PER FILE, not per action: the scope is
                # every category file of the entity whenever the loser carries no
                # attribution (`loser_source_file` empty), so a phrase shared by
                # facts in two of those files marks one in each. The `(file, id)`
                # identity route is the capped one and cannot reach 2. Either
                # way a count above 1 means the writer over-reached, so the run
                # reports it and stops rather than continuing to delete — and
                # `scripts/memory/fact-improvement.py` now exits 4 on this value
                # instead of reporting the halted apply as a clean run (#3006).
                if changed > 1:
                    entry["actions"].append({
                        "kind": action["kind"], "loser_fact": action["loser_fact"][:90],
                        "reason": action["reason"], "applied": False, "changed": changed,
                        "error": f"writer expired {changed} facts for one action; run halted for this entity"})
                    entry["stopped"] = BLAST_RADIUS_HALT
                    budget = 0
                    break
                taken += changed
                budget -= 1
                entry["actions"].append({
                    "kind": action["kind"], "loser_fact": action["loser_fact"][:90],
                    "reason": action["reason"], "applied": changed > 0,
                    "changed": changed, "error": result.get("error"),
                    "skipped": result.get("skipped"),
                })
            entry["taken"] = sum(a["changed"] for a in entry["actions"] if a.get("applied"))
            # Re-measure the pair count with the same detector that produced
            # `pairs_before`, after the writes. Only where something was applied:
            # a pass that wrote nothing changed nothing, and re-planning every
            # entity would double the pass for a number it can predict.
            # Re-planned with the SAME signal (#3820), because the re-plan has to
            # be measured at the scope `pairs_before` was measured at: #1941
            # already condemned a delta whose two sides had different scopes, and
            # a corrections-narrowed `pairs_before` (12 facts of a hub) beside a
            # partition-scope `pairs_after` (22) would print a pair-count move that
            # is the scope changing and nothing else.
            entry["pairs_after"] = (plan_entity(entity, signal=signal).get("pairs_before", 0)
                                    if entry["taken"] else entry["pairs_before"])
        else:
            # A plan-mode pass that reports only a count is not a plan. List
            # what it would do, with the reason, so an operator can read the
            # judgement before trusting it with `apply`. An apply pass refused by
            # an unreadable store (#1654) lands here too, and the same list is
            # the honest entry for it: asked to write, wrote nothing.
            entry["actions"] = [{"kind": a["kind"], "loser_fact": a["loser_fact"][:90],
                                 "reason": a["reason"], "planned": True, "applied": False}
                                for a in plan["actions"]]
            # Nothing was written, so nothing moved. Stated rather than absent,
            # because a missing before/after field is how a flat metric first
            # looked like an unchanged tree.
            entry["pairs_after"] = entry["pairs_before"]
        entry["before_active"] = plan.get("before_active", -1)
        entry["after_active"] = (_active_count(entity) if apply_writes
                                 else entry["before_active"])
        per_entity.append(entry)

    after = _active_count()
    # ONE call sets the eval verdict (#3008), on #1383's store-probe rule: the
    # status the record states and the reason it quotes must come from the same
    # read, so the artefact cannot name a state some other attempt produced.
    eval_verdict: dict = {}
    recall = (_fact_entity_recall_detail(eval_limit, status_out=eval_verdict)
              if report_eval else None)
    record_obj = {
        "ran_at": now_iso,
        "apply": bool(apply),
        # `store_ok` / `store_error` (#1383): whether the store the -1 counts
        # below were supposed to come from was readable at all. The sentinels
        # are kept (a missing count is not a zero), so the record is the only
        # place the two readings part ways.
        **store_verdict,
        # `writes_refused_reason` (#1654): why an APPLY pass took no writes.
        # `actions_taken: 0` cannot say it on its own — that is also what a clean
        # tree reports — so the refused pass quotes the probe's own error, which
        # is the only text naming the store it could not open (class + path).
        # Null otherwise, including for a dry run: a pass that was never asked to
        # write has no refusal to explain.
        "writes_refused_reason": (
            f"apply refused, knowledge-graph store unreadable: "
            f"{store_verdict.get('store_error')}" if writes_refused else None),
        # `facts_root`, `kg_db`, `git_head`, `isolated` (#700): which tree and
        # which store the counts below describe, and which code produced them.
        **run_provenance(),
        "sources": list(sources) if not entities else ["explicit"],
        "days": days,
        "signals": len(signals),
        # The size of the pool `signals` was selected from (#699). Without it a
        # record's `actions_planned: 0` reads as a verdict on the tree when it
        # is a verdict on a slice; with it, scanned-over-total is computable
        # from this JSON alone. None = drift was not consulted (explicit
        # entities, or `--sources corrections`).
        "drift_candidates_total": tally["drift_candidates_total"],
        # What that pool is a share of (#1461). `drift_corpus_total` is every
        # entity dir walked and `drift_pool_fraction` the pool over it, so a
        # pool that IS the corpus (a rebuild re-stamped every row) reads as
        # `drift_status: sweep`, and an empty one as `stale` with the newest
        # fact's date — the drift twin of `corrections_stale_since`.
        "drift_corpus_total": tally["drift_corpus_total"],
        "drift_pool_fraction": tally["drift_pool_fraction"],
        "drift_status": tally["drift_status"],
        "drift_newest_fact": tally["drift_newest_fact"],
        "drift_undated_dirs": tally["drift_undated_dirs"],
        "drift_window_days": tally["drift_window_days"],
        "entities": [s["entity"] for s in signals],
        "actions_planned": planned,
        "actions_taken": taken,
        # What the shared-lineage veto cost this run (#1941), over the entities
        # it scanned. `actions_planned` alone cannot tell a quiet night from a
        # vetoed one: this pass already has two refusals that leave no mark on
        # any field (#1348's pass "reported every entity and planned nothing" and
        # read as healthy), so a third that also removed most of the actions, and
        # said nothing, would be invisible from the record. `lineage_pairs` is the
        # exposure beside it — a withheld of 0 over an exposure of 0 is "nothing
        # to withhold", a withheld of 0 over an exposure of 40 is the veto doing
        # its work somewhere the confidence basis never reached. `or 0` because a
        # refused entity carries null here and its unknowns are not counted.
        "lineage_pairs": sum(e.get("lineage_pairs") or 0 for e in per_entity),
        "lineage_withheld_pairs": sum(e.get("lineage_withheld") or 0
                                      for e in per_entity),
        "before_active": before,
        "after_active": after,
        "delta_active": (after - before) if after >= 0 and before >= 0 else None,
        "per_entity": per_entity,
        # The pass's acceptance number: contradiction+near-duplicate pairs over
        # the entities it scanned, before and after its own writes. A retired
        # superseded claim takes a pair with it, so this moves when the loop
        # works — which is exactly what `fact_entity_recall`, kept below for
        # continuity, does not: see the comment on `pairs_before` in plan_entity.
        "pairs_before": sum(e.get("pairs_before", 0) for e in per_entity),
        "pairs_after": sum(e.get("pairs_after", 0) for e in per_entity),
        # Every pair this pass declined to expire because its only basis was a
        # keyword opposition plus `created_at` order (#2078), flattened across
        # the entities scanned and named by entity. The pass-level `planned`
        # count cannot tell a quiet night from a guarded one, and this is the
        # third refusal the loop has made that leaves `actions_planned` at zero
        # either way (#1348's attribution guard, #1941's lineage veto, this):
        # `lineage_withheld_pairs` above is the same statement for the
        # confidence basis, and its absence here is what made a 2-action night
        # read as a 2-action night rather than as a 2-of-4 night. `len()`, not a
        # count field, because the list is what names the pairs and a second
        # number beside it could be computed from a different set than the one
        # an operator is reading.
        "keyword_only_flags": [f for e in per_entity
                               for f in (e.get("keyword_only_flags") or [])],
        "fact_entity_recall": None if recall is None else recall["score"],
        # The evidence behind that number, or None when no score was measured.
        # Null stays the spelling of "not measured" on both keys (#702, pinned
        # at tests/test_memory_improvement.py:1589-1591); what the null MEANS
        # is now stated beside it, not only in a `logger.warning` gone by the
        # time anyone reads this file (#3008).
        "fact_entity_recall_detail": recall,
        # Four states produced that null pair — the caller never asked (every
        # nightly pass; `report_eval=False`), eval queries errored, the fact
        # leg read nothing, or the arm raised — and the record could not name
        # one. It now states which it is, and for asked-and-failed quotes the
        # cause the log held alone: sentinel kept AND reason quoted in the same
        # record, the shape `store_ok`/`store_error` (#1383) and
        # `writes_refused_reason` (#1654) established. A pass that was never
        # asked has no refusal to explain, so its reason is null exactly as
        # #1654's is for a dry run.
        "fact_entity_recall_status": (
            "not_requested" if not report_eval
            else "measured" if recall is not None
            else "requested_not_measured"),
        "fact_entity_recall_status_reason": (
            (eval_verdict.get("reason")
             or "the eval arm returned no score and recorded no reason")
            if report_eval and recall is None else None),
        # Name the file the signals came from, not the one that was compiled in
        # first. Before this the field was `str(CORRECTIONS_PATH)` unconditionally,
        # so a record that had read USER.md still reported `memory/corrections.md`
        # and a reader could not tell a live log from a four-month-old one.
        "corrections_path": (last_corrections_read()["paths_yielding_signals"][0]
                             if last_corrections_read()["paths_yielding_signals"]
                             else None),
        "corrections_paths_read": sorted(last_corrections_read()["sources"]),
        "corrections_status": last_corrections_read()["status"],
        # `corrections_status: no_entries_in_window` says the window emptied a
        # log; these two keys say which date it stopped hearing from the
        # operator and how wide the window was that decided it. Without the
        # date, "0 corrections" from a dead channel and "0 corrections" from a
        # quiet fortnight are one record, and #125's rate-over-time metric
        # reads the dead one as a calm week. `corrections_window_days` is the
        # window the read used, not the constant it defaulted from, so a run
        # that overrode it is reproducible from its own record.
        "corrections_stale_since": last_corrections_read()["stale_since"],
        "corrections_window_days": last_corrections_read()["window_days"],
        "corrections_newest_entry": last_corrections_read()["newest_entry"],
        # `fallback_date`/`fallback_origin`/`fallback_admitted` (#2198) so the record
        # itself answers "were this log's undated entries placed, on what date, and
        # how many of them?" — the owed ruling on whether standing corrections ever
        # resolve to a useful signal is made from these records, and a fallback that
        # reached the signals but not the record could not be ruled on at all.
        # `newest_entry` goes per source as well as read-level (#2789) because the
        # CLI now prints one line per source, and a line that says "stale since"
        # has to name the date THAT log holds. Read-level `corrections_stale_since`
        # is the max over stale logs, which with three logs of different vintages
        # states one file's age for all three — the aggregate the item's clause 4
        # is about.
        "corrections_sources": {p: {"status": i["status"], "entries": i["entries"],
                                    "in_window": i["in_window"],
                                    "outside_window": i["outside_window"],
                                    "undated": i["undated"], "signals": i["signals"],
                                    "newest_entry": i["newest_entry"],
                                    "fallback_date": i["fallback_date"],
                                    "fallback_origin": i["fallback_origin"],
                                    "fallback_admitted": i["fallback_admitted"],
                                    # The tag census of #4681, published rather than left
                                    # in the reader: the record is what the nightly report
                                    # and the owed-check read back, and this item's own
                                    # staleness was measured off THIS block — a field that
                                    # stops at `last_corrections_read()` is a field nobody
                                    # downstream can see. `.get` carries the no-tags shape
                                    # so a source block never differs by an absent key.
                                    # `corrections_newest_entry` above stays the newest
                                    # ADMITTED entry: `newest_skipped` is reported beside
                                    # it and never in its place, so the channel's published
                                    # staleness date cannot be moved by a skipped bullet.
                                    "admitted_class": i.get("admitted_class"),
                                    "skipped": i.get("skipped", 0),
                                    "newest_skipped": i.get("newest_skipped"),
                                    "skipped_newer": i.get("skipped_newer")}
                                for p, i in last_corrections_read()["sources"].items()},
        # The read-level statement, kept whole: count, date, origin, and the plain
        # sentence naming them, for a record whose `corrections_status` is a zero
        # that a bare zero cannot explain.
        "corrections_undated_fallback": last_corrections_read()["undated_fallback"],
    }
    if record:
        try:
            RECORD_DIR.mkdir(parents=True, exist_ok=True)
            path = RECORD_DIR / f"{started:%Y%m%d-%H%M%S}-{'apply' if apply else 'dryrun'}.json"
            path.write_text(json.dumps(record_obj, indent=2, default=str), encoding="utf-8")
            record_obj["record_path"] = str(path)
        except OSError as exc:
            record_obj["record_error"] = str(exc)

    logger.info(
        "improve(%s): signals=%d drift_candidates=%s/%s (%s) planned=%d taken=%d "
        "active_facts %d -> %d%s",
        "apply" if apply else "dry-run", len(signals), tally["drift_candidates_total"],
        tally["drift_corpus_total"], tally["drift_status"],
        planned, taken, before, after,
        "" if record_obj.get("fact_entity_recall") is None
        else f" fact_entity_recall={record_obj['fact_entity_recall']}")
    return record_obj
