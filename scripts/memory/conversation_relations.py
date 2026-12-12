#!/usr/bin/env python3
"""
conversation_relations.py — Mine session trajectories for document co-access
patterns and propose typed relationships between vault documents.

Stage 1 (deterministic): Extract co-access pairs from trajectory JSONL,
  compute weighted scores, aggregate across sessions.
Stage 2 (LLM-assisted): For high-confidence pairs, extract conversation
  context from raw session JSON and classify relationship type via primary model.

Usage:
    python3 conversation_relations.py --incremental    # Stage 1 only (watermark-gated)
    python3 conversation_relations.py --classify       # Stage 2 only (needs Stage 1 output)
    python3 conversation_relations.py --full           # Both stages, ignore watermark
    python3 conversation_relations.py --stats          # Print statistics
    python3 conversation_relations.py --approve-strong # Auto-approve confidence >= 0.85
    python3 conversation_relations.py --approve-strong --approve-band   # ...and the
    # top-ranked 0.70-0.84 band on top of it, as expirable INFERRED edges (#1653)
    python3 conversation_relations.py --fix-directions  # Re-point every stored
    # supersedes/derived_from row whose source date precedes its target's (#4914);
    # a pair whose PATH dates are not both readable is ordered by its two notes'
    # front-matter dates when they are one document's snapshot and its rolling
    # -latest (#4922). A run over a store that is already correct writes nothing.
"""

import argparse
import json
import logging
import re
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from itertools import combinations
from pathlib import Path, PurePosixPath
from typing import NoReturn, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.paths import PIPELINE_DIR, SESSIONS_DIR, VAULT_FACTS_ROOT_DEFAULT  # noqa: E402
from app.frontmatter import front_matter_text  # noqa: E402
from app.kg_store import canonical_edge_type  # noqa: E402
from app.atomic_io import atomic_write_text, commit_lock  # noqa: E402
from app.data_root import vault_root


# ── Paths ────────────────────────────────────────────────────────────────────

VAULT = vault_root()
# Fact graph lives under the data root, NOT the vault (migrated 2026-06-03).
FACTS_ROOT = VAULT_FACTS_ROOT_DEFAULT
TRAJECTORY_DIR = PIPELINE_DIR / "trajectories"
PROPOSALS_FILE = PIPELINE_DIR / "conversation-relation-proposals.json"
RELATIONS_INDEX = PIPELINE_DIR / "relations-index.json"

#: The `origin` facet every edge this script lands carries. One name because
#: `land_approved_edges` writes it and `_active_conversation_edge` reads it back:
#: a pair of literals that drift would make the idempotence check blind to the
#: very rows the writer produces.
EDGE_ORIGIN = "conversation"
LLOYD_SESSIONS = SESSIONS_DIR

# This script used to hold its own path to `~/obsidian/autonomy` and glob it. It does
# not decide what a task file is any more — see `_task_files` (#4105) — so the path is
# gone, and with it the second enumeration of a directory the scheduler already owns.
TASK_SKILL_NAME = "conversation-relation-linking"

#: Matches a `skill_name: <this skill>` line in a file whose front matter produced no
#: record at all — the one case where the bytes have to speak for the field, because
#: the shared reader's recovery pass could not. The leading whitespace class is why
#: it can: an indented, YAML-rejected `skill_name:` is exactly what loses the field in
#: recovery while leaving the declaration in the file.
_SKILL_NAME_LINE_RE = re.compile(
    r"^[ \t]*skill_name:[ \t]*['\"]?" + re.escape(TASK_SKILL_NAME) + r"['\"]?[ \t]*$",
    re.MULTILINE)

logger = logging.getLogger("conversation_relations")

#: The interpreter that can run Stage 2, derived from this file's own location: two parents
#: up from `scripts/memory/` is the checkout, and `.venvs/lloyd/bin/python` is the venv in it.
#: Derived rather than spelled because the operator message and the skill page have to name
#: the same path a reader can run from anywhere — the checkout is not always `~/lloyd`, and a
#: message that invents a path is worse than no message. The interpreter is a fact of this
#: script's imports, not of the caller's shell: `resolve_llm_target()` reaches the task file
#: through `app.routers.autonomy` (needs fastapi) and `app.autonomy` (needs mcp), and the
#: system `python3` on this box has neither — which is the only reason task #51 ever died at
#: `_task_files` (#4213).
VENV_PYTHON = (Path(__file__).resolve().parents[2]
               / ".venvs" / "lloyd" / "bin" / "python")

# Fallback only, and reachable on exactly one path: no autonomy task file names
# TASK_SKILL_NAME at all. These used to be THE endpoint and THE model: a hardcoded
# :8096/primary that no config could move, so Stage 2 always spent its
# MAX_CLASSIFY_PER_RUN batch on the contended RTX PRO 6000 even though task #51
# was deliberately moved to the secondary slot on the idle 3090 (#420). Every other
# way of getting here is now `LlmTargetUnresolved` (#4105).
LLM_ENDPOINT = "http://127.0.0.1:8096/v1/chat/completions"
LLM_MODEL = "primary"


class LlmTargetUnresolved(RuntimeError):
    """Stage 2's LLM target could not be resolved, so the run must not proceed.

    Raised in place of the `LLM_ENDPOINT`/`LLM_MODEL` constants whenever a task file
    DOES name this script's skill and the pin it decides cannot be honoured: no
    readable `model:`, two files that disagree, an unimportable `app.config`, or an
    alias config.yaml holds no base URL for. Those constants ARE the :8096/primary
    configuration #420 was filed against, so reaching them by failing to read the
    file that decides the pin is a misroute, not a fallback — one Stage 2 used to
    commit with no log line at all, at up to MAX_CLASSIFY_PER_RUN requests a run,
    while the board showed task #51 succeeding (#4105).
    """

    #: What the tests read to state the invariant out loud: this error never hands
    #: back the constants. An unresolved target is a stop, by construction.
    returned_constants = False

# Vault segments that are valid relationship endpoints
VAULT_SEGMENTS = {
    "memory", "knowledge", "projects", "agents", "personal",
    "work", "skills", "backlog", "autonomy", "procedures", "facts",
}

# ── Weighting ────────────────────────────────────────────────────────────────

WEIGHT_ADJACENT = 0.8        # sequence_distance <= 2
WEIGHT_SAME_SESSION = 0.4    # sequence_distance > 2
MIN_AGGREGATE_WEIGHT = 0.5   # minimum to propose
# Stage-2 classify gate. Pre-classification confidence is capped at min(0.7, weight/2),
# so co-access weights rarely reach 0.8 and proposals piled up unclassified (911 stuck
# as of 2026-06-03). Lowered to match MIN_AGGREGATE_WEIGHT so every proposed pair gets
# LLM-typed. Classification is non-destructive; auto-approve stays gated at 0.85 below.
LLM_CLASSIFY_THRESHOLD = 0.5 # minimum to run Stage 2
# Per-run cap on Stage-2 LLM classification so the every-15min #51 task drains a large
# pending backlog (911 as of 2026-06-03) in bounded batches instead of attempting all
# at once and timing out. Progress is saved incrementally so a kill never loses work.
MAX_CLASSIFY_PER_RUN = 40

# Autonomy sessions are maintenance, not meaningful user work
AUTONOMY_WEIGHT_FACTOR = 0.3

# ── Valid relation types ─────────────────────────────────────────────────────

# The store's canonical spelling (#1161). This vocabulary used to be wholly
# hyphenated — `related-to`, `depends-on`, `conflicts-with` — and landing
# persisted it verbatim, so every conversation edge arrived in the one spelling
# nothing else in `kg.sqlite` used: at triage on 2026-09-18, 91 `related-to`
# rows beside 5,615 `related_to`, each weighted at retrieval's 0.3 default
# instead of its own, and the three `depends-on` edges invisible to a
# `direction="in"` walk because `DIRECTIONAL_EDGE_TYPES` lists `depends_on`.
# Vault frontmatter keeps its
# hyphenated `related-to:` convention — `relations_index.py` folds a proposal
# back into that spelling at its own boundary — but the edge store does not.
VALID_RELATION_TYPES = {
    "implements", "designed_by",
    "supersedes", "superseded_by",
    "depends_on", "required_by",
    "derived_from", "produces",
    "related_to", "conflicts_with",
}

#: Stage 1's placeholder until Stage 2 classifies, and Stage 2's fallback for an
#: answer outside the vocabulary. Was `"related-to"`.
DEFAULT_RELATION_TYPE = "related_to"

# ── Direction (#4914) ────────────────────────────────────────────────────────
# Stage 1 hands Stage 2 its two endpoints in ALPHABETICAL order: `extract_stage1`
# sorts the pair "for dedup" (`path_a, path_b = sorted([...])`), and the prompt
# labels those slots "Document A"/"Document B". For the date-named files this
# pipeline is full of — `run-log-2026-11-27.md` beside `run-log-2026-11-28.md` —
# the alphabetical first is the chronologically first, so slot A is always the
# OLDER document. Every verb in the prompt reads "A … B" ("supersedes": A replaces
# or updates B), so a model that correctly judges the newer note to be the one
# that replaces the older one has its verdict recorded backwards, and the row's
# own `reason` refutes its own triple. Measured 2026-12-06 over the proposals
# file: of 14 date-decidable `supersedes` rows, 14 were older-source and 0 the
# other way; 5 of them had landed at confidence 0.95.
#
# So the direction cannot be fixed in the prompt — the A/B slots are assigned by
# a string sort — and it cannot be fixed by the confidence floor, which is a
# strength signal and says nothing about which end is which. It is fixed at emit,
# over the endpoints, by `orient_relation` below: the one check that holds with
# no second model call.

#: The inverse verbs a Stage-2 answer may use, mapped to the canonical verb that
#: states the same claim with the endpoints the other way round.
#:
#: An inverse verb must NEVER reach the store, and not only for tidiness:
#: `superseded_by` and `required_by` are in `app.kg_store.EDGE_TYPES` so they
#: would land, but neither is in `agent_mcp/retrieval.py`'s
#: `DIRECTIONAL_EDGE_TYPES` nor its `EDGE_TYPE_WEIGHTS`, so a `superseded_by`
#: edge is weighted at retrieval's 0.3 default and excluded from every
#: `out`/`in` walk, while `supersedes` sits at 0.9 and IS walked directionally.
#: Correcting a direction therefore means the canonical verb with the endpoints
#: swapped — never a retype to the inverse.
INVERSE_RELATION_TYPES = {
    "superseded_by": "supersedes",
    "required_by": "depends_on",
}

#: The verbs whose source→target order is a claim about which document is the
#: LATER one, so an endpoint date can arbitrate it: `supersedes` ("A replaces or
#: updates B") and `derived_from` ("A was created based on B") both put the newer
#: document at the source end.
#:
#: Deliberately narrow. `related_to` and `conflicts_with` are symmetric — their
#: endpoint order carries no claim, which is why retrieval does not walk them
#: directionally — and `depends_on` ("A requires B") is not a temporal statement
#: at all, so a date would be inventing a fact; its 311 decidable rows were
#: measured 0-inverted on 2026-12-06 anyway. `implements` is one date-inverted
#: row in 515 and is left to the ruling recorded on #4914 rather than oriented on
#: a sample of one.
DATE_DIRECTED_RELATION_TYPES = frozenset({"supersedes", "derived_from"})

#: An ISO `2026-11-27` or the compact `20261127` a trajectory-named witness file
#: carries. The narrow ISO form alone under-counted: `20\\d\\d-?\\d\\d-?\\d\\d`
#: is what made the two forms one measurement (#4914 triage).
_ENDPOINT_DATE_RE = re.compile(r"(20\d\d)-?(\d\d)-?(\d\d)")


def endpoint_date(path: Optional[str]) -> Optional[str]:
    """The first real calendar date an endpoint path carries, as `YYYY-MM-DD`.

    Both spellings are folded to ISO so two endpoints are comparable as strings,
    which is what every caller below needs. A candidate that is not a date —
    `20261345` — is skipped rather than trusted, because a garbage "date" that
    sorts late would flip an edge no model ever got wrong.
    """
    if not path:
        return None
    for match in _ENDPOINT_DATE_RE.finditer(path):
        year, month, day = match.groups()
        try:
            datetime(int(year), int(month), int(day))
        except ValueError:
            continue
        return f"{year}-{month}-{day}"
    return None


def orient_relation(rel_type: str, source: str,
                    target: str) -> tuple[str, str, str]:
    """The verdict's canonical verb, with the endpoints the way that verb reads.

    Two rules, in this order, and both are no-ops when there is nothing to fix:

    1. An inverse verb is folded onto its canonical one WITH the endpoints
       swapped, because the two spellings describe the same pair in opposite
       directions (`A superseded_by B` IS `B supersedes A`).
    2. For a verb in `DATE_DIRECTED_RELATION_TYPES` whose two endpoints each
       carry a parseable date, the later-dated document is the source. This is
       the arbitration Stage 1's alphabetical sort destroyed, and it is only
       applied when BOTH dates are readable: an undecidable pair keeps the
       direction the model was given, which is the honest state and the one the
       owed ruling on #4914 is about, not a guess.

    Returns ``(type, source, target)``. Idempotent by construction — an already
    correct triple comes back byte-identical — which is what lets
    `cmd_fix_directions` re-run over a store it has already corrected and
    correct zero rows.
    """
    typ = canonical_edge_type(rel_type or "")
    src, tgt = source, target

    canonical = INVERSE_RELATION_TYPES.get(typ)
    if canonical:
        typ, src, tgt = canonical, tgt, src

    if typ in DATE_DIRECTED_RELATION_TYPES:
        src_date, tgt_date = endpoint_date(src), endpoint_date(tgt)
        if src_date and tgt_date and src_date < tgt_date:
            src, tgt = tgt, src

    return typ, src, tgt

# ── Tool → vault path extraction rules ───────────────────────────────────────

OBSIDIAN_PREFIXES = [
    str(vault_root()) + "/",
    "~/obsidian/",
]

LLOYD_PREFIXES = [
    str(Path.home()) + "/",
    "~/",
]

# Direct file access, as the current harness names it. The legacy lowercase
# names below left the tool pool when vault access moved to Read/Grep with
# absolute paths; the extractor still listed only those, so Stage 1 saw about
# 3.5 % of the vault accesses it exists to mine and #51 exited 0 on 4 MB of
# unreadable input while looking healthy (#420). The legacy names stay: they
# still appear in older trajectory files and in a few live calls.
SDK_DIRECT_TOOLS = {"Read", "Write", "Edit"}
LEGACY_DIRECT_TOOLS = {"vault_read", "vault_write", "file_read", "read_file",
                       "file_write", "write_file", "file_edit", "patch",
                       "mem_get", "mem_write"}
DIRECT_FILE_TOOLS = SDK_DIRECT_TOOLS | LEGACY_DIRECT_TOOLS

# Param keys that can carry the path, in precedence order: a call contributing
# both keys still counts as one document. The SDK tools put the path under
# `file_path`; recognising the names alone yielded 0 pairs, so both are read.
PATH_PARAM_KEYS = ("path", "file_path")

SKILL_ACCESS_TOOLS = {"skills_get", "skill_view", "skills_read"}

# Tools whose *result* text carries paths. Unchanged by #420 on purpose: this
# branch cannot currently yield a single document whatever its membership — its
# regex emits bare `segment/….md` strings, which normalize_vault_path rejects at
# its `for/else` because they carry no vault prefix — so admitting `Grep` here
# would be a no-op dressed as a fix. Finding recorded on #420; the direct-file
# tools above are what Stage 1 actually mines.
SEARCH_RESULT_TOOLS = {"vault_search", "vault_recall", "file_grep"}


