"""Shared entity-name normalization for Lloyd's memory graph.

This is the single source of truth for resolving entity names before any
read or write under the facts tree. Every code path that touches the
facts tree (routers, extractors, classifiers, profile generators) must
normalize through this module.

Key facts about the data layout:

- Aliases and the entity registry live in `app.kg_store` (SQLite). Until the
  2026-09 migration they were `entity-aliases.json`, a flat map that six
  programs rewrote whole with no lock; `register_canonical` read it, added a
  key and wrote the entire file back, which is how concurrent writers lost
  each other's entries.
- One dir per canonical entity under `<facts_root>/<Name>/`. The store's
  entity table mirrors that set.

The facts root lives at `app.paths.VAULT_FACTS_ROOT` (currently
`~/lloyd-data/_pipeline/vault-derived/facts/`).
"""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path

from app.entity_kind import KINDS as _ENTITY_KINDS
from app.kg_store import StoreUnavailable, alias_kind as _alias_kind, store as _store
from app.paths import VAULT_DERIVED_ROOT

logger = logging.getLogger("app.entity_naming")

# ── Junk-entity guard ────────────────────────────────────────────────────────
# The LLM extractor occasionally emits a *filename* or a code/description
# fragment as the "entity" when a document discusses source code or plumbing
# (e.g. `server.py`, `judge.py (line 181)`, `SKILL.md description field`,
# `{name}.md`). Those leak into the facts tree as bogus entity dirs. This
# predicate flags them so writers can skip and a purge can find them.
#
# Design bias is PRECISION over recall: a real entity is either a plain name
# (person / project / tool / concept) or a single-token knowledge-doc slug that
# ends in `.md`. We only flag high-confidence junk, so a Capitalized dotted
# tech name (`Node.js`, `Config.yaml`) is intentionally NOT flagged rather than
# risk dropping a legitimate entity.

# Source-code / config / data extensions that never name a real entity.
_CODE_EXTS = (
    "py", "pyc", "pyi", "js", "jsx", "ts", "tsx", "mjs", "cjs", "sh", "bash",
    "zsh", "yml", "yaml", "toml", "ini", "cfg", "conf", "json", "jsonl",
    "ndjson", "bak", "log", "lock", "env", "sql", "css", "scss", "less",
    "html", "htm", "xml", "csv", "tsv", "kit", "launch", "ipynb", "rs", "go",
    "java", "cpp", "hpp",
)
_EXT_ALT = "|".join(_CODE_EXTS)
# A code-ext filename that is the WHOLE name, with an all-lowercase, filename-
# shaped basename (`server.py`, `test-vllm.yml`, `azure-gpt-4o-mini.json`).
# Requiring lowercase avoids flagging Capitalized tech names like `Node.js`.
_CODE_FILE_RE = re.compile(rf"^[a-z0-9._/\\-]+\.(?:{_EXT_ALT})$")
# A multi-word name that ends in a code ext → glued filename
# (`main agent's tools.json`, `SDK subprocess_cli.py`, `gr00t eval_so100.py`).
_ENDS_EXT_RE = re.compile(rf"\.(?:{_EXT_ALT})$", re.IGNORECASE)
# A code-ext token embedded mid-string, followed by more text → fragment
# (`judge.py aggregation`, `messages.py573`, `judge.py (line 181)`,
# `Idler (autonomy_db.py)`). No end-of-string alternative, so a clean
# Capitalized `Node.js` is left alone.
_CODE_FRAG_RE = re.compile(rf"\.(?:{_EXT_ALT})[\s_)\d]", re.IGNORECASE)
# A function/method call: an identifier char immediately before `(`
# (`query()`, `handleToolExecutionStart()`, `models.load_lora_adapter()`).
# Requiring NO space before `(` spares abbreviations like `Chain-of-Thought (CoT)`.
# The call content must look code-like (empty, or containing a lowercase letter,
# `=`, `,`, or a quote) so math notation `SE(3)`, `TD(λ)`, `FP8(E4M3)` is spared.
_CODE_CALL_RE = re.compile(r"\w\(([^)]*)\)")
_CODE_CALL_CONTENT_RE = re.compile(r"[a-z=,'\"]")
# `.md` as a real extension (not `.mdx`/`.mdc`).
_MD_RE = re.compile(r"\.md(?![a-z])", re.IGNORECASE)