def normalize_vault_path(raw_path: str) -> Optional[str]:
    """Normalize a tool param path to vault-relative form.

    Returns vault-relative path like 'memory/2026-03-23.md' or None if not in vault.
    """
    if not raw_path or not isinstance(raw_path, str):
        return None

    path = raw_path.strip().strip("'\"")

    # Strip vault root prefixes
    for prefix in OBSIDIAN_PREFIXES:
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    else:
        # Not an obsidian path
        return None

    # Must start with a known vault segment
    first_segment = path.split("/")[0] if "/" in path else path
    if first_segment not in VAULT_SEGMENTS:
        return None

    # Must be a markdown file
    if not path.endswith(".md"):
        return None

    # Verify file actually exists
    full = VAULT / path
    if not full.exists():
        return None

    return path


def _extract_path_from_param(value: str) -> Optional[str]:
    """Try to extract a vault path from a parameter value string."""
    if not value or not isinstance(value, str):
        return None
    # Handle truncated params
    if value.startswith("[truncated:"):
        return None
    return normalize_vault_path(value)


def extract_vault_docs_from_trajectory(entry: dict) -> list[dict]:
    """Extract (doc_path, tool_name, sequence) from a trajectory entry's tools.

    Returns list of dicts: {"path": str, "tool": str, "sequence": int}
    """
    docs = []
    tools = entry.get("tools", [])

    for tool in tools:
        name = tool.get("name", "")
        params = tool.get("params_summary", {})
        seq = tool.get("sequence", 0)

        if not isinstance(params, dict):
            continue

        paths_found = []

        # Direct file access tools — the SDK names (Read/Write/Edit) carry the
        # path under file_path, the legacy names under path. normalize_vault_path
        # still rejects anything outside the vault, so widening the names is safe.
        if name in DIRECT_FILE_TOOLS:
            for key in PATH_PARAM_KEYS:
                p = _extract_path_from_param(params.get(key, ""))
                if p:
                    paths_found.append(p)
                    break

        # Skill access
        elif name in SKILL_ACCESS_TOOLS:
            skill_name = params.get("name", "")
            if skill_name:
                candidate = f"skills/{skill_name}/SKILL.md"
                if (VAULT / candidate).exists():
                    paths_found.append(candidate)

        # Search result parsing — check result_summary for paths
        elif name in SEARCH_RESULT_TOOLS:
            result = tool.get("result_summary", "")
            if isinstance(result, str):
                # Extract paths from result text
                for match in re.finditer(r'(?:^|[\s"\'(])(' + '|'.join(VAULT_SEGMENTS) + r')/[\w/.-]+\.md', result):
                    p = normalize_vault_path(match.group(0).strip().strip("\"'("))
                    if p:
                        paths_found.append(p)

        for p in paths_found:
            docs.append({"path": p, "tool": name, "sequence": seq})

    return docs


def extract_stage1(
    trajectory_dir: Path,
    since_date: Optional[str] = None,
) -> tuple[list[dict], set[str]]:
    """Stage 1 in one pass: co-access pairs, plus which dates produced docs.

    The second return value is the set of file dates that yielded at least one
    vault doc. The watermark may only advance past those: setting it to
    `sorted(glob)[-1]` unconditionally marked every blind day as processed and
    the extractor never got another chance at it (#420).

    Returns:
        (pairs, dates_with_docs) — pairs carry weights, see aggregate_pairs().
    """
    pairs = []
    dates_with_docs: set[str] = set()

    jsonl_files = sorted(trajectory_dir.glob("*.jsonl"))
    if since_date:
        jsonl_files = [f for f in jsonl_files if f.stem >= since_date]

    for jsonl_file in jsonl_files:
        file_date = jsonl_file.stem
        with open(jsonl_file, "r") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue

                session_key = entry.get("session_key", "")
                timestamp = entry.get("timestamp", "")
                is_autonomy = session_key.startswith("autonomy_")

                docs = extract_vault_docs_from_trajectory(entry)
                if not docs:
                    continue
                dates_with_docs.add(file_date)
                if len(docs) < 2:
                    continue

                # Generate pairs from all doc combinations in this session
                for i, j in combinations(range(len(docs)), 2):
                    doc_a = docs[i]
                    doc_b = docs[j]

                    if doc_a["path"] == doc_b["path"]:
                        continue

                    # Compute weight based on sequence distance
                    distance = abs(doc_a["sequence"] - doc_b["sequence"])
                    if distance <= 2:
                        weight = WEIGHT_ADJACENT
                    else:
                        weight = WEIGHT_SAME_SESSION

                    # Down-weight autonomy sessions
                    if is_autonomy:
                        weight *= AUTONOMY_WEIGHT_FACTOR

                    # Canonical ordering for dedup
                    path_a, path_b = sorted([doc_a["path"], doc_b["path"]])

                    pairs.append({
                        "doc_a": path_a,
                        "doc_b": path_b,
                        "session_key": session_key,
                        "timestamp": timestamp,
                        "file_date": file_date,
                        "sequence_distance": distance,
                        "tool_a": doc_a["tool"],
                        "tool_b": doc_b["tool"],
                        "weight": weight,
                    })

    return pairs, dates_with_docs


def extract_co_access_pairs(
    trajectory_dir: Path,
    since_date: Optional[str] = None,
) -> list[dict]:
    """Stage 1's co-access pairs only — the measurement #420 is graded on.

    Args:
        trajectory_dir: Path to directory containing YYYY-MM-DD.jsonl files
        since_date: Only process files from this date onward (YYYY-MM-DD)
    """
    return extract_stage1(trajectory_dir, since_date)[0]


def aggregate_pairs(pairs: list[dict]) -> dict[tuple, dict]:
    """Aggregate co-access pairs across sessions.

    Uses dampened sum: aggregate_weight = sum(w_i) * (1 - 0.3^n)
    where n = number of distinct sessions.

    Returns dict keyed by (doc_a, doc_b) with aggregated data.
    """
    grouped: dict[tuple, list[dict]] = defaultdict(list)
    for pair in pairs:
        key = (pair["doc_a"], pair["doc_b"])
        grouped[key].append(pair)

    aggregated = {}
    for key, group in grouped.items():
        sessions = set(p["session_key"] for p in group)
        n = len(sessions)
        raw_weight = sum(p["weight"] for p in group)
        dampened = raw_weight * (1 - 0.3 ** n)

        if dampened < MIN_AGGREGATE_WEIGHT:
            continue

        # Filter: skip daily-note-to-daily-note pairs
        if _is_daily_note(key[0]) and _is_daily_note(key[1]):
            continue

        aggregated[key] = {
            "doc_a": key[0],
            "doc_b": key[1],
            "aggregate_weight": round(dampened, 3),
            "co_access_count": len(group),
            "session_count": n,
            "sessions": sorted(sessions),
            "min_distance": min(p["sequence_distance"] for p in group),
            "tools": list(set(p["tool_a"] for p in group) | set(p["tool_b"] for p in group)),
        }

    return aggregated


def _is_daily_note(path: str) -> bool:
    """Check if a path is a daily note (memory/YYYY-MM-DD.md)."""
    return bool(re.match(r"^memory/\d{4}-\d{2}-\d{2}\.md$", path))


# ── Stage 2: LLM Classification ─────────────────────────────────────────────

CLASSIFY_PROMPT = """You are classifying the relationship between two vault documents based on how they were used together in a conversation.

Document A: {doc_a}
Document B: {doc_b}

Conversation context where both documents were accessed:
---
{context}
---

Based on this context, classify the relationship. Choose exactly one type:
- "depends_on": A requires B to function or be understood
- "derived_from": A was created based on B
- "implements": A is an implementation of what B describes
- "supersedes": A replaces or updates B
- "related_to": A and B are topically related but no stronger relation applies
- "conflicts_with": A and B contain contradictory information

Also extract a one-sentence reason explaining WHY these documents are related, grounded in the conversation context.

Respond ONLY with a JSON object, no other text:
{{"type": "...", "reason": "...", "confidence": 0.0-1.0}}"""


def find_session_file(session_key: str) -> Optional[Path]:
    """Resolve session_key to raw session JSON path.

    Lloyd sessions: YYYYMMDD_HHMMSS_XXXXXX.json
    Autonomy sessions: autonomy_NN_YYYYMMDD.json
    """
    candidate = LLOYD_SESSIONS / f"{session_key}.json"
    if candidate.exists():
        return candidate

    return None


def evidence_needles(doc: str) -> list[str]:
    """Every string that counts as evidence a session touched `doc`.

    Always the vault-relative path. A skill doc adds one more: Stage 1
    normalises a skill access to the 3-part path (`SKILL_ACCESS_TOOLS` maps a
    `skills_read` to `candidate = f"skills/{skill_name}/SKILL.md"`), but a
    session file records only the call argument `{"name": "<skill_name>"}` and
    the skill's own text — never that path. The pair can therefore be
    *proposed* by Stage 1 and then never *verified* against the session it came
    from: `cmd_classify` skips a candidate whose `extract_conversation_context`
    returns nothing, the same shape #420 fixed on the Stage 1 side.

    The bare name is derived only from a 3-part `skills/<name>/SKILL.md`, so a
    pair of ordinary vault docs gains no new match surface, and an empty name
    never yields the empty needle, which would match every message.
    """
    needles = [doc.lower()]
    parts = doc.split("/")
    if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md" and parts[1]:
        needles.append(parts[1].lower())
    return needles