# ── Pipeline-exhaust names ───────────────────────────────────────────────────
# 921 entity directories on 2026-09-03 were named after this pipeline's own
# runs: `Sweep Run 313`, `Task #67 Semantic Entity Resolution`, `run105
# forensics`, `Entity Resolution Sweep Report`. They are events in the
# pipeline's life, not knowledge. A note UNDER projects/ may legitimately
# discuss a task, so the caller passes `source_doc` and the pattern is only
# enforced outside `projects/`.
_EXHAUST_RE = re.compile(
    r"(?:\brun\s*\d+|\btask\s*#\s*\d+|\bsweep\b|\bforensics\b|"
    r"\b(?:apply|merge|revert|extraction|classification|reflection)\s+report\b|"
    r"\breport\s+\d|\bbatch\s*\d+)",
    re.IGNORECASE,
)
# ── Tracker citations (#743) ────────────────────────────────────────────────
# "see backlog #1095" names a row in a tracker, not a thing the graph knows
# about, yet the extractor minted an entity for every number it saw in prose:
# the 2026-09-15 triage measured 187 entity rows carrying 641 active facts, 12
# of them created on 09-13 alone, and rows were still being created on
# 2026-09-22, the day this rule was written. (The population grows daily, so the
# post-landing check is rows created after the landing sha, never a flat total.)
# Every extension-based rule above is blind to it (there is no extension), and
# `_EXHAUST_RE` covers `task #N` but no other tracker noun.
#
# Anchored to the WHOLE name, with digits REQUIRED, because `Backlog`,
# `Backlog Item` and `Backlog System` are live entities — `Backlog System` is
# the gold entity of the backlog-overview eval — and a name that merely
# mentions a citation mid-string ("Triage of backlog item #338") is prose about
# one, not the citation itself.
#
# Unlike `_EXHAUST_RE` this rule is NOT relaxed under `projects/`: a citation is
# a citation whoever wrote the note, and two of the rows the 09-15 triage
# counted came from `projects/` prose.
#
# The second alternative is the number on its own (#1643). #743 refused the name
# that SAYS the noun (`backlog item #338`) and left the name that is only the
# id, so the mint kept going after that landing shipped: on the live store on
# 2026-09-28, 112 entity rows whose whole name is `#?\d+` (87 bare, 25 with a
# `#`) carrying 442 unexpired facts, 16 of them created after the 2026-09-23
# rebuild that produced the other 96 — newest 2026-09-27T05:30Z, 107 of the 112
# `kind='task'`, which is the type the extraction prompt asks for. The store
# cannot distinguish those rows from a real entity, and `agent_mcp/retrieval.py`
# can only de-score them (`_NUMERIC_SEED_MAX_SCORE`, #1025), so the write side is
# where they stop. Same two-ends anchor and same no-`projects/` exemption as the
# first alternative, and precision comes from `fullmatch`-style anchoring:
# `1Password`, `PyTorch 2.7` and `Triage of backlog item #338` are names that
# contain digits, not names that ARE one, and stay writable. Widening this does
# not reach any row the store already has — an existing name resolves to `alias`
# before this branch and stays retrievable (#1025's no-evict ruling); what stops
# is the minting of new ones and, through `looks_like_junk_entity`, the rebuild
# filter's re-minting of them.
_CITATION_RE = re.compile(
    r"^(?:backlog|board)[\s_-]*(?:item|task)?[\s_-]*#?\d+$", re.IGNORECASE)
_TRACKER_ID_RE = re.compile(r"^#?\d+$")


def is_backlog_citation_entity(name: str) -> bool:
    """True if the WHOLE name is a tracker pointer: a backlog / board-item
    citation, or the bare id one of those trackers assigns (`1051`, `#1051`).

    The narrow, digits-required, both-ends-anchored test behind the entry in
    :func:`looks_like_junk_entity`. Exposed because the mint site needs to
    distinguish "this name is a pointer" from "this name is junk" — a pointer
    belongs in the candidates sidecar for review, a filename does not. Both
    alternatives are one decision (#1643): a name that is only a number points at
    a tracker row exactly as `backlog item #338` does, and minting it produced
    `facts/1051/1051-overview.md` — "1051 is a design owner…" — on the live tree.
    """
    s = (name or "").strip()
    return bool(_CITATION_RE.match(s) or _TRACKER_ID_RE.match(s))


# An identifier, not a name: `_fact_add`, `run_query`, `handle_tool_use`.
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)+\(?\)?$")
# A date-prefixed stem: `2026-09-03 sweep`, `2026-09-03-incident`.
_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}")
# Any data/artefact extension at the end, whatever its case (`Config.YAML`).
_ANY_EXT_RE = re.compile(r"\.(?:json|jsonl|bak|txt|log|ya?ml|csv|tsv|out)$", re.IGNORECASE)

# ── Truncated names (#4361) ──────────────────────────────────────────────────
# A table cell clipped to fit its column ends in an ellipsis, and the extractor
# promoted the clipped cell to an entity. `facts/comm.../comm...-overview.md` on
# the live tree defines "comm... is a synthetic query-to-target evaluation set
# designed for skill and tool routing", minted from the row at
# `projects/lloyd/channel-eval/ai-engineer.md:780`, whose own text is
# `…Architecting Intent-Driven UX — Gus Iwanaga, comm…` — the attribution is
# itself cut off at the cell boundary, and the fact file made it the subject
# (`comm...-state.md` stat-001: "comm... manufactures a synthetic query-to-target
# eval set…").
#
# Measured on the live facts root 2026-11-19: 24 of its 17,624 entity dirs end in
# three ASCII dots — `comm...`, `Dan ...`, `Greg Pstru...`, `Cloudfl...`, and the
# same person twice over as `Kathryn Grayson Na...` beside `Kathryn Grayson N...`,
# two truncations of one name and so two entities — while 0 end in U+2026. That
# split is why the arm carries BOTH spellings: the source documents write the
# single character (bytes `e2 80 a6`) and every minted directory carries three
# ASCII dots (bytes `2e 2e 2e`), so something normalises one into the other between
# the cell and the mkdir, and an arm matching only U+2026 would pass every live row.
#
# Three ASCII dots or one U+2026, and nothing looser. A single trailing dot is how
# a bibliography name ends — 240 of those 17,624 dirs (`Tobin et al.`,
# `Kim, H.-B.`, `Insight.PA.`) — and dots held mid-string are prose
# (`J. et al. (2026)`, `Node.js`, `U.S. Robots`), so both stay writable. Like the
# citation rules above and unlike `_EXHAUST_RE`, this one ignores `source_doc`: an
# ellipsis marks where a name was CUT, whoever wrote the note it was cut from.
_TRUNCATED_ELLIPSIS_RE = re.compile(r"(?:\.{3,}|…)$")
# The same cut with its extension left standing behind it. A run that elides the
# middle of a path re-joins the extension, so the ellipsis lands MID-name and the
# `$` anchor above misses it: the live name `5098-…-so-the-loa…md` ends in the
# codepoints `0x2026 0x6d 0x64` — U+2026 then a bare `md`, because the clip took
# the extension's dot along with the stem. Every dotted arm in this module needs
# that dot (`_MD_RE`, `_CODE_FILE_RE`, `_ENDS_EXT_RE`, `_CODE_FRAG_RE`,
# `_ANY_EXT_RE`), which is why the whole mint gate accepted the name and not the
# ellipsis arm alone (#5101).
#
# The tail is ONE extension-shaped token — a letter then up to four letters or
# digits, optionally behind the dot the clip may have spared — and no space is
# allowed in it, so prose quoting a clipped cell still fails the arm (`Gus
# Iwanaga, comm… on stage`, `comm... is a synthetic eval set`). Measured over the
# live facts root on 2026-12-11, this arm newly refuses exactly 1 of its 19,412
# entity dirs: that `…loa…md` dir. The 7 dirs ending in an ellipsis, the clean
# single-token `.md` note slugs and the dotted tech names keep their old verdict.
_TRUNCATED_ELLIPSIS_EXT_RE = re.compile(r"(?:\.{3,}|…)\.?[A-Za-z][A-Za-z0-9]{0,4}$")


def is_ellipsis_clipped_filename(name: str) -> bool:
    """True when `name`'s last ellipsis is followed ONLY by an extension —
    `…loa…md`, `foo...md`, `lloyd….jsonl`: a FILENAME whose middle was elided,
    rather than a table cell cut off at its end.

    Exposed as its own arm because the live-root junk-merge route needs it apart
    from the predicate below: its `survivor_for` pairs a clipped name with the dir it
    was cut from, and a clipped FILENAME has no such dir — its stem is a path
    fragment (`5098-vault-commit-sh-prints-no-pre-command-head-so-the-loa`), which
    the stem and unique-completion arms would go looking to merge a backlog filename
    into. That name's defect is #879's class instead: a filename minted as a
    directory. Widening :func:`is_ellipsis_truncated_name` without naming this arm
    separately is exactly what would have opened that pairing.
    """
    return bool(_TRUNCATED_ELLIPSIS_EXT_RE.search((name or "").strip()))


def is_ellipsis_truncated_name(name: str) -> bool:
    """True when `name` ends in an ellipsis — three or more ASCII dots, or one
    U+2026, with or without a space before them — or when its last ellipsis is
    followed only by a file extension (:func:`is_ellipsis_clipped_filename`).

    The shape behind the entry in :func:`looks_like_junk_entity`, exposed because
    the knowledge-health report's own artifact-name filter (#954/#1542/#2000)
    needs the same decision on the read side and does not import this module's
    junk predicate. One predicate for both ends: the report's
    `Suggested Research Questions` section and the extractor's mint must not
    disagree about what a truncated cell looks like, and a second regex written
    beside the first is how that disagreement starts.

    Anchored at the end, or at the extension the end: `comm...` is the clipped
    cell and `…loa…md` is the clipped filename, while `Gus Iwanaga, comm… on
    stage` is prose QUOTING a clipped cell and dots mid-string belong to the
    sentence, not to the name.
    """
    s = (name or "").strip()
    return bool(_TRUNCATED_ELLIPSIS_RE.search(s)
                or _TRUNCATED_ELLIPSIS_EXT_RE.search(s))


def looks_like_junk_entity(name: str, source_doc: str | None = None) -> bool:
    """True if `name` is a leaked filename / code fragment / template / a table
    cell clipped to an ellipsis / this pipeline's own exhaust, rather than a real
    entity.

    High precision by design (see module note). Legit entities pass: plain
    names, and single-token doc slugs ending in `.md` with no interior space.

    `source_doc` (a vault-relative path) relaxes the pipeline-exhaust rule:
    a note under `projects/` may legitimately be about a task or a run. That
    rule only — a tracker citation is refused whatever `source_doc` says (#743),
    and so is a name whose last characters are an ellipsis (#4361), because every
    one of those names was minted FROM a `projects/` note.
    """
    if not name:
        return True
    s = name.strip()
    if not s or s == ".md":
        return True
    # Bookkeeping prefixes: `_relationships`, `.DS_Store`.
    if s[0] in "_.":
        return True
    # Template / placeholder markers.
    if "{" in s or "}" in s or "<" in s or "YYYY-MM-DD" in s or "YYYY-MM" in s:
        return True
    # A tracker citation, or a bare tracker id (#1643). Called through
    # `is_backlog_citation_entity` rather than re-matching the patterns, so the
    # extractor's predicate and the mint site's cannot drift to different
    # spellings — that gap is what left `1051` writable after #743. Checked here,
    # above the `.md` short-circuit and above the `projects/` exemption below,
    # because neither may excuse it: this rule ignores `source_doc` entirely (#743).
    if is_backlog_citation_entity(s):
        return True
    # A truncated table cell / clipped attribution whose last characters are an
    # ellipsis (#4361): `comm...`, `Dan ...`, `Greg Pstru…`. Called through
    # `is_ellipsis_truncated_name` so the report's questions filter and this mint
    # gate cannot hold different spellings of the same shape, and placed above the
    # `.md` short-circuit and the `projects/` exemption for the reason #743 gave
    # for a citation: a truncation is a truncation whoever wrote the note. All 24
    # live dirs were minted from `projects/lloyd/channel-eval/` notes, so an arm
    # that consulted `source_doc` would exempt every row it exists to refuse.
    if is_ellipsis_truncated_name(s):
        return True
    # Function/method-call fragment: `query()`, `models.load_lora_adapter()`.
    m = _CODE_CALL_RE.search(s)
    if m and (m.group(1) == "" or _CODE_CALL_CONTENT_RE.search(m.group(1))):
        return True
    # A snake_case identifier is code, not a concept.
    if _IDENTIFIER_RE.match(s):
        return True
    # A date-prefixed stem names an occurrence, not a thing.
    if _DATE_PREFIX_RE.match(s):
        return True
    # `.md` handling: a real doc-slug entity is a single token ending in `.md`.
    low = s.lower()
    if _MD_RE.search(s):
        if " " in s:            # multiword + .md → glued fragment / malformed
            return True
        if not low.endswith(".md"):   # `.md` mid-string → fragment
            return True
        return False            # clean single-token doc slug → keep
    # Any data/artefact extension at the end, regardless of case.
    if _ANY_EXT_RE.search(s):
        return True
    # Whole name is a lowercase code/config filename.
    if _CODE_FILE_RE.match(s):
        return True
    # Multi-word name glued to a trailing code-ext filename.
    if " " in s and _ENDS_EXT_RE.search(s):
        return True
    # Code-ext token embedded in a longer string → fragment.
    if _CODE_FRAG_RE.search(s):
        return True
    # A name this long is a sentence the extractor mistook for a subject.
    if len(s.split()) >= 8:
        return True
    # This pipeline's own exhaust, unless the source document is a project note.
    if _EXHAUST_RE.search(s) and not (source_doc or "").startswith("projects/"):
        return True
    return False