def extract_conversation_context(
    session_path: Path,
    doc_a: str,
    doc_b: str,
    max_chars: int = 4000,
) -> Optional[str]:
    """Extract user/assistant text around co-access of doc_a and doc_b.

    Scans session messages for tool calls that accessed doc_a/doc_b,
    then extracts surrounding user and assistant text. A doc counts as
    accessed by any of `evidence_needles(doc)` — its path, plus the bare
    skill name for a skill doc, which is all a session ever carries.
    """
    try:
        data = json.loads(session_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None

    messages = data.get("messages", [])
    if not messages:
        return None

    # Find message indices that reference either doc
    needles = evidence_needles(doc_a) + evidence_needles(doc_b)
    hit_indices = set()
    for i, msg in enumerate(messages):
        msg_text = json.dumps(msg).lower()
        if any(needle in msg_text for needle in needles):
            hit_indices.add(i)

    if not hit_indices:
        return None

    # Extract window: 2 messages before first hit to 2 after last hit
    min_idx = max(0, min(hit_indices) - 2)
    max_idx = min(len(messages), max(hit_indices) + 3)

    context_parts = []
    for i in range(min_idx, max_idx):
        msg = messages[i]
        role = msg.get("role", "")
        if role not in ("user", "assistant"):
            continue

        content = msg.get("content", "")
        if isinstance(content, list):
            text_parts = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text_parts.append(block.get("text", ""))
            content = "\n".join(text_parts)

        if not content or not isinstance(content, str):
            continue

        # Skip tool result noise
        if role == "assistant" and not content.strip():
            continue

        context_parts.append(f"[{role}]: {content[:1000]}")

    context = "\n\n".join(context_parts)
    return context[:max_chars] if context else None


def _task_files() -> list[Path]:
    """The autonomy task files, as decided by the scheduler's own name gate.

    `app.routers.autonomy.autonomy_task_files()` is the one enumeration of that
    directory: `_TASK_NAME_RE` (`\\d+-`) keeps out `_config.md`, the reports and the
    prose notes — four of which sat inside the unfiltered glob of every `.md` file
    this replaces, parsed as though they were tasks (#4105). Importing the router is
    the point rather than copying the regex: a gate that must be re-typed at each
    reader is a gate that drifts, which is why #1692 made the MCP reader import it
    too.

    Not being able to enumerate is not a licence for the fallback: the module cannot
    then prove that no file names the skill, so it says so and stops.
    """
    try:
        from app.routers.autonomy import autonomy_task_files
    except Exception as exc:  # ImportError, or anything the router does at import
        logger.warning("Cannot load the shared autonomy task reader (%s: %s); this "
                       "run cannot tell whether a task file names skill %r, so it "
                       "refuses the %s@%s fallback instead of assuming none does",
                       type(exc).__name__, exc, TASK_SKILL_NAME, LLM_MODEL,
                       LLM_ENDPOINT)
        raise LlmTargetUnresolved(
            f"autonomy task enumeration unavailable ({exc})") from exc
    return autonomy_task_files()


def _names_skill_raw(text: str) -> bool:
    """Do this file's own bytes declare `skill_name: <TASK_SKILL_NAME>`?

    Consulted only for a file whose front matter the shared reader could not hand
    back a record for — see `_model_pin`. That is the one hole neither guard closes
    on its own: YAML damaged enough that even the recovery pass lost `skill_name`
    is invisible to a structured read, so the module would conclude "no file names
    the skill" and take the constants — the same silent misroute one layer down.
    """
    return bool(_SKILL_NAME_LINE_RE.search(text))


def _model_pin(path: Path) -> tuple[bool, Optional[str]]:
    """`(names_this_skill, model_pin)` for one autonomy task file.

    The read is the scheduler's: `app.autonomy._parse_task_file`, which takes the
    front matter through `parse_frontmatter_text` with `AUTONOMY_TASK_FIELDS` —
    plain YAML, then the orphaned-tags repair, then per-field regex recovery marked
    `_yaml_broken`. That is the graduated reader #1014 made mandatory precisely
    because a degraded file must come back *degraded*, still dispatchable, with its
    fields recovered; the hand-rolled fence slice and `startswith(...)` line scan
    this module used to do was the one path that could read such a file's pin wrong
    while the scheduler went on running the task happily (#4105). It also reads a
    quoted or commented value as the value instead of as the string around it.

    Three answers about who this file is, in that order: a record that names this
    skill names it; a record that names a different skill is not ours and the bytes
    do not get to argue; a file whose front matter produced no usable record at all
    (`None`, or `_yaml_broken` with the recovery pass having lost `skill_name` too)
    is settled by `_names_skill_raw`, because that is the one shape where "the reader
    found no skill_name" and "this file names no skill" are different facts, and the
    difference is what decides whether the constants get used.

    A file that cannot be opened at all warns: its pin is not being read either, and
    silence is what made the last version of this function unsafe.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.warning("Cannot read autonomy task file %s (%s): its model pin is not "
                       "being read either", path, exc)
        return False, None
    from app.autonomy import _parse_task_file
    fm = _parse_task_file(path)
    record = fm if isinstance(fm, dict) else {}
    declared = str(record.get("skill_name") or "").strip().strip("'\"")
    if declared == TASK_SKILL_NAME:
        pass                                   # the record says so itself
    elif declared:
        return False, None                     # it names some other skill; believe it
    elif record.get("_yaml_broken") or not record:
        if not _names_skill_raw(text):
            return False, None                 # damaged AND silent about the skill
    else:
        return False, None                     # well-formed record, no skill_name
    model = record.get("model")
    model = str(model).strip() if model is not None else ""
    return True, (model or None)


def _task_model_alias() -> Optional[str]:
    """The `model:` declared by the autonomy task that runs this script.

    Task #51 was moved primary → secondary on 2026-09-03 so Stage 2 would run on
    the idle RTX 3090 instead of queueing behind the primary's two worker slots
    on the contended RTX PRO 6000 — and that frontmatter change never reached
    this script, which asked :8096 by constant. The decision belongs to the task
    file; this reads it (#420). #937 owns the disagreement between #51's
    frontmatter and its activity log; whichever way that lands, this follows it.

    The first version read it by globbing the directory and splitting on `---`, which
    made the read itself the one thing standing between Stage 2 and the constants
    (#4105). Three guards now come with it: the shared name gate decides what is
    scanned (`_task_files`), the shared graduated reader produces the value
    (`_model_pin`), and a file that names the skill without yielding a pin RAISES
    rather than returning None — because None means "fall through to the constants",
    which is the misroute #420 was filed against. `None` here now means one thing
    only: no task file names the skill at all.

    Several files may name the skill (a fork, a note that matches `\\d+-` and copied
    the field). One of them carrying the pin while the others carry none answers it —
    a note has no decision to make. Two that disagree do not, because filename sort
    order is not a decision procedure and one of the two answers is the contended GPU.
    """
    naming: list[str] = []
    pins: list[str] = []
    for path in _task_files():
        names, model = _model_pin(path)
        if not names:
            continue
        naming.append(path.name)
        if model:
            pins.append(model)
    if not naming:
        return None
    distinct = sorted(set(pins))
    if len(distinct) == 1:
        return distinct[0]
    where = ", ".join(sorted(naming))
    if not distinct:
        logger.warning(
            "%s names skill %r but no readable `model:` pin was found in it; the "
            "%s@%s fallback is the misroute #420 was filed against, so Stage 2 stops "
            "here instead of using it (#4105)", where, TASK_SKILL_NAME, LLM_MODEL,
            LLM_ENDPOINT)
        raise LlmTargetUnresolved(
            f"{where}: task file names {TASK_SKILL_NAME!r} with no readable `model:`")
    logger.warning(
        "%s name skill %r and disagree on the Stage-2 model pin (%s); refusing to "
        "choose by filename sort order, since one of these answers is the contended "
        "primary slot #420 was filed against (#4105)", where, TASK_SKILL_NAME,
        ", ".join(sorted(set(pins))))
    raise LlmTargetUnresolved(
        f"{where}: disagreeing `model:` pins for {TASK_SKILL_NAME!r}: "
        f"{', '.join(sorted(set(pins)))}")


def resolve_llm_target(model_alias: Optional[str] = None) -> tuple[str, str]:
    """(chat-completions endpoint, model name), resolved from config.yaml.

    The alias comes from the task frontmatter (or an explicit argument) and the
    base_url comes from `models:` via app.config, so moving the task between the
    primary and secondary slots moves Stage 2 with it instead of leaving a port
    baked into the script.

    The module constants are the answer on exactly one path: `_task_model_alias()`
    found no task file naming the skill. Every other way of coming up empty — the
    file is there and unreadable, `app.config` cannot be imported, the alias has no
    base URL — raises `LlmTargetUnresolved` with a warning. Those three used to
    return `LLM_ENDPOINT, LLM_MODEL` silently (#4105), which is how a config the
    script could not read became a decision to use :8096/primary.
    """
    alias = model_alias or _task_model_alias()
    if alias:
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
        try:
            from app.config import MODEL_CONFIGS, resolve_model_alias
        except Exception as exc:
            logger.warning("Cannot import app.config to place model alias %r (%s: %s); "
                           "refusing the %s@%s fallback, because an alias this script "
                           "cannot resolve is not the same fact as having no alias "
                           "(#4105)", alias, type(exc).__name__, exc, LLM_MODEL,
                           LLM_ENDPOINT)
            raise LlmTargetUnresolved(
                f"app.config unavailable for alias {alias!r}: {exc}") from exc
        alias = resolve_model_alias(alias)  # honours secondary_enabled=false
        cfg = MODEL_CONFIGS.get(alias) or {}
        base = (cfg.get("base_url")
                or (cfg.get("env") or {}).get("ANTHROPIC_BASE_URL") or "")
        if base:
            return base.rstrip("/") + "/v1/chat/completions", alias
        logger.warning(
            "Model alias %r has no base_url in config.yaml, so config cannot place it; "
            "refusing the %s@%s fallback, which is the configuration #420 was filed "
            "against (#4105)", alias, LLM_MODEL, LLM_ENDPOINT)
        raise LlmTargetUnresolved(f"alias {alias!r} has no base_url in config.yaml")
    return LLM_ENDPOINT, LLM_MODEL


def classify_relationship(doc_a: str, doc_b: str, context: str,
                          endpoint: Optional[str] = None,
                          model: Optional[str] = None) -> Optional[dict]:
    """Use LLM to classify relationship type and extract reason."""
    if endpoint is None:
        endpoint, model = resolve_llm_target(model)
    prompt = CLASSIFY_PROMPT.format(doc_a=doc_a, doc_b=doc_b, context=context)

    payload = json.dumps({
        "model": model or LLM_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "max_tokens": 200,
        # primary is a reasoning model; without this it spends the whole token budget
        # "thinking" and returns empty content (finish_reason=length). Classification
        # needs no reasoning — force a direct JSON answer.
        "chat_template_kwargs": {"enable_thinking": False},
    }).encode()

    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={"Content-Type": "application/json"},
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read())
            text = result["choices"][0]["message"].get("content") or ""
            text = text.strip()
            if not text:
                return None
    except Exception as e:
        print(f"  LLM error for ({doc_a}, {doc_b}): {e}", file=sys.stderr)
        return None

    return parse_classification(text)


def _classification_object(payload) -> Optional[dict]:
    """The object a reply is answering with, or None when it carries no object.

    A Stage-2 reply is one verdict, so one object is what the parser needs — but
    `json.loads` accepts whatever shape the model chose, and `"[{...}]"` parses
    cleanly, so the `JSONDecodeError` fallback in `parse_classification` (which does
    go looking for a nested object) is never reached for it and the verdict sits one
    level down. Item #4778: the nightly then died on `parsed.get` with `'list' object
    has no attribute 'get'`, and because `classify_relationship` returns this from
    outside its `urlopen` handler and the batch loop has no handler either, that one
    reply cost every row the run had already classified and printed.

    The first *object* of an array is taken, not the first element: a model that
    prepends a preamble string still gave a verdict. Anything holding no object —
    `[]`, `["related_to"]`, a bare `0.9` — states nothing, so it comes back None and
    the caller's existing `if not result` skip treats it as the no-verdict it is
    rather than inventing a default one.
    """
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                return item
    return None


def _classification_confidence(parsed: dict) -> Optional[float]:
    """The reply's confidence clamped into [0, 1], or None when it cannot be read.

    An absent key keeps the 0.5 default and a number keeps the clamp, so 5 is 1.0 and
    -3 is 0.0 exactly as before. What changes is a value `float()` cannot parse:
    `"high"` raised `ValueError` and `null`, `[0.9]` or `{"v": 0.9}` raised `TypeError`,
    and because `classify_relationship` returns this from outside its `urlopen`
    handler and the Stage-2 loop has no handler either, one such reply aborted the
    batch before its `Classified: N/M` total — the same failure mode `ac53c531c`
    (#4778) removed for array replies, one line further down the same function.

    None, not the 0.5 default, is the ruling: this number decides auto-approval
    (`cmd_classify` multiplies it by `aggregate_weight` and a result >= 0.7 marks the
    row `strong`), so clamping an unreadable one would publish a verdict strength the
    model never legibly gave, and would still overwrite the row's type and reason. A
    reply whose confidence cannot be read is the no-verdict `_classification_object`
    already returns for a reply that holds no object, and it takes the caller's
    existing skip.
    """
    try:
        value = float(parsed.get("confidence", 0.5))
    except (TypeError, ValueError):
        return None
    return min(1.0, max(0.0, value))


def parse_classification(text: str) -> Optional[dict]:
    """Turn a Stage-2 model reply into a proposal verdict, or None if it is not
    one.

    The type is folded to the store's canonical spelling *before* it is checked
    against `VALID_RELATION_TYPES`. A model that answers `depends-on` — the
    spelling this file used to ask for, and the one still sitting in the vault's
    frontmatter convention — means `depends_on`; before the fold it was simply
    out of vocabulary, so the classifier's verdict was discarded and replaced by
    the `related_to` default. That lost the relation, not just its spelling
    (#1161 clause 3).

    Three replies come back None, and each is a thing the model did not answer rather
    than a value to guess: no JSON at all, no object in what it parsed (`#4778`), and
    an object whose `confidence` `float()` cannot read (`#4872`, via
    `_classification_confidence`). The caller's `if not result` skip is the handling
    for all three.
    """
    # Parse JSON from response (handle markdown fences)
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Try to find JSON in the response
        match = re.search(r'\{[^}]+\}', text)
        if match:
            try:
                parsed = json.loads(match.group())
            except json.JSONDecodeError:
                return None
        else:
            return None

    parsed = _classification_object(parsed)
    if parsed is None:
        return None

    rel_type = canonical_edge_type(str(parsed.get("type", ""))) or DEFAULT_RELATION_TYPE
    # Note what is NOT done here: `superseded_by`, `required_by` and `designed_by`
    # are members of `VALID_RELATION_TYPES`, so an answer spelled in the inverse
    # direction passes this gate unchanged and used to be stored that way. It is
    # deliberately not folded to its canonical verb at this line — folding the verb
    # without also swapping the endpoints records the SAME claim backwards, and this
    # function has never seen the endpoints. The fold and the swap travel together in
    # `orient_relation`, which every caller routes a verdict through before it is
    # written (#4914 clause 3).
    if rel_type not in VALID_RELATION_TYPES:
        # The fold used to be mute, which is what made the fold rate unmeasurable:
        # #4872's owed-check ruling keeps it and refuses to widen the vocabulary,
        # reopening that question "only on a measured fold rate" — a condition no
        # run record could answer. One stdout line here is the countable event; the
        # denominator is the `Classified: N/M` total `cmd_classify` already prints
        # into the same record. It sits at THIS gate and nowhere else, so the line
        # means exactly one thing: the model invented a verb. An absent or empty
        # `type` was defaulted a line above, and a legacy spelling like
        # `depends-on` was repaired there too — neither reaches this print, so a
        # silent nightly is "no invented verb", not "no answer". (#4940)
        print(f"  [classify] rejected type '{rel_type}' is outside "
              f"VALID_RELATION_TYPES — folded to '{DEFAULT_RELATION_TYPE}'")
        rel_type = DEFAULT_RELATION_TYPE

    confidence = _classification_confidence(parsed)
    if confidence is None:
        # An unreadable confidence voids the whole verdict. `cmd_classify` writes
        # type, reason and confidence onto the row together, so the alternative — a
        # dict carrying the 0.5 default — would commit a strength the model never
        # gave, and 0.5 x an aggregate weight of 1.0 is only 0.2 short of the 0.7 line
        # that marks a row `strong` and auto-approves it (#4872).
        return None

    return {
        "type": rel_type,
        "reason": str(parsed.get("reason", ""))[:200],
        "confidence": confidence,
    }


# ── Proposals I/O ────────────────────────────────────────────────────────────

def _read_proposals_bytes() -> Optional[dict]:
    """The file's own current rows, or ``None`` when there is no readable file.

    ``None`` splits into two cases the caller cannot tell apart from here, and
    `save_proposals` treats them differently: no file at all (nothing to merge
    with), and a file whose bytes will not parse (a set of rows that exists and
    must not be written over blind).

    It exists because `load_proposals` swallows `JSONDecodeError` and hands back a
    fresh empty structure. On the old whole-file `write_text` that was a second,
    larger way to lose the file than tonight's lost stamps: a reader that arrived
    mid-write of the 965 KB file got a parse error, then wrote `{proposals: []}`
    back as the whole corpus (#3364).
    """
    if not PROPOSALS_FILE.exists():
        return None
    try:
        return json.loads(PROPOSALS_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None


def _pair_of(proposal: dict) -> tuple:
    """A proposal's identity: its (source, target) pair.

    Not the dict, and not `edge_id` — the two stage commands never see each
    other's objects, and the approve run's stamp is exactly the field a stale
    Stage-2 copy is missing, so the pair is the only key both sides agree on.

    UNORDERED on purpose, and it has to be: Stage 1 aggregates co-occurrence with no
    direction, so `(a, b)` and `(b, a)` are one pair seen twice, and an ordered key
    would merge one row into rows that are not its own — leaving two live proposals
    for one pair while `_active_conversation_edge` still calls that pair one. Measured
    2026-10-26 on the live file: 1,143 rows, 1,143 distinct pairs either way, so
    sorting costs nothing today; it is what keeps it true if a direction ever flips.

    A row missing either end gets a key of its own, so two malformed rows cannot
    merge into each other and lose one.
    """
    source, target = proposal.get("source"), proposal.get("target")
    if not source or not target:
        return ("", "", id(proposal))
    a, b = sorted((source, target))
    return (a, b)


def _keep_disk_row(disk_row: dict, incoming_row: dict) -> bool:
    """Whether the file's copy of a pair outranks the caller's copy of it.

    Only when the file holds an approval the caller never saw: an `edge_id`, or
    `status: approved`. That is the asymmetry #3364 is about — an approval that
    landed is not re-derivable, because `land_approved_edges` skips any row already
    carrying `edge_id` and the store keeps no pointer back to the proposal, so a
    save that writes a stale copy over it un-approves a row whose edge is still in
    `kg.sqlite`. Everything else a caller changed (a Stage-2 type, a retired
    status, a band mark) is newer than the file and wins.
    """
    if disk_row.get("edge_id") and not incoming_row.get("edge_id"):
        return True
    return bool(disk_row.get("status") == "approved"
                and incoming_row.get("status") != "approved")


def _approved_or_landed(proposal: dict) -> bool:
    """Whether a row records a decision another run made, not this one's bookkeeping."""
    return bool(proposal.get("edge_id")) or proposal.get("status") == "approved"


def merge_proposals(disk: dict, incoming: dict, *,
                    dropped: set | None = None) -> dict:
    """Fold an in-memory copy onto the rows the file holds right now.

    Rows already on disk keep their place and their order; the caller's copy
    supplies the fields of any pair it holds (unless `_keep_disk_row` says the file
    knows better), and any pair the caller added is appended. A disk row the caller
    does not have is kept, not deleted — that is the difference between "I removed
    this" and "I loaded the file before this existed", which a merged save cannot
    otherwise tell apart. `dropped` is how a caller says which it meant, and today
    only `cmd_approve`'s relations-index dedupe uses it.

    The caller's `watermark` and `stats` are written as the caller holds them: they
    are one run's own progress, and merging them needs a rule nobody has written
    yet — recorded on the item rather than invented here.
    """
    drops = dropped or set()
    disk_rows = disk.get("proposals") or []
    incoming_rows = incoming.get("proposals") or []
    incoming_by_pair: dict[tuple, dict] = {}
    for row in incoming_rows:
        incoming_by_pair.setdefault(_pair_of(row), row)

    # Deletion is the one thing a save may not do to a row it did not author.
    merged: list[dict] = []
    seen: set[tuple] = set()
    for row in disk_rows:
        pair = _pair_of(row)
        seen.add(pair)
        theirs = incoming_by_pair.get(pair)
        if theirs is not None and not _keep_disk_row(row, theirs):
            merged.append(theirs)
        elif pair in drops and not _approved_or_landed(row):
            continue
        else:
            merged.append(row)
    merged.extend(row for row in incoming_rows if _pair_of(row) not in seen)

    out = dict(incoming)
    out["proposals"] = merged
    return out


def _salvageable_empty_bytes(path: Path) -> bool:
    """Whether unreadable bytes hold nothing worth preserving: a zero-length file.

    The one unreadable case it is safe to write over. A file that exists and holds
    bytes this function could not parse is a set of proposals that is merely
    damaged, and the caller's set was assembled from an empty read of it, so
    writing would replace "damaged, repairable" with "gone" (#3364 clause 2). A
    zero-length file has no rows in it under any reading.
    """
    try:
        return path.stat().st_size == 0
    except OSError:
        return False


def load_proposals() -> dict:
    """Load existing proposals file.

    An unparseable file still yields the empty structure callers are written for,
    but says so: that silence was half of #3364, because the empty set it returns
    is what the next save wrote back as the whole file.
    """
    if PROPOSALS_FILE.exists():
        parsed = _read_proposals_bytes()
        if parsed is not None:
            return parsed
        print(f"  [proposals] {PROPOSALS_FILE.name} is present but unreadable; "
              f"continuing with an empty set — `save_proposals` will refuse to "
              f"write over those bytes rather than replace them with this set")
    return {
        "watermark": {"last_trajectory_date": None, "sessions_processed": 0},
        "proposals": [],
        "stats": {},
    }


def save_proposals(data: dict, *, dropped: set | None = None) -> None:
    """Merge into the file under a lock, then replace it atomically.

    Three mechanisms, because #3364 has three distinct causes and fixing one of
    them leaves the other two:

    * `commit_lock` serialises the read-modify-write, so the classify run and the
      approve run cannot be inside it at the same moment. A lock over the *write*
      alone would fix nothing: each command holds its dict across minutes of LLM
      calls, which is how 2026-10-25 produced 562 stamped approvals in the file
      against 568 conversation edges in the store.
    * `merge_proposals` is the actual fix — the lock makes the merge safe, the
      merge is what stops a stale copy deleting a fresh row.
    * `atomic_write_text` means no reader can observe a half-written file, which
      is where the empty-read-and-wipe path came from at 965 KB.

    A save may remove rows only by naming them in `dropped`, and never a row that
    is approved or carries an `edge_id` — an approval is another run's decision, not
    this one's bookkeeping to take back. It can never otherwise write a file holding
    fewer proposals than the one it replaces, which is what keeps an empty or torn
    read from costing the 1,143 rows the live file holds.
    Bytes that will not parse are not an exception to that: they are a damaged set
    of proposals, and the caller reading them got an empty one, so the write is
    refused and the run fails loudly instead of filing the loss as a normal night.
    """
    PROPOSALS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with commit_lock(PROPOSALS_FILE):
        disk = _read_proposals_bytes()
        if disk is None:
            if PROPOSALS_FILE.exists() and not _salvageable_empty_bytes(PROPOSALS_FILE):
                raise RuntimeError(
                    f"refusing to write {PROPOSALS_FILE}: its bytes do not parse, so "
                    f"this run is working from an empty set and would replace a "
                    f"damaged file of proposals with that empty set. Repair or "
                    f"restore the file (#3364); its rows are the only record of which "
                    f"edges #51 approved.")
            payload = data
        else:
            payload = merge_proposals(disk, data, dropped=dropped)
            before = len(disk.get("proposals") or [])
            after = len(payload.get("proposals") or [])
            if after < before - len(dropped or set()):
                # Unreachable through merge_proposals, so it is a rail rather than a
                # mechanism: a future caller that reassembles the list by hand would
                # otherwise be able to shrink the file quietly again.
                raise RuntimeError(
                    f"refusing to write {PROPOSALS_FILE.name}: this save would hold "
                    f"{after} proposals against the {before} on disk, naming only "
                    f"{len(dropped or set())} as dropped")
        atomic_write_text(PROPOSALS_FILE, json.dumps(payload, indent=2))


def count_file_approval_stamps() -> Optional[int]:
    """How many `approved` rows in the file carry an `edge_id`, counted off disk.

    Counted from the file rather than from the dict the caller just saved, because
    the caller's dict is the thing that lied on 2026-10-25: it held 562 stamps while
    the store held 568 conversation edges, and nothing in the run's own report said
    so. This is the file's number, read back after the write, to sit beside
    `count_store_conversation_edges()` (#3364).

    ``None`` when the file cannot be read: "cannot tell", not zero.
    """
    disk = _read_proposals_bytes()
    if disk is None:
        return None
    return sum(1 for p in (disk.get("proposals") or [])
               if p.get("status") == "approved" and p.get("edge_id"))



def deduplicate_against_index(proposals: list[dict]) -> list[dict]:
    """Remove proposals that duplicate existing relations-index entries.

    The index writes its rows under `relationships`; this read `edges`, so
    it matched nothing and the dedupe was a no-op against 486,961 existing
    relations (2026-09-03 review). Both keys are accepted now so an older
    index file still dedupes.
    """
    if not RELATIONS_INDEX.exists():
        return proposals

    try:
        index = json.loads(RELATIONS_INDEX.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return proposals

    rows = index.get("relationships") or index.get("edges") or []
    existing = set()
    for edge in rows:
        src, tgt = edge.get("source", ""), edge.get("target", "")
        existing.add((src, tgt))
        existing.add((tgt, src))  # bidirectional check

    return [
        p for p in proposals
        if (p["source"], p["target"]) not in existing
    ]


# ── Acceptance provenance (#773) ─────────────────────────────────────────────
# Nothing reviews these proposals: `auto_approve_strong` accepts one on the
# classifier's own score against a threshold, and the 48 h wait ages it without
# adjudicating it. Until this, the landed edge carried only that same
# self-reported score, so an auto-accepted row read downstream exactly like an
# accepted one (114 such rows on 2026-09-16, 96 of them at one 0.95 mode). The
# two fields below are what makes the difference enumerable from the edge itself.
AUTO_ACCEPTED_BY = "auto"
DEFAULT_AUTO_APPROVE_THRESHOLD = 0.85


def auto_acceptance_marker(threshold: float) -> str:
    """Text naming the gate that admitted an edge: its name, its number, and
    that nobody reviewed it. Readable from the edge row alone."""
    return f"auto_approved@{threshold:g}, unreviewed"


def acceptance_fields(p: dict) -> dict:
    """Edge fields recording *how* this proposal was accepted.

    Derived from the mark `auto_approve_strong` leaves on the proposals it
    flips. A proposal that reached `status: approved` any other way carries no
    mark and lands with no fields at all — a marker stamped on every
    conversation edge would distinguish nothing (#773).

    Nothing here re-scores the edge. The store has no human-verified band to sit
    below (0 rows at `origin='manual'` as of 2026-09-16; EXTRACTED edges average
    0.917), and `app/routers/entities.py` filters the entity graph on
    `min_confidence`, so lowering auto-accepted edges would hide them from the
    graph rather than flag them.

    A mark with no marker text can only come from a hand-edited proposals file;
    it is recorded against the shipped default rather than left nameless.
    """
    if p.get("accepted_by") == BAND_ACCEPTED_BY:
        # A different gate, so a different marker and a different `accepted_by`
        # value: "which of the two auto routes admitted this edge?" has to be
        # answerable from the row, because #1653 keeps the band only if its
        # edges score no worse on recall than the floor's.
        return {
            "accepted_by": BAND_ACCEPTED_BY,
            "band_admission": p.get("band_admission") or band_acceptance_marker(),
        }
    if p.get("accepted_by") != AUTO_ACCEPTED_BY:
        return {}
    return {
        "accepted_by": AUTO_ACCEPTED_BY,
        "auto_acceptance": p.get("auto_acceptance")
        or auto_acceptance_marker(DEFAULT_AUTO_APPROVE_THRESHOLD),
    }


# ── Below-floor proposals (#1364) ────────────────────────────────────────────
# This module has exactly one writer of `status: "approved"` — the gate below —
# and no review route exists anywhere else: no route in `app/routers/`, no MCP
# tool, nothing under `web/src/`, and none of the CLI flags takes a proposal id.
# So a proposal this gate refuses is not deferred, it is terminal. Measured
# 2026-09-22 over the live proposals file: of the 200 proposals Stage 2 has ever
# classified, 139 (69.5 %) sit below the floor, their maximum score is 0.84 and
# they have produced zero edges — while staying byte-identical to the proposals
# Stage 2 has never reached, because the refusal path only did `continue`.
# The field below is the whole fix: it names the gate and the number, and is
# deliberately NOT a status. Whether the floor should move, whether a review
# route should be built for this band, or whether it should land as bare
# `INFERRED` edges is a graph-quality call with documented pressure in both
# directions (#1364 human_clauses 1-2), so a row awaiting that decision has to
# stay pending and re-admittable.
AWAITING_REVIEW_FIELD = "awaiting_review"
LLM_CLASSIFICATION_SOURCE = "llm"

# ── The 0.70-0.84 band (#1653) ───────────────────────────────────────────────
# #1364's ruling: land the band as INFERRED `co_accessed` edges behind a flag,
# expirable, no review UI (nobody will staff one), and keep it only on a
# non-inferior recall score. The pool is real — measured 2026-09-27 over the live
# proposals file, 22 pending LLM-classified rows under the floor and none
# carrying `accepted_by`, in two modes (11 @ 0.53, 11 @ 0.80). A fixed 0.70 floor
# therefore admits half of it and nothing decides the order, so admission is by
# RANK under a cap: the score is a classifier's ordering, not a probability, and
# recalibrating it to a threshold it was never calibrated for is the mistake the
# item's Notes warn against.
#
# Everything here is opt-in: `DEFAULT_AUTO_APPROVE_THRESHOLD` stays 0.85, and the
# flag-off path is byte-identical to #1364's, including the report line.
BAND_ACCEPTED_BY = "band"
BAND_FLOOR = 0.70
#: Exclusive: the floor is its own gate and the band must not reach it, or the
#: two admission routes would both claim the same row.
BAND_CEILING = DEFAULT_AUTO_APPROVE_THRESHOLD
#: How many in-band rows one night may admit, most confident first.
BAND_DEFAULT_CAP = 10
#: Days a band edge lives. The band is unreviewed by construction, so its edges
#: carry their own removal route instead of waiting for one (#1653's rollback
#: clause asks who bulk-expires them; this field is what makes that a `WHERE`).
BAND_DEFAULT_TTL_DAYS = 45
BAND_EXPIRES_FIELD = "band_expires_at"
BAND_EXPIRY_REASON = "band_admission_ttl"
#: The 48 h the floor gate waits before admitting; the band shares it.
AUTO_APPROVE_AGE_HOURS = 48


# ── Retiring the below-band pool at a bounded age (#1842) ────────────────────
# A row under `BAND_FLOOR` is refused by both gates: too low for the floor, too
# low for the band, and `awaiting_review` says plainly that no review route
# exists. That is a correct verdict and it used to be the end of the row's story,
# which is how the pool grew: measured 2026-09-29 over the live proposals file,
# 18 of 150 pending rows sit under 0.70 and nothing about the file will ever
# change that. Retiring one at an age bound turns an unbounded accumulation into
# a bounded one *without* deciding the question #1364 left open — a retired row
# records that the pipeline declined to adjudicate it, not that the score was
# wrong. If the owed-check ruling is that the 0.53 mode should land as edges, the
# change is to `BAND_FLOOR` and this gate simply stops catching those rows.
REJECTED_STATUS = "rejected"
REJECTED_REASON_FIELD = "rejected_reason"
#: How many days a below-band row may stay pending before this run retires it.
#: Comfortably longer than `AUTO_APPROVE_AGE_HOURS`, so no row is ever retired
#: while some gate in this module could still have admitted it, and short enough
#: that the pool has a ceiling instead of only the out-of-band wholesale file
#: replacement that has bounded it so far.
BELOW_FLOOR_RETIRE_DAYS = 30


def below_floor_retirement_reason(
        threshold: float = DEFAULT_AUTO_APPROVE_THRESHOLD,
        days: int = BELOW_FLOOR_RETIRE_DAYS) -> str:
    """Text naming both facts about a retired row: the gate it could not clear —
    spelled with `awaiting_review_marker`, so the mark it carried while pending
    and the record it leaves behind quote the same gate — and the age bound that
    ended the wait. A row's `rejected` status without this text would read as a
    verdict on its score rather than as an expiring patience."""
    return (f"{awaiting_review_marker(threshold)}; retired unreviewed after "
            f"{days} days pending")


def _proposed_age_days(p: dict, now: datetime) -> Optional[float]:
    """Days since `proposed_at`, or None when the row carries no age to measure.

    Deliberately stricter than `_cooled_off`, which admits a row with no
    `proposed_at` because *not landing it* is the safe failure there. Here the
    safe failure is the other way: a missing or unparseable stamp is not evidence
    that 30 days passed, so an undated row keeps its pending mark and stays
    re-admittable until it carries a date that can age.
    """
    proposed_at = p.get("proposed_at", "")
    if not proposed_at:
        return None
    try:
        dt = datetime.fromisoformat(str(proposed_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (now - dt).total_seconds() / 86400.0


def below_band_and_aged_out(p: dict, *, now: datetime,
                            floor: float = BAND_FLOOR,
                            days: int = BELOW_FLOOR_RETIRE_DAYS) -> bool:
    """True for the rows this gate retires: pending, scored by Stage 2, under the
    band floor, and older than `days`.

    `floor`, not `DEFAULT_AUTO_APPROVE_THRESHOLD`, is the line. The 0.70-0.84
    band is a live route that can still admit a row, so a row above it is not
    eligible no matter how old it is — retiring it would delete a decision the
    band's recall A/B (#1653) has not finished making. Below 0.70 the row is
    outside every route in this module, which is what makes ageing it out a
    housekeeping act rather than a graph-quality one. The
    `classification_source: llm` discipline is #773's again: a `co-access` row
    under 0.70 has never been scored, and retiring unscored rows would
    silently delete proposals Stage 2 has not read yet.
    """
    if p.get("status") != "pending":
        return False
    if p.get("classification_source") != LLM_CLASSIFICATION_SOURCE:
        return False
    if float(p.get("confidence", 0) or 0) >= floor:
        return False
    age = _proposed_age_days(p, now)
    return age is not None and age > days


def retire_below_band_unreviewed(
        proposals: list[dict], *, now: Optional[datetime] = None,
        threshold: float = DEFAULT_AUTO_APPROVE_THRESHOLD,
        days: int = BELOW_FLOOR_RETIRE_DAYS) -> int:
    """Move aged below-band rows to `status: "rejected"`; return how many.

    Runs after both gates, so a row the floor or the band admitted is already
    `approved` and cannot be seen here. It writes the proposals file only:
    `land_approved_edges` skips any status but `approved` and Stage 2's candidate
    filter requires `pending`, so a retired row inserts no edge, expires no edge
    and is never re-classified. The `awaiting_review` mark goes with the pending
    status — a row whose record says it retired must not also say it waits.
    """
    moment = now or datetime.now(timezone.utc)
    retired = 0
    for p in proposals:
        if not below_band_and_aged_out(p, now=moment, days=days):
            continue
        p["status"] = REJECTED_STATUS
        p[REJECTED_REASON_FIELD] = below_floor_retirement_reason(threshold, days)
        p.pop(AWAITING_REVIEW_FIELD, None)
        retired += 1
    return retired


def band_acceptance_marker(floor: float = BAND_FLOOR,
                           ceiling: float = BAND_CEILING) -> str:
    """Text naming the gate that admitted a band edge: its name, both numbers of
    the band it admitted on, and that nobody reviewed it. The band's mirror of
    `auto_acceptance_marker`, spelled differently on purpose so the two
    admissions never read as one (#1653 clause 3)."""
    return f"band_admitted@{floor:g}-{ceiling:g}, unreviewed"


def in_acceptance_band(p: dict, floor: float = BAND_FLOOR,
                       ceiling: float = BAND_CEILING) -> bool:
    """True for a row the band could admit: pending, scored by Stage 2, and
    scoring `floor <= confidence < ceiling`.

    The same `classification_source: llm` discipline as
    `below_auto_approve_floor`: an unscored co-access row's confidence is Stage
    1's weight, not a verdict, and admitting those would put a rank on a number
    that ranks nothing.
    """
    if p.get("status") != "pending":
        return False
    if p.get("classification_source") != LLM_CLASSIFICATION_SOURCE:
        return False
    conf = float(p.get("confidence", 0) or 0)
    return floor <= conf < ceiling


def select_band_admissions(proposals: list[dict], cap: int = BAND_DEFAULT_CAP,
                           floor: float = BAND_FLOOR,
                           ceiling: float = BAND_CEILING) -> list[dict]:
    """The in-band rows one run may admit: most confident first, at most `cap`.

    Rank, not recalibration. Ties break on `proposed_at` then the pair itself, so
    the selection is a function of the pool and not of dictionary order — a cap
    that cut differently per run could quietly admit a different edge each night.
    """
    if cap <= 0:
        return []
    ranked = sorted((p for p in proposals if in_acceptance_band(p, floor, ceiling)),
                    key=lambda p: (-float(p.get("confidence", 0) or 0),
                                   str(p.get("proposed_at", "")),
                                   str(p.get("source", "")),
                                   str(p.get("target", ""))))
    return ranked[:cap]


def band_landing_fields(p: dict, *, now: Optional[datetime] = None,
                        ttl_days: int = BAND_DEFAULT_TTL_DAYS) -> dict:
    """Store fields that make a band edge expirable, or `{}` for any other row.

    `edges.expired_at`/`expired_reason` are existing columns and the
    active-uniqueness index is partial (`WHERE expired_at IS NULL`), so an
    expired band edge neither shows to readers nor blocks the same pair being
    proposed again later. A row that carries no `band_expires_at` — a hand-edited
    proposals file — still expires, from the shipped TTL rather than never.
    """
    if p.get("accepted_by") != BAND_ACCEPTED_BY:
        return {}
    expires = p.get(BAND_EXPIRES_FIELD)
    if not expires:
        base = now or datetime.now(timezone.utc)
        expires = (base + timedelta(days=ttl_days)).isoformat()
    return {"expired_at": expires, "expired_reason": BAND_EXPIRY_REASON}


def _cooled_off(p: dict, now: datetime) -> bool:
    """True when a pending row is old enough to be admitted without a human.

    The 48 h wait is the one discipline the floor gate had that a band admission
    must not quietly drop: a proposal is not landed the night it appeared. An
    empty `proposed_at` admits (there is nothing to age against); an unparseable
    one refuses — the behaviour the floor loop had inline before this helper
    existed, which is what both gates now share.
    """
    proposed_at = p.get("proposed_at", "")
    if not proposed_at:
        return True
    try:
        dt = datetime.fromisoformat(proposed_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    return (now - dt) >= timedelta(hours=AUTO_APPROVE_AGE_HOURS)


def awaiting_review_marker(threshold: float) -> str:
    """Text naming the gate that refused a classified proposal and the number it
    missed. The mirror of `auto_acceptance_marker`: one names the gate that let
    an edge through, this one names the gate that did not and says plainly that
    no route is left to overrule it."""
    return f"below_auto_approve_floor@{threshold:g}, no review route exists"


def below_auto_approve_floor(p: dict,
                             threshold: float = DEFAULT_AUTO_APPROVE_THRESHOLD) -> bool:
    """True for the dead-end pool: Stage 2 spent an LLM call on the row, its own
    score is under the floor, and nothing else is going to move it.

    Only `classification_source: llm` counts. A `co-access` row under the floor
    is a proposal Stage 2 has not scored yet — its confidence is Stage 1's
    weight, not a verdict — and marking those too would stamp every pending row
    and distinguish nothing, which is the #773 lesson applied one gate later.
    """
    return (p.get("status") == "pending"
            and p.get("classification_source") == LLM_CLASSIFICATION_SOURCE
            and float(p.get("confidence", 0) or 0) < threshold)


def acceptance_band_counts(proposals: list[dict],
                           threshold: float = DEFAULT_AUTO_APPROVE_THRESHOLD) -> dict:
    """The two numbers that tell a productive night from one that classified rows
    into a dead end: what the floor let through, and what it refused with nobody
    left to overrule the refusal."""
    auto_approved = sum(1 for p in proposals
                        if p.get("accepted_by") == AUTO_ACCEPTED_BY)
    below_floor = sum(1 for p in proposals if below_auto_approve_floor(p, threshold))
    # Counted separately and never folded into `auto_approved`: which of the two
    # unreviewed gates admitted a row is the question the recall A/B has to
    # answer, and the row already carries the answer (#1653).
    band_admitted = sum(1 for p in proposals if p.get("accepted_by") == BAND_ACCEPTED_BY)
    # Its own number, because retiring a row takes it out of `below_floor`: that
    # count tests `status == "pending"`, so every retirement shrinks it by one and
    # the pool #1364 made visible would silently empty while the same total rows
    # sat one status over. The two numbers together are the honest statement of
    # how big the dead end is (#1842).
    retired = sum(1 for p in proposals if p.get("status") == REJECTED_STATUS)
    return {"auto_approved": auto_approved, "below_floor": below_floor,
            "band_admitted": band_admitted, "retired": retired}


def format_acceptance_band(proposals: list[dict],
                           threshold: float = DEFAULT_AUTO_APPROVE_THRESHOLD) -> str:
    """One line, every acceptance count, floor named. Printed by `--stats` and by
    the approve run, which are the two surfaces task #51 reads and reports from;
    before this its report could say "auto-approved: 0" after a night that
    classified 28 rows and left all 28 inert, and nothing distinguished that
    from a night with nothing to classify (#1364). The band suffix appears only
    with a band row (#1653) and the retired suffix only with a retirement
    (#1842), so a plain night still prints the sentence exactly as it shipped."""
    c = acceptance_band_counts(proposals, threshold)
    line = (f"Auto-approve floor {threshold:g}: auto-approved {c['auto_approved']} "
            f"| {c['below_floor']} LLM-classified below the floor, awaiting a "
            f"review that does not exist")
    if c["band_admitted"]:
        # Appended only when a band row exists, so a floor-only run prints this
        # line exactly as #1364 shipped it.
        line += (f" | {c['band_admitted']} admitted by the {BAND_FLOOR:g}-"
                 f"{threshold:g} band (rank-capped, expiring)")
    if c["retired"]:
        # Same rule as the band suffix: a run that retired nothing grows no
        # suffix, so every pre-#1842 assertion about this line's exact text still
        # holds. When it does fire the number is the point — the `below_floor`
        # count above has already stopped counting these rows.
        line += (f" | {c['retired']} below-floor rows retired unreviewed after "
                 f"{BELOW_FLOOR_RETIRE_DAYS}d")
    return line


def auto_approve_strong(proposals: list[dict],
                        threshold: float = DEFAULT_AUTO_APPROVE_THRESHOLD, *,
                        band: bool = False,
                        band_cap: int = BAND_DEFAULT_CAP,
                        band_ttl_days: int = BAND_DEFAULT_TTL_DAYS) -> int:
    """Auto-approve proposals above confidence threshold that are >48h old, and —
    only with `band=True` — the top `band_cap` of the 0.70-0.84 band.

    This is an automatic acceptance, not a review, so each flipped proposal is
    marked as such (`accepted_by` + the threshold that admitted it) and
    `land_approved_edges` carries the mark onto the edge (#773). A proposal this
    gate refuses is marked too — with `awaiting_review` and its status left
    `pending` — because the refusal is terminal and used to leave no trace at
    all (#1364).

    The band is a second gate, not a lower floor: `threshold` stays 0.85, the
    floor loop runs untouched and first, and a band row is marked
    `accepted_by: band` with `band_acceptance_marker()` and a
    `band_expires_at` (#1653). It is off by default because the ruling keeps the
    band only on a non-inferior recall score, and that measurement needs the
    edges to exist first — the flag is what lets the A/B run without shipping
    the admission to every night.

    Both gates leaving, `retire_below_band_unreviewed` ages out the rows neither
    can ever admit — under `BAND_FLOOR`, LLM-scored, older than
    `BELOW_FLOOR_RETIRE_DAYS` — to a terminal `rejected` status. The returned
    count is admissions only, never retirements (#1842).
    """
    now = datetime.now(timezone.utc)
    approved = 0
    for p in proposals:
        if p.get("status") != "pending":
            continue
        if p.get("confidence", 0) < threshold:
            # Name the refusal instead of falling through it silently. Only a
            # row Stage 2 actually scored, and only the row's own gate value —
            # a mark on a proposal that was never adjudicated would be the same
            # undiscriminating stamp #773 refused to land.
            if p.get("classification_source") == LLM_CLASSIFICATION_SOURCE:
                p[AWAITING_REVIEW_FIELD] = awaiting_review_marker(threshold)
            continue
        if not _cooled_off(p, now):
            continue
        p["status"] = "approved"
        p["accepted_by"] = AUTO_ACCEPTED_BY
        p["auto_acceptance"] = auto_acceptance_marker(threshold)
        # Admitted — by a lower floor than the one that refused it, if it ever
        # carried the mark. An approved row must not keep saying it waits.
        p.pop(AWAITING_REVIEW_FIELD, None)
        approved += 1

    if band:
        expires = (now + timedelta(days=band_ttl_days)).isoformat()
        for p in select_band_admissions(proposals, cap=band_cap, ceiling=threshold):
            # Same cooling-off discipline as the floor, and the same reason: an
            # in-band row that appeared tonight is not landed tonight.
            if not _cooled_off(p, now):
                continue
            p["status"] = "approved"
            p["accepted_by"] = BAND_ACCEPTED_BY
            p["band_admission"] = band_acceptance_marker(ceiling=threshold)
            p[BAND_EXPIRES_FIELD] = expires
            p.pop(AWAITING_REVIEW_FIELD, None)
            approved += 1

    # Last, after both gates have had their chance at every row: the ones they
    # cannot admit are aged out rather than left pending forever. Not folded into
    # `approved` — a retirement is the opposite of an admission, and `cmd_approve`
    # prints that counter as the night's landing count (#1842).
    retire_below_band_unreviewed(proposals, now=now, threshold=threshold)
    return approved


def _trajectory_bucket(key: str, prefix: str) -> str:
    """The `YYYY-MM-DD` of the trajectory file that holds `key` (#1154).

    The id prefix is a label, not a clock: one minter wrote it in UTC until
    2026-09-24, and the bucket comes from the session body's timestamp in
    local time (`trajectory_date_key`), so a UTC-prefixed session made after
    17:00 local sits in the file dated the day BEFORE its prefix. The prefix
    date and its two neighbours are the only candidates either clock can
    produce; each is checked for the row, and the prefix date is the answer
    only when none holds it (not extracted yet, or the file is gone).
    """
    try:
        day = datetime.strptime(prefix, "%Y%m%d").date()
    except ValueError:
        return f"{prefix[:4]}-{prefix[4:6]}-{prefix[6:]}"
    for offset in (0, -1, 1):
        name = (day + timedelta(days=offset)).isoformat()
        path = TRAJECTORY_DIR / f"{name}.jsonl"
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if key not in line:
                        continue
                    try:
                        if json.loads(line).get("session_key") == key:
                            return name
                    except (ValueError, AttributeError):
                        continue
        except OSError:
            continue
    return day.isoformat()


def provenance_pointer(p: dict) -> Optional[str]:
    """Resolve a proposal back to the trajectory evidence behind it.

    Proposals carry their sessions under `evidence.sessions` (written by
    cmd_incremental). The keys this used to read — `evidence_trajectory` and
    `source_doc` — are written by nothing, so all 33 conversation edges landed
    with source_doc NULL and the claim that approved links are auditable did
    not hold (#420). `evidence_trajectory` is still honoured for proposals that
    carry it.
    """
    sessions = [s for s in (p.get("evidence") or {}).get("sessions") or []
                if isinstance(s, str) and s]
    if sessions:
        first = sessions[0]
        m = re.search(r"(\d{8})", first)
        if m:
            bucket = _trajectory_bucket(first, m.group(1))
            ptr = f"_pipeline/trajectories/{bucket}.jsonl#{first}"
        else:
            ptr = f"sessions/{first}"
        if len(sessions) > 1:
            ptr += f" (+{len(sessions) - 1} more)"
        return ptr
    return p.get("evidence_trajectory") or p.get("source_doc") or None


def _active_conversation_edge(st, source: str, target: str) -> Optional[dict]:
    """The store's active conversation-origin edge on this pair, either direction.

    Why the direction is not part of the key: Stage 1 aggregates undirected
    co-occurrence, so `(a, b)` and `(b, a)` are one pair seen twice, and the
    defect #3364 closes is exactly two live rows on one pair. `edges.add` matches
    `source`, `target` AND `type`, so it catches the repeat only when Stage 2 kept
    the same verdict — a pair re-classified between the lost stamp and the re-run
    slips straight past it. This lookup is what `land_approved_edges` cannot do
    through `find_active`.

    Only conversation-origin rows: an extractor-derived edge on the same pair is a
    different route's claim and must not silence #51's landing.
    """
    rows = st._query(
        "SELECT * FROM edges WHERE expired_at IS NULL AND origin=? "
        "AND ((source=? AND target=?) OR (source=? AND target=?))",
        (EDGE_ORIGIN, source, target, target, source))
    return dict(rows[0]) if rows else None


def land_approved_edges(proposals: list[dict]) -> int:
    """Write approved links into the edge store, typed and attributable.

    Approving a proposal used to change a status field in a JSON file that
    nothing downstream read, so this task produced no graph. Each approved pair
    becomes an edge of the type Stage 2 classified — co_accessed only when
    nothing classified it — with provenance INFERRED and a pointer to the
    trajectory session that evidenced it, which is what makes it visible to
    retrieval and auditable afterwards. Each row also carries how it was
    accepted — see `acceptance_fields` — because most of what lands here was
    never read by anyone (#773).

    A pair whose (source, target) already holds an active conversation-origin edge
    is stamped with that edge's id and lands nothing, whatever relation type this
    proposal now carries: the proposal's own `edge_id` cannot be the only guard,
    because the 2026-10-25 save race deleted six of those stamps while their edges
    stayed in the store, and `edges.add` matches `type` exactly, so the re-run of a
    re-classified pair would have put a second active edge on one pair (#3364).
    """
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
    from app.kg_store import StoreUnavailable, store

    landed = 0
    reused = 0
    auto_marked = 0
    band_marked = 0
    band_unexpired = 0
    unattributed = 0
    try:
        st = store()
    except StoreUnavailable as exc:
        print(f"  [edges] store unavailable ({exc}); nothing landed")
        return 0
    with st.transaction():
        for p in proposals:
            if p.get("status") != "approved" or p.get("edge_id"):
                continue
            src, tgt = p.get("source"), p.get("target")
            if not src or not tgt or src == tgt:
                continue
            # Direction is enforced at this seam too, not only at emit (#4914). A
            # proposal row classified before the emit fix — or approved by another
            # route, or hand-edited — is already in the file and still lands here,
            # so a fix that lived only in `cmd_classify` would keep writing
            # older-source edges. `orient_relation` is a no-op on a symmetric type
            # (`related_to`, `conflicts_with`) and on a pair whose dates are not
            # both readable, so it cannot move the 713 active `related_to` edges or
            # the 6 `conflicts_with` ones measured in the store on 2026-12-06.
            rel_type, src, tgt = orient_relation(
                p.get("type") or p.get("relation_type") or "co_accessed", src, tgt)
            # An edge with no provenance pointer is unauditable, which is the
            # one thing the 2026-09-04 landing path promised. Leave it approved
            # and unscored instead of writing another NULL-source_doc row.
            source_doc = provenance_pointer(p)
            if not source_doc:
                unattributed += 1
                continue
            acceptance = acceptance_fields(p)
            # A band edge arrives already carrying its own removal date
            # (#1653); every other row lands with `expired_at` NULL as before.
            expiry = band_landing_fields(p)
            # Idempotence against the STORE, not only against this row's own stamp
            # (#3364). The skip at the top of the loop trusts `edge_id`, and on
            # 2026-10-25 the classify run's whole-file save deleted six of those
            # stamps while the edges they authorised stayed in the store — so those
            # pairs came back the next night as `approved` with no stamp. `add` is
            # idempotent for the same type (it returns the already-active row's id),
            # but it matches `type` exactly and this call never uses `retype`, so a
            # pair Stage 2 re-classified under a different relation in the meantime
            # would insert a SECOND active conversation edge — the #1161 class the
            # store guards elsewhere. Stamp the existing edge instead of inserting:
            # one active conversation edge per pair, whichever type was chosen.
            existing = _active_conversation_edge(st, src, tgt)
            if existing is not None:
                p["edge_id"] = int(existing["id"])
                reused += 1
                if acceptance:
                    auto_marked += 1
                if expiry:
                    # The same reading as the `prior_active` branch below: the band
                    # does not retire an edge it did not admit, and this one it did
                    # not create.
                    band_unexpired += 1
                continue
            # `edges.add` returns the id of an ALREADY ACTIVE row on this pair
            # rather than inserting a second one, so a band row whose pair the
            # floor admitted weeks ago would otherwise have its expiry applied to
            # that edge — expiring a DERIVED edge nobody admitted through the
            # band. Read the pair first and only expire a row this call created.
            prior_active = (st.edges.find_active(
                                src, tgt, rel_type)
                            if expiry else None)
            # The row and the edge are one claim, so the row is re-pointed with
            # the edge: leaving `source`/`target` on the older document while the
            # stored verb was flipped would leave the proposal file and
            # `kg.sqlite` asserting opposite directions about the same pair.
            p["type"], p["source"], p["target"] = rel_type, src, tgt
            edge_id = st.edges.add({
                "source": src, "target": tgt,
                # Proposals carry the Stage-2 verdict under `type`; the key read
                # here before (`relation_type`) is written by nothing, so the
                # classification was discarded and every edge landed as
                # co_accessed (116 proposals carried a type, 33 edges landed,
                # all co_accessed — #420). `rel_type` is that verdict folded to
                # its canonical verb, so no inverse spelling ever reaches the
                # store, where retrieval would weight it at 0.3 and refuse to
                # walk it (#4914).
                "type": rel_type,
                # The classifier's own score, copied through untouched on
                # purpose: the acceptance marker below is the discrimination,
                # not a re-score (#773).
                "confidence": float(p.get("confidence", 0.85)),
                "provenance": "INFERRED",
                "source_doc": source_doc,
                "evidence": (p.get("reason") or "")[:500] or None,
                **acceptance,
                **expiry,
            }, origin=EDGE_ORIGIN)
            p["edge_id"] = edge_id
            landed += 1
            if acceptance:
                auto_marked += 1
            if expiry:
                # `edges.add` always inserts an ACTIVE row, so the band's expiry
                # is a separate `edges.expire(edge_id, reason, at=...)` carrying
                # the row's own band date. Read that consequence precisely:
                # every reader in `app/kg_store.py` selects `expired_at IS NULL`,
                # so an edge that arrives with its expiry already stamped is in
                # the store but NOT recalled by anything. That is the letter of
                # #1653's clause 4 and of "expirable", and the recall A/B this
                # band is kept only on will therefore read non-inferior because
                # the edges are invisible, not because they are harmless — the
                # owed ruling names exactly that vacuity risk. Loud here, so no
                # reader mistakes this for a measured acceptance.
                if prior_active is not None and prior_active["id"] == edge_id:
                    band_unexpired += 1
                else:
                    st.edges.expire(edge_id, expiry["expired_reason"],
                                    at=expiry["expired_at"])
                    band_marked += 1
    if landed:
        # Byte-identical to the #773 line whenever no band row is in the batch.
        # Band rows sit inside `auto_marked` (they carry an acceptance marker
        # too) and the line below separates them, so a floor-only night reads
        # exactly as it did before #1653.
        print(f"  [edges] {landed} landed — {auto_marked} auto-approved and "
              f"stamped accepted_by={AUTO_ACCEPTED_BY} with the admitting "
              f"threshold (unreviewed), {landed - auto_marked} accepted by "
              f"another route and left unmarked")
    if reused:
        # `landed` stayed at zero for these, so the store total does not move and
        # the tripwires above stay honest: a run that re-authorised six edges it had
        # already written reports six re-stamped rows, not six new edges (#3364).
        print(f"  [edges] {reused} approved pair(s) already held an active "
              f"{EDGE_ORIGIN}-origin edge and were stamped with that edge's id "
              f"instead of landing a second row — one active conversation edge per "
              f"pair, whichever relation type the proposal now carries")
    if band_marked or band_unexpired:
        print(f"  [edges] of those, {band_marked} arrived through the "
              f"{BAND_FLOOR:g}-{BAND_CEILING:g} band and carry "
              f"expired_at={BAND_DEFAULT_TTL_DAYS}d out with "
              f"expired_reason={BAND_EXPIRY_REASON} — so no active reader "
              f"recalls them (every store read is `expired_at IS NULL`), and "
              f"one bulk expiry over that reason is the whole rollback. The "
              f"floor's edges expire nothing.")
    if band_unexpired:
        print(f"  [edges] {band_unexpired} band pair(s) already had an active "
              f"edge from another route and were left unexpired — the band does "
              f"not retire an edge it did not admit")
    if unattributed:
        print(f"  [edges] {unattributed} approved proposal(s) carry no evidence "
              f"sessions or trajectory pointer — not landed")
    return landed


def count_store_conversation_edges():
    """Read back how many ``origin='conversation'`` rows the store actually holds.

    ``landed`` is this run's insert counter, so a run that lands nothing prints
    ``Edges landed in the store: 0`` whether the graph this job built over weeks is
    sitting in the store or vanished from it overnight — a rebuild `swap` renames
    the live store to quarantine, and a proposal that already carries an `edge_id`
    is skipped forever by `land_approved_edges`, so the next run cannot re-create
    the rows. The job's own report surface reads `Auto-approved: 0` beside `Edges
    landed in the store: 0` as a quiet night, which is how a landing path that
    produced no graph stayed invisible for a month (#1584, #1664). This count is
    what separates the two: a total that drops between runs is the loss, visible in
    the run after it instead of never.

    Counted over every row carrying that origin, expired ones included, exactly as
    the report line names it — so a legitimate expiry reads as a drop here too, and
    the number stays a tripwire for a human rather than a verdict.

    Returns ``None`` when the store is unreachable: "cannot tell" and "zero" are
    different statements, and printing 0 for an absent store would manufacture the
    very healthy-looking empty report this exists to disambiguate.
    """
    from app.kg_store import StoreUnavailable, store
    try:
        st = store()
    except StoreUnavailable:
        return None
    return int(st._query(
        "SELECT count(*) AS n FROM edges WHERE origin='conversation'")[0]["n"])


# ── One-off correction (#4914) ───────────────────────────────────────────────

#: What the flipped-away row carries in `expired_reason`, so one SELECT over that
#: column finds every edge this correction touched, and finds none the second time.
DIRECTION_FIX_REASON = "#4914 direction inverted: source predates target"

#: The columns copied onto the corrected row. The pair's claim is unchanged — only
#: which end is the subject — so everything the original row asserted about
#: strength, attribution and evidence must survive the flip intact. A corrected
#: edge that lost its `source_doc` would be exactly the unauditable row
#: `land_approved_edges` refuses to write (#420), and one that lost its
#: `confidence` would re-enter the acceptance band it already passed.
DIRECTION_PASSTHROUGH_COLUMNS = ("confidence", "provenance", "source_doc",
                                 "evidence", "classifier_model", "classifier_meta")

#: Keys stripped out of a row's `extra` payload before it rides along on the
#: corrected row: the pair's endpoints and lifecycle belong to the new row, and
#: `retype` sets `superseded_edge_id` itself.
DIRECTION_DENY_FIELDS = ("source", "target", "id", "origin", "type", "expired_at",
                         "expired_reason", "superseded_edge_id", "created_at")


def count_direction_fix_expired_edges() -> Optional[int]:
    """How many ``origin='conversation'`` rows the #4914 correction expired.

    ``retype`` moves a corrected pair to a NEW row and leaves the original behind
    expired with ``DIRECTION_FIX_REASON``, while the approving proposal row keeps
    its single ``edge_id`` — so the expired original is a store row that is never
    stamped and never deleted. ``count_store_conversation_edges()`` counts it on
    purpose (#1584), which left the file-vs-store comparison permanently unequal:
    six consecutive #51 nights printed the #3364 line over a gap of nothing but
    these rows, and two of those reports attributed a stamp clobber that had not
    happened. This is the count that comparison sets aside.

    Counted BY REASON, never as a stored number: ``--fix-directions`` is a manual
    flag and every run leaves its flipped originals in the store, so the class
    only grows — the gap the line printed was 8 on 2026-12-07 and 9 from
    2026-12-08 onward, and grows again at the next correction.

    Returns ``None`` when the store is unreachable, for the same reason as
    ``count_store_conversation_edges()``: an unknown here must not read as "zero
    set aside", which is the exact shape that re-opens the false divergence.
    """
    from app.kg_store import StoreUnavailable, store
    try:
        st = store()
    except StoreUnavailable:
        return None
    return int(st._query(
        "SELECT count(*) AS n FROM edges WHERE origin=? "
        "AND expired_at IS NOT NULL AND expired_reason=?",
        (EDGE_ORIGIN, DIRECTION_FIX_REASON))[0]["n"])


# ── The content-date fallback (#4922) ────────────────────────────────────────
#
# `orient_relation` decides a date-directed pair by its PATH dates or not at all,
# and it must stay that way: it is the function the classify and land emit paths
# call, so giving it a file read would orient a NEWLY classified pair against a
# document that may not exist by the time the row is read, and would make the
# emitted triple a function of the corpus rather than of the verdict.
#
# That leaves the `-latest` snapshot family permanently undecidable by the path arm,
# because the rolling half of the name carries no date token. #4914's owed ruling
# could not order these rows and said no round should guess. But a guess is not the
# only alternative to silence: the two documents state their own dates, and the
# rolling note's `updated:` is the measurement of which one was last written. Live
# edge 99338 is the case — it points from
# `projects/ai/tools/autonomous-systems-failure-patterns-20261021.md` to
# `…-latest.md` at confidence 0.95, while the two files read
# `updated: 2026-10-21T08:20:00Z` and `updated: 2026-11-01T17:22:57Z`, and the
# rolling note's description says its mechanism was "corrected 2026-11-01 against
# ddf66a6d". The row asserts the snapshot supersedes the note that corrects it.
#
# So the correction command — the one surface that is re-runnable and exists to
# compare a stored claim against the corpus — is allowed to read. The emit seam is
# not, and `test_the_content_date_read_lives_in_the_command_and_not_in_the_orient_seam`
# is what keeps that asymmetry from being quietly unified.

#: The front-matter keys that carry a document's own date, tried in this order.
#: Exactly the two #4922 names. `timestamp:` is deliberately absent: on a vault
#: note it records the write that indexed it, not the document's content, which is
#: the very confusion this fallback exists to resolve rather than repeat.
CONTENT_DATE_KEYS = ("updated", "date")

#: One of those keys as it stands at column 0 of the front-matter block. Anchored
#: because a `description:` that quotes "updated: 2026-10-21" mid-sentence is prose
#: about a date, not the note's date — the knowledge-write job's descriptions quote
#: dated commits constantly.
_FM_DATE_LINE_RE = re.compile(r"^(updated|date)[ \t]*:[ \t]*(.*)$", re.MULTILINE)

#: A document name that states which member of its family it is: a trailing date
#: token (the ISO `2026-10-21` and the compact `20261021` spellings, as
#: `_ENDPOINT_DATE_RE` already folds them) or the rolling `-latest`. Requiring the
#: token on BOTH names is what makes a pair a snapshot-and-rolling pair rather than
#: two documents that happen to share a stem prefix, and it is the population #4922
#: measured: of the 86 active conversation-origin date-directed rows, 77 have at
#: least one unreadable path date and exactly 2 of those are same-family pairs.
_FAMILY_TOKEN_RE = re.compile(
    r"^(?P<stem>.+)[-_](?:latest|20\d\d-?\d\d-?\d\d)$", re.IGNORECASE)


def _doc_family(rel: Optional[str]) -> Optional[str]:
    """`'directory|stem'` for the document family one endpoint names, else None.

    The stem is everything before the family token, so
    `projects/ai/tools/autonomous-systems-failure-patterns-20261021.md` and
    `projects/ai/tools/autonomous-systems-failure-patterns-latest.md` both come back
    `projects/ai/tools|autonomous-systems-failure-patterns` and compare equal. The
    directory is part of the key because a stem alone would pair a note with the
    snapshot of a DIFFERENT note that shares its name in another segment.

    None for a name carrying no token (`knowledge/foo.md`), for a non-markdown path,
    and for a stem that would be empty once the token goes — an empty family is a
    wildcard, and every `-latest.md` in a directory would share it.
    """
    if not rel or not isinstance(rel, str):
        return None
    text = rel.strip().strip("'\"")
    if not text.endswith(".md"):
        return None
    path = PurePosixPath(text)
    match = _FAMILY_TOKEN_RE.match(path.stem)
    if not match:
        return None
    return f"{path.parent}|{match.group('stem')}"


def _vault_doc(rel: Optional[str]) -> Optional[Path]:
    """The endpoint's file under `VAULT`, or None if it is not a readable file there.

    Resolved through the module `VAULT` and nothing else, so a caller that pointed
    the module at another root gets a read under that root — which is what makes the
    tests hermetic and the command honest about which corpus it corrected. An
    absolute path, a `~`-spelling that survives the prefix strip, and anything that
    resolves outside the root are all refused: a path the caller did not name is not
    a file this command may read.
    """
    if not rel or not isinstance(rel, str):
        return None
    text = rel.strip().strip("'\"")
    for prefix in OBSIDIAN_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if not text or text.startswith("~") or PurePosixPath(text).is_absolute():
        return None
    try:
        root = Path(VAULT).resolve()
        doc = (root / text).resolve()
    except OSError:
        return None
    if not doc.is_relative_to(root) or not doc.is_file():
        return None
    return doc


def _frontmatter_date(doc: Path) -> Optional[str]:
    """The `YYYY-MM-DD` a document's own front matter gives it, else None.

    The block comes from `app.frontmatter.front_matter_text`, the vault's one fence
    reader, so a CRLF note and a note whose fence is missing are read the same way
    every other reader reads them (and a missing or unreadable file has already been
    refused by `_vault_doc`). `CONTENT_DATE_KEYS` order, first parsable value wins.

    The value is anchored, not searched: `endpoint_date`'s finditer is right for a
    PATH, where any date is a naming date, but a front-matter value that reads
    `last Thursday`, or a bare year, or a date that is not a real day
    (`20261345`), has no content date and gets None rather than a near miss. Folded
    to `YYYY-MM-DD` so this arm and the path arm compare at one granularity: two
    notes updated on the same day are equal here, and equal is not flipped.
    """
    block = front_matter_text(doc)
    if not block:
        return None
    for key in CONTENT_DATE_KEYS:
        for match in _FM_DATE_LINE_RE.finditer(block):
            if match.group(1).lower() != key:
                continue
            value = match.group(2).strip().strip("'\"").strip()
            hit = _ENDPOINT_DATE_RE.match(value)
            if not hit:
                continue
            year, month, day = hit.groups()
            try:
                datetime(int(year), int(month), int(day))
            except ValueError:
                continue
            return f"{year}-{month}-{day}"
    return None


def _content_date_pair(source: str,
                       target: str) -> Optional[tuple[str, str]]:
    """The corrected `(source, target)` when the documents order a pair their names
    cannot, or None — meaning leave the row exactly as it is.

    Four conditions, all of them refusals to guess:

      1. The path dates are NOT both readable. If they are, the pair already
         belongs to `orient_relation`'s path arm and this arm must not second-guess
         it — that is what keeps a re-run from flipping a corrected row back.
      2. Both names carry a family token and those families are equal
         (`_doc_family`), so the pair is one document's snapshot and its rolling
         note, not two notes with similar names.
      3. Both files exist under `VAULT` and are readable (`_vault_doc`).
      4. Both front matters give a date (`_frontmatter_date`) and the source's is
         STRICTLY earlier. Equal — the shape of live edge 99343, whose two
         byte-identical files carry the same `updated:` — decides nothing, and so
         does a self-pair, whose two dates are the same by construction.

    Nothing here decides what a `-latest` snapshot MEANS; it reads the one fact both
    documents agree on, which is which of them was written later.
    """
    if not source or not target or source == target:
        return None
    if endpoint_date(source) is not None and endpoint_date(target) is not None:
        return None
    family = _doc_family(source)
    if family is None or family != _doc_family(target):
        return None
    src_doc, tgt_doc = _vault_doc(source), _vault_doc(target)
    if src_doc is None or tgt_doc is None:
        return None
    src_date, tgt_date = _frontmatter_date(src_doc), _frontmatter_date(tgt_doc)
    if not src_date or not tgt_date or src_date >= tgt_date:
        return None
    return target, source


def cmd_fix_directions() -> dict:
    """Re-point every stored direction this pipeline got backwards. Safe to re-run.

    #4914 measured 14 date-decidable `supersedes` proposal rows with the OLDER
    document as `source` and 0 the other way, 5 of them already landed as active
    edges at confidence 0.95, plus 3 landed `derived_from` edges in the same
    state. The emit fix stops new rows; this corrects what is already written,
    because those proposal rows carry an `edge_id`, so `land_approved_edges`
    skips them forever and the store cannot self-heal.

    Two surfaces, one command, because they are the same claim twice:

    * the edge store — every ACTIVE `EDGE_ORIGIN`-origin row of a type in
      `DATE_DIRECTED_RELATION_TYPES` whose source date precedes its target date
      is expired and replaced by `Edges.retype` with one ACTIVE row of the SAME
      verb in the opposite direction, carrying the original confidence,
      provenance, `source_doc` and evidence. The verb stays `supersedes`: the
      inverse spellings are not in retrieval's `DIRECTIONAL_EDGE_TYPES` and not
      in its weights, so retyping would drop the edge to a 0.3 weight and out of
      every directed walk. `retype` is the atomic expire-and-replace, and it is
      what keeps one active conversation edge per pair — a flip that added first
      and expired after would leave two live rows on one pair if it died between
      the two writes.
    * the proposals file — the same orientation over its rows, so the file that
      the item's proving command reads agrees with the store.

    Two rules decide a pair, and the second only speaks when the first cannot.
    `orient_relation` orders it by its PATH dates or not at all; symmetric types
    (`related_to`, `conflicts_with`) and `depends_on` are not in
    `DATE_DIRECTED_RELATION_TYPES`, so neither rule reaches them and their endpoints
    are never touched. A pair whose two path dates are not both readable then falls
    to `_content_date_pair`, which reads the two documents' own front-matter dates
    under `VAULT` — but only for one document's snapshot and its rolling
    `-latest` note, and only when those dates strictly order them. That is the arm
    which corrects live edge 99338 (#4922); the equal-date pair 99343 and every pair
    with a missing or undated endpoint file are left exactly as they are. The read
    lives HERE and not in `orient_relation`, because the emit seam must stay a pure
    function of the triple it was handed.

    Idempotent: `orient_relation` is a no-op on an already-correct triple, and the
    content-date arm asks the same question of the corrected pair and gets "the
    source is the LATER one", so a second run reports 0 and 0 and writes nothing.
    """
    from app.kg_store import StoreUnavailable, store

    def corrected(typ: str, src: str,
                  tgt: str) -> tuple[str, str, str]:
        """`orient_relation`'s verdict, widened by the content-date arm.

        Local on purpose: this is the correction's rule, not a rule the emit seam
        may reach. Consulted on the pair as `orient_relation` left it, so a row
        stored under an inverse verb is folded first and dated second, and the
        verb gate is applied to the CANONICAL verb — a proposals row may arrive
        spelled `superseded_by`, and the row that must not be touched is the
        `related_to` one, whatever its spelling.
        """
        typ, src, tgt = orient_relation(typ, src, tgt)
        if typ in DATE_DIRECTED_RELATION_TYPES:
            flipped = _content_date_pair(src, tgt)
            if flipped:
                src, tgt = flipped
        return typ, src, tgt

    data = load_proposals()
    proposals_flipped = 0
    for p in data.get("proposals", []):
        if not p.get("type"):
            continue
        typ, src, tgt = corrected(p["type"], p.get("source") or "",
                                  p.get("target") or "")
        if (typ, src, tgt) == (p["type"], p.get("source"), p.get("target")):
            continue
        p["type"], p["source"], p["target"] = typ, src, tgt
        proposals_flipped += 1

    # Reached BEFORE the file is written: a store that will not open must not
    # leave a corrected proposals file describing uncorrected edges, and must not
    # report "0 corrected", which is what an unreachable store would otherwise
    # look like through this command's own idempotence (#1584).
    try:
        st = store()
    except StoreUnavailable as exc:
        print(f"[direction] store unavailable ({exc}) — nothing corrected, nothing "
              f"written; the {proposals_flipped} proposal row(s) this run would have "
              f"re-pointed are left as they are")
        raise SystemExit(1)

    placeholders = ",".join("?" * len(DATE_DIRECTED_RELATION_TYPES))
    rows = st._query(
        f"SELECT * FROM edges WHERE expired_at IS NULL AND origin=? "
        f"AND type IN ({placeholders})",
        (EDGE_ORIGIN, *sorted(DATE_DIRECTED_RELATION_TYPES)))
    edges_flipped = 0
    for raw in rows:
        row = dict(raw)
        typ, src, tgt = corrected(row["type"], row["source"], row["target"])
        if (src, tgt) == (row["source"], row["target"]):
            continue
        new_edge = {k: row.get(k) for k in DIRECTION_PASSTHROUGH_COLUMNS}
        new_edge["type"] = typ
        extra = row.get("extra")
        if extra:
            try:
                held = json.loads(extra)
            except (TypeError, ValueError):
                held = None
            if isinstance(held, dict):
                for key in DIRECTION_DENY_FIELDS:
                    held.pop(key, None)
                new_edge.update(held)
        # Endpoints assigned last: whatever the old row's `extra` carried, the
        # corrected row's pair is the pair this function decided on.
        new_edge["source"], new_edge["target"] = src, tgt
        st.edges.retype(int(row["id"]), new_edge, origin=EDGE_ORIGIN,
                        reason=DIRECTION_FIX_REASON)
        edges_flipped += 1

    if proposals_flipped:
        save_proposals(data)

    print(f"[direction] {edges_flipped} active {EDGE_ORIGIN}-origin date-directed "
          f"edge(s) flipped, {len(rows) - edges_flipped} already correct, "
          f"{proposals_flipped} proposal row(s) re-pointed")
    if not edges_flipped and not proposals_flipped:
        print("[direction] nothing to correct — every date-directed row already "
              "points from the later-dated document, so this command is a no-op")
    return {"edges": edges_flipped, "proposals": proposals_flipped}


# ── CLI Commands ─────────────────────────────────────────────────────────────

def cmd_incremental():
    """Stage 1: Extract co-access pairs from new trajectory data."""
    data = load_proposals()
    watermark = data.get("watermark", {})
    since = watermark.get("last_trajectory_date")

    print(f"Stage 1: Extracting co-access pairs (since={since or 'all'})")
    pairs, dates_with_docs = extract_stage1(TRAJECTORY_DIR, since_date=since)
    print(f"  Raw pairs extracted: {len(pairs)}")
    print(f"  Trajectory days that yielded vault docs: {len(dates_with_docs)}")

    aggregated = aggregate_pairs(pairs)
    print(f"  Aggregated pairs above threshold: {len(aggregated)}")

    # Merge with existing proposals
    existing_keys = {(p["source"], p["target"]) for p in data["proposals"]}

    new_count = 0
    for key, agg in aggregated.items():
        if (key[0], key[1]) in existing_keys or (key[1], key[0]) in existing_keys:
            # Update existing proposal's evidence
            for p in data["proposals"]:
                if (p["source"] == key[0] and p["target"] == key[1]) or \
                   (p["source"] == key[1] and p["target"] == key[0]):
                    p["evidence"] = {
                        "co_access_count": agg["co_access_count"],
                        "session_count": agg["session_count"],
                        "aggregate_weight": agg["aggregate_weight"],
                        "sessions": agg["sessions"][:10],
                    }
                    break
            continue

        signal_strength = "strong" if agg["aggregate_weight"] >= 1.0 else "moderate"

        data["proposals"].append({
            "source": key[0],
            "target": key[1],
            "type": DEFAULT_RELATION_TYPE,  # placeholder until Stage 2 classifies
            "reason": "",
            "confidence": min(0.7, agg["aggregate_weight"] / 2),  # capped pre-classification
            "signal_strength": signal_strength,
            "evidence": {
                "co_access_count": agg["co_access_count"],
                "session_count": agg["session_count"],
                "aggregate_weight": agg["aggregate_weight"],
                "sessions": agg["sessions"][:10],
            },
            "status": "pending",
            "proposed_at": datetime.now(timezone.utc).isoformat(),
            "classification_source": "co-access",
        })
        new_count += 1

    # Update the watermark only as far as the newest day that actually yielded
    # documents. It used to jump to sorted(glob)[-1] unconditionally, so a day
    # the extractor was blind to got marked as processed and never revisited —
    # 2026-09-09 → 09-12 burned that way while Stage 1 saw nothing (#420).
    prev_wm = watermark.get("last_trajectory_date")
    if dates_with_docs:
        newest = max(dates_with_docs)
        if not prev_wm or newest > prev_wm:
            data["watermark"]["last_trajectory_date"] = newest
    else:
        print(f"  Watermark held at {prev_wm or 'none'} — no day under "
              f"{TRAJECTORY_DIR} since then yielded a vault document")

    # The old key was named sessions_processed but always held a pair count.
    carried = watermark.get("pairs_processed",
                            watermark.get("sessions_processed", 0))
    data["watermark"]["pairs_processed"] = int(carried) + len(pairs)
    data["watermark"].pop("sessions_processed", None)

    data["stats"] = {
        "last_run": datetime.now(timezone.utc).isoformat(),
        "raw_pairs": len(pairs),
        "aggregated_pairs": len(aggregated),
        "new_proposals": new_count,
        "total_proposals": len(data["proposals"]),
    }

    save_proposals(data)
    print(f"  New proposals: {new_count}")
    print(f"  Total proposals: {len(data['proposals'])}")


def prune_unclassifiable(candidates):
    """Terminalise every proposal Stage 2 can never classify, before the batch is cut.

    Two causes, kept as two distinct statuses because they have different remedies
    (#1119):

      * ``skipped-no-session`` — none of the proposal's evidence session files exist
        on disk. Old UUID-named sessions that predate timestamp naming, or sessions
        a retention sweep removed.
      * ``skipped-no-context`` — a session file DOES exist, but no user/assistant
        prose survives in the window around the co-access. This is the unattended
        shape: the pair was hit inside ``tool_calls``, so every message in the
        window is either ``role: "tool"`` (which ``extract_conversation_context``
        drops as tool-result noise) or a zero-length assistant text block. The
        matcher's ``None`` is the correct verdict and was previously thrown away, so
        the proposal stayed ``pending``, re-entered the next run's head-of-list
        ``[:MAX_CLASSIFY_PER_RUN]`` slice and burned a slot on the same skip forever.

    Both checks are deterministic — ``find_session_file`` and
    ``extract_conversation_context`` make no LLM call — so this pass can afford to
    cover the whole eligible pool rather than one batch, which is the only reason
    marking it terminal is cheap. A proposal that DOES yield a window comes back
    paired with that window, so the classify loop never re-parses the session file.

    Statuses are written in place; the caller saves.
    """
    with_context = []
    no_session = 0
    no_context = 0

    for p in candidates:
        session_files = [f for f in (
            find_session_file(s)
            for s in p.get("evidence", {}).get("sessions", [])[:3]
        ) if f]

        if not session_files:
            p["status"] = "skipped-no-session"
            no_session += 1
            continue

        context = None
        for session_file in session_files:
            context = extract_conversation_context(
                session_file, p["source"], p["target"]
            )
            if context:
                break

        if not context:
            p["status"] = "skipped-no-context"
            no_context += 1
            continue

        with_context.append((p, context))

    return with_context, no_session, no_context


def _abort_unresolved_target(exc: LlmTargetUnresolved) -> NoReturn:
    """Stop a Stage 2 that cannot say which model it is talking to, in operator terms.

    The exception's own text is an import failure — under a system `python3`, `No module
    named 'fastapi'`, because reading the task's `model:` pin goes through
    `app.routers.autonomy` and `app.autonomy`. True, and not actionable: it named no
    interpreter, so the nightly's page could go on printing a `python3` command that dies
    every night while the proposals file is pruned by the run that just died (#4213). So
    the second line names the interpreter of this checkout, and says what the operator most
    needs to know — that nothing was written.
    """
    print(f"{exc}", file=sys.stderr)
    print("Stage 2 stops here and has written nothing to the proposals file. Run this "
          "script under the lloyd venv interpreter — the only one with the fastapi and mcp "
          f"imports that reading the task's `model:` pin needs: {VENV_PYTHON} "
          f"{Path(__file__).resolve()} --classify (bare `python3` has neither).",
          file=sys.stderr)
    raise SystemExit(1)


def stage2_gate(proposals: list[dict]) -> tuple[list[dict], list[dict]]:
    """The Stage-2 gate as one measurement: ``(over_threshold, pending)``.

    ``over_threshold`` is every row with ``classification_source == 'co-access'``
    whose ``evidence.aggregate_weight`` clears ``LLM_CLASSIFY_THRESHOLD``, whatever
    its status. ``pending`` is the subset with ``status == 'pending'`` — exactly
    the list ``cmd_classify`` builds before its prune and before the
    ``MAX_CLASSIFY_PER_RUN`` cap, which is why both readers call this one function
    instead of each spelling the predicate (#4755).

    The weight is read from inside ``evidence`` because that is where Stage 1
    writes it and where the classifier reads it. It is deliberately NOT ORed with
    a top-level ``aggregate_weight``: no live row carries one (0 of 2183 measured
    2026-12-01), and Stage 2 scores a candidate with
    ``p["evidence"]["aggregate_weight"]``, so a row whose weight sits only at the
    top level is not scoreable and must not be counted. That nesting is also why
    the figure is printed rather than derived: an operator reading the JSON with
    ``p.get('aggregate_weight')`` gets ``None`` on every row and a clean-looking
    ``unclassified >=0.5: 0``, which reads as "nothing to classify", skips Stage 2,
    and silently stops the edge set growing. A weight that is not a real number —
    an absent key, an explicit null, a string like ``"0.9"``, a bool — is excluded
    from BOTH figures, and a row with ``evidence: null`` counts for neither figure
    rather than raising.

    It is a type test and not a ``float(weight)`` coercion because Stage 2 scores a
    candidate by multiplying its own copy of this value in
    (``p["evidence"]["aggregate_weight"]`` in ``cmd_classify``'s confidence blend).
    A string weight passes a coerced comparison here and is then handed to a
    multiply that raises, so a permissive gate is how one malformed row kills
    Stage 2 mid-night while reporting a count it cannot act on.
    """
    over_threshold: list[dict] = []
    pending: list[dict] = []
    for p in proposals:
        if p.get("classification_source") != "co-access":
            continue
        evidence = p.get("evidence") or {}
        weight = evidence.get("aggregate_weight")
        # `bool` first: it is an `int` subclass, and `True >= 0.5` would otherwise
        # read a JSON `true` as a weight of 1.0.
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            continue
        if weight < LLM_CLASSIFY_THRESHOLD:
            continue
        over_threshold.append(p)
        if p.get("status") == "pending":
            pending.append(p)
    return over_threshold, pending


def format_stage2_gate(proposals: list[dict]) -> str:
    """The one-line Stage-2 gate figure, printed by ``--stats`` (#4755).

    Step 2 of the ``conversation-relation-linking`` skill asks whether any
    unclassified co-access proposal clears 0.5. The cumulative
    ``By classification: {'co-access': N}`` count cannot answer it — that number
    includes terminal rows, so on 2026-12-01 it showed 221 candidates waiting when
    the classifier's own predicate found 0 (every one is ``skipped-no-context``).
    So this line gives both readings, and the pending one is what Stage 2 acts on.
    """
    over_threshold, pending = stage2_gate(proposals)
    return (f"Stage-2 gate: {len(over_threshold)} co-access rows with "
            f"evidence.aggregate_weight >= {LLM_CLASSIFY_THRESHOLD} cumulative, "
            f"of which {len(pending)} pending "
            f"(pending is the figure Stage 2 would act on)")


def cmd_classify():
    """Stage 2: LLM-classify unclassified high-weight proposals."""
    data = load_proposals()
    # One predicate with `--stats`' printed gate figure (#4755): the pending
    # count the nightly reads is the length of this list, not a second opinion.
    _, candidates = stage2_gate(data["proposals"])

    if not candidates:
        print("Stage 2: No candidates above LLM threshold. Nothing to classify.")
        return

    # Resolve the model BEFORE the first request so a misconfiguration stops the run
    # instead of quietly sending every call to a default endpoint (#420), and BEFORE
    # the prune below so a run that cannot classify also cannot write (#4213).
    # `resolve_llm_target()` reaches the autonomy task file through `app.routers.autonomy`
    # and `app.autonomy`, so on an interpreter without fastapi/mcp this is where the run
    # dies — and while it sat below the prune, that prune had already persisted terminal
    # statuses across the WHOLE eligible pool, so a night that classified nothing
    # terminalised proposals it never looked at and left no audit trail (the 129 live
    # `skipped-no-context` rows measured 2026-11-17 are that standing exposure).
    try:
        endpoint, model = resolve_llm_target()
    except LlmTargetUnresolved as exc:
        _abort_unresolved_target(exc)

    # Prune BEFORE the cap is taken (#1119). The old pass marked only proposals whose
    # session files were gone — a condition that catches nothing on this box, where
    # every evidence session still exists — and left the proposals whose session
    # exists but holds no prose `pending`, so the head of the file-order slice was
    # permanently stuck (measured 2026-09-22: 431 eligible, 40 of 40 batch slots were
    # `no session context found` skips, `Classified: 0/40`). Both causes are terminal
    # here, under two distinct statuses, and the batch is cut from what survives — so
    # the run's MAX_CLASSIFY_PER_RUN slots go only on proposals that can answer.
    candidates, no_session, no_context = prune_unclassifiable(candidates)
    print(f"Stage 2: pruned {no_session} proposals with no resolvable session file "
          f"(status=skipped-no-session) and {no_context} whose session file exists but "
          f"holds no conversation window (status=skipped-no-context)")
    if no_session or no_context:
        # Save the terminal statuses before anything else can end the run, so a
        # pruned proposal never re-enters a later batch even if this run dies here.
        save_proposals(data)

    if not candidates:
        print("Stage 2: No classifiable candidates — every eligible proposal is "
              "terminal (see the pruned counts above).")
        return

    total_eligible = len(candidates)
    if total_eligible > MAX_CLASSIFY_PER_RUN:
        print(f"Stage 2: {total_eligible} eligible; capping this run to "
              f"{MAX_CLASSIFY_PER_RUN} (remaining drain on subsequent runs)")
        candidates = candidates[:MAX_CLASSIFY_PER_RUN]

    print(f"Stage 2: Classifying {len(candidates)} proposals via {model} @ {endpoint}")
    classified = 0

    for p, context in candidates:
        result = classify_relationship(p["source"], p["target"], context,
                                       endpoint=endpoint, model=model)
        if not result:
            print(f"  Skip ({p['source']}, {p['target']}): LLM classification failed")
            continue

        # The verdict is written onto the row in the direction the verb reads,
        # not the direction Stage 1's alphabetical sort happened to hand over
        # (#4914). `orient_relation` folds an inverse verb onto its canonical one
        # with the endpoints swapped, and points a date-decidable `supersedes` or
        # `derived_from` from the later-dated document to the earlier one. The
        # row's `source`/`target` move with it: they are the same claim as its
        # `type`, and a flipped verb over an unflipped pair is how the old code
        # would have left the row self-contradicting. The pair key in
        # `merge_proposals` is unordered (`_pair_of`), so re-pointing a row cannot
        # duplicate it in the file.
        rel_type, src, tgt = orient_relation(result["type"], p["source"], p["target"])
        p["type"] = rel_type
        p["source"], p["target"] = src, tgt
        p["reason"] = result["reason"]
        p["confidence"] = round(
            result["confidence"] * min(1.0, p["evidence"]["aggregate_weight"]),
            3
        )
        p["classification_source"] = "llm"

        if p["confidence"] >= 0.7:
            p["signal_strength"] = "strong"

        classified += 1
        print(f"  Classified: {p['source']} --[{p['type']}]--> {p['target']} "
              f"(conf={p['confidence']})")

        # Persist before the next request goes out. The cadence here was a save
        # every tenth classified row plus one after the loop, so a run that ended
        # between those two points kept nothing: #4778 died at row 6 of a 24-row
        # batch on one malformed reply and lost the 5 classifications it had
        # already printed, with `classification_source` left byte-identical to
        # before the run. `save_proposals` is a `commit_lock` read-merge followed by
        # an `atomic_write_text`, so one write per row re-opens neither #3364's torn
        # read nor the lost-update race with `--approve-strong` (89e1904a6); the cost
        # is one 1.9 MB file rewritten per row, under 76 MB across a night at the
        # MAX_CLASSIFY_PER_RUN cap of 40.
        save_proposals(data)

    save_proposals(data)
    print(f"  Classified: {classified}/{len(candidates)}")


def cmd_full():
    """Run both stages, ignore watermark."""
    # Reset watermark
    data = load_proposals()
    data["watermark"]["last_trajectory_date"] = None
    save_proposals(data)

    cmd_incremental()
    cmd_classify()


def cmd_stats():
    """Print statistics about current proposals."""
    data = load_proposals()
    proposals = data.get("proposals", [])

    print(f"Proposals file: {PROPOSALS_FILE}")
    print(f"Total proposals: {len(proposals)}")
    print(f"Watermark: {data.get('watermark', {})}")
    print()

    by_status = defaultdict(int)
    by_type = defaultdict(int)
    by_strength = defaultdict(int)
    by_source = defaultdict(int)

    for p in proposals:
        by_status[p.get("status", "unknown")] += 1
        by_type[p.get("type", "unknown")] += 1
        by_strength[p.get("signal_strength", "unknown")] += 1
        by_source[p.get("classification_source", "unknown")] += 1

    print("By status:", dict(by_status))
    print("By type:", dict(by_type))
    print("By strength:", dict(by_strength))
    print("By classification:", dict(by_source))
    # `By status` alone cannot tell a dead-end pool from an untouched one —
    # both are just `pending` — so this line splits the two (#1364).
    print(format_acceptance_band(proposals))
    # And the figure Stage 2's own gate asks about, printed rather than derived,
    # because the weight it gates on is nested inside `evidence` (#4755). It is
    # OUTSIDE the `if proposals:` below so an empty pool still prints it: a run
    # that printed no line at all is indistinguishable from the false zero this
    # replaces, and `grep -c` returns 0 for both.
    print(format_stage2_gate(proposals))

    if proposals:
        print("\nTop 10 by confidence:")
        top = sorted(proposals, key=lambda p: p.get("confidence", 0), reverse=True)[:10]
        for p in top:
            print(f"  {p['confidence']:.3f}  {p['type']:15s}  {p['source']} <-> {p['target']}")
            if p.get("reason"):
                print(f"         {p['reason']}")


def cmd_approve(band: bool = False, band_cap: int = BAND_DEFAULT_CAP):
    """Auto-approve strong proposals older than 48h, and land them as edges.

    `band` additionally admits the top `band_cap` of the 0.70-0.84 band as
    expirable INFERRED edges (#1653). Off by default, and the line printed below
    says which gate ran, so a run's report cannot be read as band-enabled when it
    was not.
    """
    data = load_proposals()
    # Also deduplicate against index
    before = len(data["proposals"])
    loaded_pairs = {_pair_of(p) for p in data["proposals"]}
    data["proposals"] = deduplicate_against_index(data["proposals"])
    # The pairs this run is deliberately removing, so `save_proposals` may remove
    # them: rows merely absent from the caller's copy are otherwise indistinguishable
    # from rows written by a writer that loaded the file earlier, and merging them
    # back is the whole point of the save (#3364). Naming them is what lets the save
    # honour an intentional prune without ever honouring a stale one.
    dropped = loaded_pairs - {_pair_of(p) for p in data["proposals"]}
    print(f"Deduplicated against relations-index: {before - len(data['proposals'])} dropped")
    count = auto_approve_strong(data["proposals"], band=band, band_cap=band_cap)
    landed = land_approved_edges(data["proposals"])
    save_proposals(data, dropped=dropped)
    print(f"Auto-approved: {count}")
    if band:
        # Which gate ran, in the run's own output: #51 reports what this printed,
        # and a band-enabled night has to be distinguishable from a floor-only
        # one in the report rather than only in the command line (#1653).
        print(f"Band admission: ON — {BAND_FLOOR:g}-{BAND_CEILING:g}, "
              f"top {band_cap} by rank, expiring after {BAND_DEFAULT_TTL_DAYS}d")
    print(f"Edges landed in the store: {landed}")
    # Read back the store rather than restating the counter above. `landed` is
    # this run's insert count and is 0 on any run with nothing new to land, which
    # is the same line a run prints after the store it lands into was replaced —
    # the report was the reason the pre-2026-09-04 no-op looked healthy (#1584).
    # Two zeroes that mean different things; this is the second measurement that
    # tells them apart (#1664).
    in_store = count_store_conversation_edges()
    if in_store is None:
        print("Conversation edges in the store: UNKNOWN (store unavailable)")
    else:
        print(f"Conversation edges in the store: {in_store}")
    # And the third measurement, which is what the pair above could never say
    # apart: the stamps are in this file, and on 2026-10-25 the file carried 562 of
    # them while the store held 568 conversation edges — six approvals a concurrent
    # Stage-2 save had deleted, visible only to someone who counted both sides. The
    # count is read back off the disk, after the save, because the dict this run
    # held is the artefact that was wrong (#3364).
    stamped = count_file_approval_stamps()
    if stamped is None:
        print("Approval stamps in the file (approved rows carrying an edge_id): "
              "UNKNOWN (proposals file unreadable)")
    else:
        print("Approval stamps in the file (approved rows carrying an edge_id): "
              f"{stamped}")
    # The #4914 originals are compared away before the two sides are weighed, and
    # only they are: a row the direction correction expired is a store row that can
    # never carry a stamp, so comparing it made the line below fire every night on a
    # standing gap (#5130). The exclusion is keyed on `expired_reason`, so an expired
    # row of any OTHER reason — a band row whose stamp moved, say — still trips it.
    # Both numbers above stay raw: `Conversation edges in the store: N` is the #1584
    # edge-loss tripwire and reads expired rows deliberately, and the set-aside is
    # printed rather than folded in silently, so the printed pair stays reconcilable.
    direction_fix = (count_direction_fix_expired_edges()
                     if in_store is not None else None)
    comparable = in_store if not direction_fix else in_store - direction_fix
    if direction_fix:
        reconciled = (f"{in_store} - {direction_fix} = {comparable} store row(s)")
        if stamped is not None:
            reconciled += f" against {stamped} file stamp(s)"
        print(f"  [file-vs-store] {direction_fix} {EDGE_ORIGIN}-origin row(s) "
              f"expired as {DIRECTION_FIX_REASON} are set aside from the "
              f"comparison: {reconciled}. The flip moved the pair to a corrected "
              f"row and left the original expired, and the approving proposal "
              f"carries one edge_id, so the original is never stamped.")
    if stamped is not None and comparable is not None and stamped != comparable:
        # Both numbers in the line, because the gap alone is the wrong statement:
        # the store count covers every row this job ever wrote, expired band edges
        # included and rows whose proposal has since been deduped out of the file,
        # so a disagreement is a thing to look at and not yet a verdict. What it
        # does rule out is reading the night as quiet.
        print(f"DIVERGENCE: the proposals file holds {stamped} approved row(s) "
              f"carrying an edge_id, the store holds {in_store} {EDGE_ORIGIN}-origin "
              f"edges — they disagree by {abs(in_store - stamped)}. Every edge this "
              f"job lands is authorised by one approved, stamped row, so match the "
              f"extra side against (source, target): store rows with no stamp are "
              f"either approvals the file lost (#3364) or expired band edges, and "
              f"file stamps with no store row are edges lost from the graph "
              f"(#1584).")
    # This is the run that creates the dead end, so this is where its size has
    # to appear: #51 reports what this command printed. (`--stats` carries the
    # same line; both come out of `format_acceptance_band`.)
    print(format_acceptance_band(data["proposals"]))


def main():
    parser = argparse.ArgumentParser(description="Conversation-derived relation linking")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--incremental", action="store_true", help="Stage 1: co-access extraction")
    group.add_argument("--classify", action="store_true", help="Stage 2: LLM classification")
    group.add_argument("--full", action="store_true", help="Both stages, ignore watermark")
    group.add_argument("--stats", action="store_true", help="Print statistics")
    group.add_argument("--approve-strong", action="store_true", help="Auto-approve confidence >= 0.85")
    group.add_argument("--fix-directions", action="store_true",
                       help="Re-point every stored supersedes/derived_from row "
                            "whose source date precedes its target's (#4914). "
                            "Idempotent: a clean store is reported as nothing to "
                            "correct and no row is written.")
    # Not in the mutually exclusive group: the band is an add-on to the approve
    # run, never a mode of its own, so a mistyped invocation cannot admit band
    # edges without also running the floor gate that ages every row first (#1653).
    parser.add_argument("--approve-band", action="store_true",
                        help=f"With --approve-strong: also admit the top-ranked "
                             f"{BAND_FLOOR:g}-{BAND_CEILING:g} band as expirable "
                             f"INFERRED edges (cap {BAND_DEFAULT_CAP}, TTL "
                             f"{BAND_DEFAULT_TTL_DAYS}d)")
    parser.add_argument("--band-cap", type=int, default=BAND_DEFAULT_CAP,
                        help=f"How many in-band rows one run admits "
                             f"(default {BAND_DEFAULT_CAP})")

    args = parser.parse_args()

    if args.incremental:
        cmd_incremental()
    elif args.classify:
        cmd_classify()
    elif args.full:
        cmd_full()
    elif args.stats:
        cmd_stats()
    elif args.approve_strong:
        cmd_approve(band=args.approve_band, band_cap=args.band_cap)
    elif args.fix_directions:
        cmd_fix_directions()


if __name__ == "__main__":
    main()