def is_valid_entity_name(name: str, source_doc: str | None = None) -> bool:
    """Convenience inverse of :func:`looks_like_junk_entity`."""
    return not looks_like_junk_entity(name, source_doc)

def _load_alias_map() -> dict[str, str]:
    """Case-insensitive surface→canonical map, entities included.

    Memoised in the store on `PRAGMA data_version`, so it refreshes when any
    process commits and costs one pragma otherwise.
    """
    try:
        return _store().aliases.all_lower()
    except StoreUnavailable:
        return {}


def normalize(name: str) -> str:
    """Resolve an entity name to its canonical form via the alias map.

    Returns the input unchanged if no alias matches. Safe to call on empty
    strings. This is the function every reader/writer should use before
    touching the facts tree.
    """
    if not name:
        return name
    try:
        return _store().resolve(name) or name
    except StoreUnavailable:
        return name


def register_canonical(name: str) -> str:
    """Ensure `name` is known to the store as an entity of its own.

    If `name` already resolves (case-insensitive) to a canonical, returns
    that canonical. Otherwise registers it and returns it.

    This is the right thing to call at entity-dir creation time in writers:
    it guarantees that next time someone looks the name up (even in a
    different case) they'll hit the same canonical. Idempotent, and now a
    single INSERT rather than a whole-file rewrite.
    """
    if not name:
        return name
    try:
        st = _store()
    except StoreUnavailable:
        return name
    existing = st.resolve(name)
    if existing is not None:
        return existing
    st.entities.register(name)
    return name


def normalize_and_register(name: str) -> str:
    """Combined helper: resolve if known, else register as a new entity.

    This is the most useful call for writers: pass whatever surface form
    you have, get back the canonical, and guarantee the store knows about it.
    """
    if not name:
        return name
    resolved = normalize(name)
    if resolved == name:
        # Either nothing matched or it self-resolved. Make sure we're
        # registered for next time.
        return register_canonical(name)
    return resolved


# ── The resolver ─────────────────────────────────────────────────────────────
# One implementation. Before this, three existed: `_shared._resolve_entity`
# (dir → alias → unbounded fuzzy), `entity_naming.normalize` (alias only) and
# the v4 classifier's `resolve_canonical` (alias only), so the same name could
# resolve three ways depending on which module asked.
#
# Fuzzy is read-only and bounded to names sharing a first token. The unbounded
# version compared the query against all 23,560 registry names on every miss:
# a `fact_path` read (that tool is gone, #1077) to an unknown entity cost
# 746 ms, all of it Levenshtein.

_FUZZY_THRESHOLD = 0.85


def _first_token_index() -> dict[str, list[str]]:
    """lowercased first token → canonical names starting with it."""
    def build():
        idx: dict[str, list[str]] = {}
        for name in _store().entities.all():
            toks = _TOKEN_RE.findall(name.lower())
            if toks:
                idx.setdefault(toks[0], []).append(name)
        return idx
    try:
        return _store().cached("first_token_index", build)
    except StoreUnavailable:
        return {}


def fuzzy_candidates(name: str) -> list[str]:
    """Registry names worth a Levenshtein comparison against `name`.

    A fuzzy match at threshold 0.85 cannot survive a different first token —
    the edit distance alone would sink it — so restricting to that bucket
    loses no match the full scan would have found.
    """
    toks = _TOKEN_RE.findall((name or "").lower())
    if not toks:
        return []
    return _first_token_index().get(toks[0], [])


def resolve(name: str, *, mode: str) -> tuple[str, bool]:
    """Resolve an entity name to its canonical form.

    Returns `(canonical, is_new)`; `is_new` is True when nothing resolved and
    the caller's input comes back verbatim.

    Order, both modes:
        1. Alias table (case-insensitive, exact case preferred)
        2. Entity registry (case-insensitive, exact case preferred)

    Read mode adds:
        3. Fuzzy match against names sharing a first token, in memory only.

    Write mode stops at 2 on purpose. Fuzzy matching on a write is how
    `fact_add(entity="Lloyd")` once landed on `lloyd-mc` (#340 PR 3).
    """
    if mode not in ("read", "write"):
        raise ValueError(f"mode must be 'read' or 'write', got {mode!r}")
    name = (name or "").strip()
    if not name:
        return name, True
    try:
        st = _store()
    except StoreUnavailable:
        return name, True
    hit = st.aliases.resolve(name) or st.entities.lookup(name)
    if hit:
        return hit, False
    if mode == "read":
        from agent_mcp._shared import _fuzzy_entity_match
        match = _fuzzy_entity_match(name, fuzzy_candidates(name), _FUZZY_THRESHOLD)
        if match:
            return match, False
    return name, True


def set_alias(surface: str, canonical: str, *, kind: str | None = None,
              origin: str = "manual", report_path: str | None = None) -> None:
    """Route `surface` to `canonical` in the store."""
    if not surface or not canonical:
        return
    try:
        _store().aliases.set(surface, canonical, kind=kind or _alias_kind(surface, canonical),
                             origin=origin, report_path=report_path)
    except StoreUnavailable:
        pass


# ── Extraction-time entity linking ───────────────────────────────────────────
# The fact extractor never saw a known entity name: every caller passed an
# empty "known facts" context, so the model coined `Intel Pipeline System` while
# `Intel Pipeline` already existed. Measured 2026-09-03: in 303 of 442
# near-duplicate clusters the later variant was created a day or more after an
# existing one (median gap 6 days) — a lookup would have hit 69% of the time.
# This gives the extractor the known names that actually appear in a chunk, at
# a median cost of ~114 tokens.

_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_GENERIC_SINGLE = frozenset({
    "test", "agent", "agents", "memory", "system", "state", "config", "update",
    "status", "event", "error", "general", "model", "tools", "tool", "skill",
    "skills", "plan", "plans", "notes", "note", "data", "pipeline", "server",
    "service", "client", "task", "tasks", "build", "setup", "review", "research",
    "project", "debug", "audit", "queue", "cache", "user", "users", "session",
    "knowledge", "quality", "policy", "developer", "render", "intelligence",
    "retrieval", "worker", "workers", "graph", "vault", "fact", "facts",
})


def _known_index() -> tuple[dict, int]:
    """{(token, ...): canonical} over every canonical the store knows.

    Cached in the store on `PRAGMA data_version` — the JSON version rebuilt
    this from a 939 KB file whenever its mtime moved.
    """
    def build():
        st = _store()
        index: dict[tuple, str] = {}
        max_n = 1
        canonicals = set(st.entities.all()) | set(st.aliases.all().values())
        for canon in sorted(canonicals):
            if not canon or looks_like_junk_entity(canon):
                continue
            toks = tuple(t.lower() for t in _TOKEN_RE.findall(canon))
            if not toks or len(toks) > 8:
                continue
            # Proper-noun shape only: a canonical with no capital letter and no digit
            # is a slug or a common word (`segment`, `active`, `stack-updates` are
            # all registered "entities" — frontmatter leaked into the alias map).
            # Hints must be high-precision; a missed hint costs nothing, a wrong one
            # steers the extractor into filing facts under a bogus entity.
            if not any(ch.isupper() or ch.isdigit() for ch in canon):
                continue
            if len(toks) == 1 and (len(toks[0]) < 3 or toks[0] in _GENERIC_SINGLE):
                continue
            # keep the first canonical for a token shape; case/punct siblings are aliases anyway
            index.setdefault(toks, canon)
            max_n = max(max_n, len(toks))
        return index, max_n
    try:
        return _store().cached("known_entity_index", build)
    except StoreUnavailable:
        return {}, 1


def known_entities_in_text(text: str, limit: int = 60) -> list[str]:
    """Canonical entity names that appear verbatim (word-bounded) in `text`.

    Multi-token names match case-insensitively. Single-token names must appear
    with the canonical's own capitalisation (or be an all-caps acronym), so a
    lowercase common word in prose does not summon an entity that merely shares
    its spelling. Ordered by first occurrence, longest match first at a
    position, capped at `limit`.
    """
    if not text:
        return []
    index, max_n = _known_index()
    if not index:
        return []
    words = [(m.group(0), m.start()) for m in _TOKEN_RE.finditer(text)]
    lower = [w.lower() for w, _ in words]
    found: dict[str, int] = {}
    i = 0
    while i < len(lower):
        hit = None
        for n in range(min(max_n, len(lower) - i), 0, -1):
            key = tuple(lower[i:i + n])
            canon = index.get(key)
            if canon is None:
                continue
            if n == 1:
                surface = words[i][0]
                if surface != canon and not (surface.isupper() and len(surface) >= 3):
                    continue
            hit = (canon, n)
            break
        if hit:
            canon, n = hit
            found.setdefault(canon, words[i][1])
            i += n
        else:
            i += 1
    ordered = sorted(found.items(), key=lambda kv: kv[1])
    return [c for c, _ in ordered[:limit]]


# ── Schema-gated identity (#537) ─────────────────────────────────────────────
# The extractor mints a new entity row per surface-name variant, which is how
# `Knowledge Graph` (539 facts) acquired `The Graph` (35), `Knowledge Graph
# System` (34), `Entity Relationship Graph` (8), `Relationship Graph` (4) and
# `Vault Relationship Graph` (1) with one edge among them, and `Autonomy Data
# Pipeline` (169) acquired four more. Post-hoc name repair cannot reach those:
# #400 ran the sweep's own `classify_pair` over 12 seed→expected pairs and got
# `OTHER` on 11. So identity is declared instead — one hand-authored schema
# naming each canonical, its type and the variants that mean it, and the write
# path attaches to the declaration rather than inferring it.
#
# Ported from OaK's task kernel (arXiv 2608.22974), where extraction is
# schema-constrained and cross-chunk entities merge on a declared primary key.
# Only that identity component is ported: no OWL/HermiT, and the schema is one
# global file rather than OaK's per-task draft.
#
# Two properties are load-bearing and are what the tests pin:
#   * the match is exact against a declared key or alias — never a similarity
#     score, because similarity is the mechanism that created the problem;
#   * a rejected name is recorded, never silently dropped, and never merged
#     into the nearest existing name.

SCHEMA_FILENAME = "entity_identity_schema.json"
# Types are `app.entity_kind.KINDS` plus the two spellings `entities.kind`
# already carries in kg.sqlite. Deliberately not a second taxonomy — the
# declared type is written to that same column, and the loader below refuses a
# schema that diverges from it.
SCHEMA_TYPES: tuple[str, ...] = (*_ENTITY_KINDS, "pipeline", "subsystem")
ENTITY_CANDIDATES_PATH = VAULT_DERIVED_ROOT / "entity-candidates.jsonl"

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_CACHE: dict[str, dict] = {}
_CANDIDATE_LOCK = threading.Lock()
_KNOWN_CANDIDATES: set[str] = set()
_KNOWN_CANDIDATES_LOADED = False
_KEYS_REGISTERED = False


class IdentitySchemaUnavailable(RuntimeError):
    """The declared-identity schema cannot be read.

    Raised rather than treated as "no declarations". A gate whose input is
    missing reports success on every name that passes through it — this repo
    has been bitten three times by exactly that shape (`graph-baseline.json`
    rewrote itself from the count it was guarding until #5344 froze it;
    `_is_dependency_met` returned True for an unfindable
    upstream until #558 closed it; dream-consolidation gated on a lock file that
    never existed), so
    the absence of this file is an error, not a permissive default.
    """


def _schema_path(path=None) -> Path:
    if path is not None:
        return Path(path)
    return Path(__file__).resolve().parent.parent / "scripts" / "memory" / SCHEMA_FILENAME


def _schema_key(name: str) -> str:
    """Normalisation for DECLARED-key lookup: case, punctuation and whitespace
    are folded; nothing else. Word order, wording and articles are significant
    — folding those is where similarity inference would creep back in."""
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


def load_identity_schema(path=None) -> dict:
    """The declared-identity schema, validated and cached on file mtime.

    Raises `IdentitySchemaUnavailable` if it is missing, unparseable, or
    declares a type outside `SCHEMA_TYPES`.
    """
    p = _schema_path(path)
    key = str(p)
    try:
        mtime = p.stat().st_mtime
    except OSError as e:
        raise IdentitySchemaUnavailable(
            f"declared-identity schema {p} is unreadable ({e}); the extraction "
            f"write gate cannot run without it") from e
    with _SCHEMA_LOCK:
        cached = _SCHEMA_CACHE.get(key)
        if cached and cached.get("_mtime") == mtime and path is None:
            return cached
    if not p.is_file():
        raise IdentitySchemaUnavailable(f"declared-identity schema {p} does not exist")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise IdentitySchemaUnavailable(f"declared-identity schema {p} is not valid JSON: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("entities"), list):
        raise IdentitySchemaUnavailable(
            f"declared-identity schema {p} needs an `entities` list")
    declared = set(data.get("types") or ())
    if not declared <= set(SCHEMA_TYPES):
        raise IdentitySchemaUnavailable(
            f"{p} declares types {sorted(declared - set(SCHEMA_TYPES))} that "
            f"`entities.kind` does not carry")

    index: dict[str, str] = {}
    types: dict[str, str] = {}
    for entry in data["entities"]:
        canon = (entry.get("canonical") or "").strip()
        if not canon:
            raise IdentitySchemaUnavailable(f"{p}: an entity declares no canonical")
        etype = entry.get("type")
        if etype not in declared:
            raise IdentitySchemaUnavailable(
                f"{p}: {canon} declares type {etype!r}, not in the schema's types")
        types.setdefault(canon, etype)
        index.setdefault(_schema_key(canon), canon)
        for alias in entry.get("aliases") or []:
            a = (alias or "").strip()
            if not a:
                continue
            prev = index.get(_schema_key(a))
            if prev is not None and prev != canon:
                # Two entries claiming one surface: the gate's answer would
                # depend on file order, which is not a declaration.
                raise IdentitySchemaUnavailable(
                    f"{p}: {a!r} is declared as an alias of both {prev} and {canon}")
            index[_schema_key(a)] = canon
    data["_index"] = index
    data["_types"] = types
    data["_mtime"] = mtime
    if path is None:
        with _SCHEMA_LOCK:
            _SCHEMA_CACHE[key] = data
    return data


def reset_identity_schema_cache() -> None:
    """Forget the parsed schema, the registration flag and the candidate set."""
    global _KNOWN_CANDIDATES_LOADED, _KEYS_REGISTERED
    with _SCHEMA_LOCK:
        _SCHEMA_CACHE.clear()
    with _CANDIDATE_LOCK:
        _KNOWN_CANDIDATES.clear()
        _KNOWN_CANDIDATES_LOADED = False
    _KEYS_REGISTERED = False


def schema_identity(name: str, path=None) -> str | None:
    """The canonical that DECLARES `name`, by key or alias; None if nothing does.

    Exact after `_schema_key` only. This is the whole point: nothing here
    guesses, so a name that merely resembles `Knowledge Graph` is not sent to
    `Knowledge Graph`.
    """
    try:
        data = load_identity_schema(path)
    except IdentitySchemaUnavailable:
        return None
    return data["_index"].get(_schema_key(name))


def schema_type_of(canonical: str, path=None) -> str | None:
    try:
        return load_identity_schema(path)["_types"].get(canonical)
    except IdentitySchemaUnavailable:
        return None


def normalize_declared_type(raw) -> str | None:
    """Map a model-supplied `entity_type` onto a declared type, or None.

    Tight on purpose: `pipeline`/`Pipeline`/`PIPELINE` all pass, `data
    pipeline` and `banana` do not. An unknown type is a candidate for review,
    not a type the loader guesses at — the category vocabulary got a token
    overlap fallback and produced 287 spellings.
    """
    c = _schema_key(raw)
    if c in SCHEMA_TYPES:
        return c
    if c.endswith("s") and c[:-1] in SCHEMA_TYPES:
        return c[:-1]
    return None


_BRACKET_OPENS = {"(": ")", "[": "]", "{": "}"}
_BRACKET_CLOSES = set(_BRACKET_OPENS.values())


def _brackets_balanced(surface: str) -> bool:
    """True when every bracket opened in `surface` is closed again, in order.

    Unbalanced brackets are not a name carrying a stray character; they are
    evidence the string was cut. `Entity Resolution Sweep (Task` sits in the
    live alias table — a heading read one token too far by a parser, storable
    because nothing looked at the shape, and canonical ever since. The one
    bracketed surface the shipped schema declares, `Knowledge Graph (KG)`,
    balances, so refusing an unbalanced one costs no declaration.
    """
    stack: list[str] = []
    for ch in surface:
        if ch in _BRACKET_OPENS:
            stack.append(_BRACKET_OPENS[ch])
        elif ch in _BRACKET_CLOSES:
            if not stack or stack.pop() != ch:
                return False
    return not stack


def _ensure_alias(surface: str, canonical: str, *, kind: str, origin: str) -> bool:
    """Route `surface` to `canonical` unless it already does. True if written.

    A row a gated apply wrote is left alone. `Aliases.set` upserts on `surface`
    and overwrites `origin` and `report_path` with whatever the caller passes, so
    a declaration differing only in `kind`/`origin` used to retarget an apply's
    row and NULL the run that authorized it — the naming layer ran nightly, so an
    apply could run and the store could read, days later, as if it never had.
    #475's verification is precisely "apply-origin rows that name their report",
    so extraction may not be able to erase that as a side effect. A declaration
    that disagrees with a gated apply is a conflict for a person, not a silent
    upsert; nothing is lost by leaving the applied row standing.
    """
    if not surface or not canonical or surface == canonical:
        return False
    if origin == "schema" and not _brackets_balanced(surface):
        # Scoped to the declaration path on purpose. 28 of the live
        # unbalanced-bracket surfaces are `punct` rows that migration and the
        # sweep produced by legitimately stripping a trailing parenthesis; a
        # blanket refusal inside `Aliases.set` would reject those too. What
        # this guards is a declaration — the thing that is authoritative over
        # every inference — being written from a truncated string.
        logger.warning(
            "declared-identity schema refused alias surface %r → %r: unbalanced "
            "brackets, so the surface is a truncation rather than a name",
            surface, canonical)
        return False
    try:
        st = _store()
    except StoreUnavailable:
        return False
    # `for_canonical` is the indexed lookup; scanning every alias per call
    # would make the gate cost O(3.8k) rows per extracted name. A surface that
    # exists but routes elsewhere is not found here, so the write proceeds —
    # the declaration is authoritative over what an extraction inferred, except
    # against a row that carries a run's provenance.
    routed = st.aliases.resolve(surface)
    if routed:
        for row in st.aliases.for_canonical(routed):
            if row["surface"] == surface:
                if row.get("report_path"):
                    return False
                break
    for row in st.aliases.for_canonical(canonical):
        if row["surface"] == surface and row["kind"] == kind and row["origin"] == origin:
            return False
    st.aliases.set(surface, canonical, kind=kind, origin=origin)
    return True


def _ensure_entity(name: str, type_: str | None) -> None:
    """Register `name`; set its kind only where it has none.

    A declaration must not stomp a kind another writer derived — it fills a
    blank.
    """
    try:
        st = _store()
    except StoreUnavailable:
        return
    if type_ and st.entities.kinds().get(name) is None:
        st.entities.register(name, kind=type_)
    else:
        st.entities.register(name)


def _retract_undeclared_schema_rows(st, schema: dict) -> list[str]:
    """Delete `origin='schema'` alias rows the current declaration no longer resolves.

    A declaration is the only authority this layer has, so a withdrawn one has to
    leave the store with it. `register_schema_keys` used only to install, which
    made withdrawal impossible: the six rows the 2026-09-10 bulk registration
    wrote under an earlier shape of the feature (`extraction_schema.yaml`,
    commit `13fcc71`, not an ancestor of HEAD) survived the move to JSON —
    `e96ab1b` dropped them and even wrote, in the `Memory Capture` entry's own
    `why`, that the bare `Periodic Memory Capture` spelling was deliberately NOT
    declared. The store declared it anyway. That is not inert bookkeeping:
    `gate_entity_name` answers `alias` before `typed_new`, so `Task` still
    resolved to `Entity Resolution Sweep` and every fact naming a task was
    filed against the entity-resolution pipeline.

    The predicate is the SAME normalisation the gate uses to recognise a
    declaration — `_schema_key` folds case, punctuation and whitespace — not a
    literal (surface, canonical) pair. A literal test would delete the
    `kg → Knowledge Graph` row that `gate_entity_name` legitimately mints for a
    declaration spelling `KG`, and the next gate call would write it back:
    churn is exactly what this function exists to prevent.

    A row also goes when its surface is no longer writable — the shape guard in
    `_ensure_alias`. `Entity Resolution Sweep (Task` survives the folded test
    (`_schema_key` drops the parenthesis, so it reads as the declared alias
    `Entity Resolution Sweep Task`) but the declaration path refuses it, and a
    row the declaration path would not write is not the declaration's. Only
    `Knowledge Graph (KG)` is bracketed among declared surfaces, and it
    balances, so this half costs no declaration either.

    Scope is exact. Only `origin='schema'` with a NULL `report_path` is
    retractable — migration/sweep/test/triage rows and #475's apply-provenance
    rows are not this function's to touch. Entities are never unregistered
    here either: an entity dir with facts and edges behind it is a merge-class
    decision for a person, not a side effect of a nightly reconcile.
    """
    index = schema["_index"]
    retracted: list[str] = []
    # The snapshot is taken before the deletes and matched on surface AND
    # canonical when deleting, so a row another writer moved in between answers
    # to no key here and is left standing rather than deleted for a verdict
    # that no longer describes it.
    with st.transaction():
        for row in st.aliases.rows():
            if row["origin"] != "schema" or row.get("report_path"):
                continue
            declared = index.get(_schema_key(row["surface"])) == row["canonical"]
            if declared and _brackets_balanced(row["surface"]):
                continue
            if st.aliases.remove_exact(row["surface"], canonical=row["canonical"],
                                       origin="schema"):
                retracted.append(row["surface"])
    if retracted:
        logger.warning(
            "declared-identity schema retracted %d alias row(s) it no longer "
            "declares: %s", len(retracted), ", ".join(sorted(retracted)))
    return retracted


def register_schema_keys(path=None) -> int:
    """Install every declared key and alias, reconcile the declared population,
    and return the number of rows WRITTEN.

    Idempotent in both directions — a second call over a settled store writes
    nothing and retracts nothing — so a nightly extractor can call it every run
    without churning `created_at`. Declared aliases are `kind='semantic'`: they
    are not a case or punctuation difference (`Autonomy Pipeline` is not
    `Autonomy Data Pipeline` spelled differently), they are a claim that two
    names are one thing, which is what the semantic kind means and why the alias
    table carried exactly one of them before a declaration existed.

    Reconciliation is part of installing: a store that only ever gains alias
    rows is a store in which a withdrawn declaration is permanent policy. See
    `_retract_undeclared_schema_rows`. It runs only for the shipped declaration
    (`path is None`); an explicit `path` is a copy — a fixture or an eval
    overlay — and retracting against it would delete rows the real schema
    supports.
    """
    data = load_identity_schema(path)
    try:
        st = _store()
    except StoreUnavailable as e:
        raise IdentitySchemaUnavailable(f"cannot register declared keys: {e}") from e
    written = 0
    for entry in data["entities"]:
        canon = entry["canonical"]
        _ensure_entity(canon, entry["type"])
        for alias in entry.get("aliases") or []:
            if _ensure_alias(alias.strip(), canon, kind="semantic", origin="schema"):
                written += 1
    if path is None:
        # Installed first, then reconciled: the declared rows must be in place
        # before anything is judged against them, or a retraction could race the
        # install it is supposed to be measured against.
        _retract_undeclared_schema_rows(st, data)
        # `PRAGMA data_version` tracks other connections; this process's own
        # writes need an explicit drop or `entities.kinds()` answers stale.
        st.invalidate_caches()
    return written


def record_entity_candidate(name: str, *, reason: str, source_doc: str | None = None,
                            declared_type=None) -> None:
    """Append a rejected name to the candidates sidecar.

    This is the pressure valve the gate needs: refusing to mint is easy and
    quietly stops remembering things. Each line is one entity the extractor
    wanted to create and was not allowed to, for weekly human review — the
    same shape as the sweep's ambiguous clusters (#338/#336).
    """
    global _KNOWN_CANDIDATES_LOADED
    from datetime import datetime, timezone
    path = ENTITY_CANDIDATES_PATH
    with _CANDIDATE_LOCK:
        if not _KNOWN_CANDIDATES_LOADED and path.exists():
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        try:
                            _KNOWN_CANDIDATES.add(json.loads(line)["name"])
                        except (ValueError, KeyError):
                            continue
            except OSError:
                pass
            _KNOWN_CANDIDATES_LOADED = True
        if name in _KNOWN_CANDIDATES:
            return
        _KNOWN_CANDIDATES.add(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"name": name, "reason": reason, "at": datetime.now(timezone.utc).isoformat()}
        if source_doc:
            row["source_doc"] = source_doc
        if declared_type is not None:
            row["declared_type"] = declared_type
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def gate_entity_name(name: str, *, declared_type=None, source_doc: str | None = None,
                     enforce: bool = True, path=None) -> tuple[str, str]:
    """Decide what an extracted entity name may become. Write-side only.

    Returns `(entity, verdict)`; a verdict of `junk` or `candidate` comes back
    with an empty name, meaning "do not file this".

        schema      the name is a declared key or declared alias → canonical
        alias       the store already routes it → canonical
        typed_new   unclaimed, but carries a declared type → new typed entity
        candidate   unclaimed and untyped → sidecar, nothing created
        register    unclaimed, untyped, `enforce=False` → registered as before
        junk        the existing junk predicate rejects it

    In that order, and the order is the design: a declaration is asked before
    the store, so a human saying "these two names are one thing" outranks
    whatever a previous extraction inferred. Nothing between these answers
    resembles a string metric, and read mode's bounded fuzzy match
    (`resolve(mode="read")`) is untouched — #400/#512 own read-side identity.

    `enforce=False` keeps `register`, the pre-#537 behaviour, for callers that
    only need a name resolved (the extractor reading an entity's existing
    facts back to put in the prompt): refusing a name there would withhold
    context and degrade extraction rather than protect the graph. Writes leave
    it at the default, because a gate you have to remember to enable is a gate
    that gets forgotten.
    """
    global _KEYS_REGISTERED
    raw = (name or "").strip()
    if not raw:
        return "", "junk"
    try:
        schema = load_identity_schema(path)
    except IdentitySchemaUnavailable:
        # Loud, not permissive — see IdentitySchemaUnavailable.
        raise
    if path is None and not _KEYS_REGISTERED:
        # First gate in this process installs the declarations, so the alias
        # table acquires its semantic rows from an extraction run rather than
        # from someone remembering to run a script. Idempotent, so every
        # nightly run can call it, and reads register too: a declaration is a
        # fact about the store, not a write-side privilege.
        _KEYS_REGISTERED = True
        register_schema_keys()
    canon = schema["_index"].get(_schema_key(raw))
    if canon is not None:
        if raw != canon:
            _ensure_alias(raw, canon, kind="semantic", origin="schema")
        _ensure_entity(canon, schema["_types"].get(canon))
        return canon, "schema"
    try:
        st = _store()
        hit = st.aliases.resolve(raw) or st.entities.lookup(raw)
    except StoreUnavailable:
        hit = None
    if hit:
        return hit, "alias"
    if is_backlog_citation_entity(raw):
        # This is the mint site, so the refusal lives here too and not only in
        # the extractor's junk check (#743): `task` is a legal `SCHEMA_TYPES`
        # value and the extraction prompt asks for a type on every entity, so a
        # citation carrying `declared_type='task'` walked into `typed_new` and
        # registered. It is refused on the `register` branch as well, so
        # `enforce=False` cannot mint one either. A name the store ALREADY has
        # resolves to `alias` above and still files: expiring the rows this minted
        # is a person's call on live graph data, not a side effect of a gate.
        record_entity_candidate(raw, reason="backlog/board-item citation",
                                source_doc=source_doc, declared_type=declared_type)
        return "", "candidate"
    type_ = normalize_declared_type(declared_type)
    if type_ is not None:
        _ensure_entity(raw, type_)
        return raw, "typed_new"
    if not enforce:
        _ensure_entity(raw, None)
        return raw, "register"
    record_entity_candidate(raw, reason="no declared type", source_doc=source_doc,
                            declared_type=declared_type)
    return "", "candidate"
