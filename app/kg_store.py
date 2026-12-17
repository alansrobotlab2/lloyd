"""The knowledge-graph store: edges, aliases, entity registry, fact index.

One SQLite file (`app.paths.VAULT_KG_DB`, WAL mode) behind one module. Until
2026-09 these lived in two JSON blobs under the facts root that six programs
in three processes rewrote whole, with no lock and one atomic writer between
them. That produced the 08-22 wipe and the 09-03 suffix-merge incident, and
it meant a crash mid-write could hand the next reader a truncated file that
looked exactly like an empty graph.

Rules:
  * Nothing outside this module opens the database.
  * A reader that finds no database raises `StoreUnavailable` rather than
    being handed an empty one; `KGStore(path)` and `configure(path)` are the
    named routes that provision a new file (beside the declared store only).
  * Every write is a transaction; `transaction()` nests.
  * Every edge and alias says where it came from (`origin`) and when.
  * The markdown fact files stay the human-readable fact layer. `facts_idx`
    is derived from them and can always be rebuilt with `facts_idx.reindex()`.

Process-level caches (adjacency, degree, alias map) key on `version()` —
SQLite's `PRAGMA data_version`, which changes whenever *another* connection
commits, combined with a local serial that this connection bumps on its own
commits. That replaces the mtime checks the JSON readers used.

Usage:
    from app.kg_store import store
    s = store()
    s.edges.add({"source": "Lloyd", "target": "vLLM", "type": "uses",
                 "provenance": "STATED", "origin": "fact_relate"})
    s.aliases.set("vllm", "vLLM", kind="case", origin="sweep")
    s.resolve("VLLM")  # -> "vLLM"
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

import yaml

from app.paths import DATA_ROOT, VAULT_FACTS_ROOT, VAULT_KG_DB, VAULT_KG_DB_DEFAULT

try:  # ~10x faster than the pure-Python loader; all input is our own files
    from yaml import CSafeLoader as _YamlLoader  # type: ignore
except ImportError:  # pragma: no cover
    from yaml import SafeLoader as _YamlLoader  # type: ignore

logger = logging.getLogger("app.kg_store")

SCHEMA_VERSION = 1

# Alias kinds — how the surface form differs from the canonical.
ALIAS_KINDS = ("self", "case", "punct", "suffix", "semantic", "manual")
# Where a row came from. Free-form is allowed, these are the known writers.
ORIGINS = ("extractor", "sweep", "semantic", "fact_add", "fact_relate", "seed",
           "classifier", "conversation", "revert", "migration", "manual", "legacy")
# The edge origins a rebuild cannot re-derive, so `kg_rebuild.py export` carries
# them into `edges.json` instead of leaving them to extraction. Re-extraction
# builds an edge only from an entity named inside a fact's prose
# (`fact_extractor.py:551`), so an edge written by anything that never read the
# prose — `fact_relate`, or a maintenance linker stamping `manual` (#1019) — has
# no second source and is gone if it is not carried. Lives here rather than as a
# literal in the export filter because several readers share the value, which is
# what #1151's rule says such a value's address is.
CARRY_EDGE_ORIGINS = ("fact_relate", "manual")

EDGE_COLUMNS = (
    "id", "source", "target", "type", "confidence", "provenance", "created_at",
    "expired_at", "expired_reason", "source_doc", "evidence", "classifier_model",
    "classifier_meta", "superseded_edge_id", "origin",
)
# Legacy edge fields that have no column of their own ride along in `extra`.
_EDGE_EXTRA_FIELDS = ("reason", "superseded_edge", "invalid_at")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS entities (
    name        TEXT PRIMARY KEY,
    name_lc     TEXT NOT NULL,
    kind        TEXT,
    definition  TEXT,
    source_hash TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS entities_lc ON entities(name_lc);

CREATE TABLE IF NOT EXISTS aliases (
    surface     TEXT PRIMARY KEY,
    surface_lc  TEXT NOT NULL,
    canonical   TEXT NOT NULL,
    kind        TEXT NOT NULL,
    origin      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    report_path TEXT
);
CREATE INDEX IF NOT EXISTS aliases_lc ON aliases(surface_lc);
CREATE INDEX IF NOT EXISTS aliases_canonical ON aliases(canonical);

CREATE TABLE IF NOT EXISTS edges (
    id                 INTEGER PRIMARY KEY,
    source             TEXT NOT NULL,
    target             TEXT NOT NULL,
    type               TEXT NOT NULL,
    confidence         REAL NOT NULL DEFAULT 0.5,
    provenance         TEXT,
    created_at         TEXT NOT NULL,
    expired_at         TEXT,
    expired_reason     TEXT,
    source_doc         TEXT,
    evidence           TEXT,
    classifier_model   TEXT,
    classifier_meta    TEXT,
    superseded_edge_id INTEGER,
    origin             TEXT,
    extra              TEXT
);
CREATE INDEX IF NOT EXISTS edges_source ON edges(source);
CREATE INDEX IF NOT EXISTS edges_target ON edges(target);
CREATE INDEX IF NOT EXISTS edges_expired ON edges(expired_at);
CREATE UNIQUE INDEX IF NOT EXISTS edges_active_unique
    ON edges(source, target, type) WHERE expired_at IS NULL;

CREATE TABLE IF NOT EXISTS facts_idx (
    entity      TEXT NOT NULL,
    category    TEXT NOT NULL,
    fact_id     TEXT,
    text_hash   TEXT NOT NULL,
    fact        TEXT,
    confidence  REAL,
    created_at  TEXT,
    valid_at    TEXT,
    source_doc  TEXT,
    source_hash TEXT,
    provenance  TEXT,
    expired_at  TEXT,
    invalid_at  TEXT,
    file_path   TEXT NOT NULL,
    -- Which session wrote the fact (#1709). Derived from the markdown row, so
    -- it survives reindex(): the value lives in the fact, not here.
    session_id  TEXT
);
CREATE INDEX IF NOT EXISTS facts_entity ON facts_idx(entity);
CREATE INDEX IF NOT EXISTS facts_file ON facts_idx(file_path);
CREATE INDEX IF NOT EXISTS facts_source_doc ON facts_idx(source_doc);
-- `facts_session` is NOT created here: on a database that predates #1709 the
-- column does not exist yet at this point in the script, and an index on it
-- would fail the whole executescript and leave the store unopenable. It is
-- created in `_init_schema`, after the ALTER that adds the column.
"""


class StoreUnavailable(RuntimeError):
    """The store cannot be opened or read.

    Deliberately not "return an empty graph": an unreadable store must never
    look like an empty one to a writer. Read paths may catch this and degrade.
    Raised for a file that exists and will not open, for a closed connection,
    and — since #1236 — for a path where no database is at all: `store()`
    refuses rather than letting sqlite create an empty file whose every count
    answers 0.
    """


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def text_hash(text: str) -> str:
    """The store's key for "the same claim": strip, casefold, sha256[:16].

    Public because it is what a writer must compute to ask the store whether
    it already holds a fact — see `_FactsIdx.find_duplicate`. Two copies of
    this function is how a dedupe guard and the index disagree; there was
    already a second one at `scripts/memory/kg_rebuild.py:174`.
    """
    return hashlib.sha256((text or "").strip().lower().encode("utf-8")).hexdigest()[:16]


_text_hash = text_hash   # internal call sites and existing tests


def _jsonable(v: Any) -> Any:
    if isinstance(v, (_dt.date, _dt.datetime)):
        return v.isoformat()
    return v


# ── Store ────────────────────────────────────────────────────────────────────

class KGStore:
    """One SQLite file. Thread-safe: every operation runs under one RLock on
    one long-lived connection, so `PRAGMA data_version` means what the cache
    needs it to mean (see module docstring)."""

    def __init__(self, path: Path | str, *, create: bool = False):
        # Relative first, and BEFORE the `create` branch: `create=True` skips
        # `_refuse_stray_create` entirely, so a rule living inside that guard is
        # skipped by exactly the route a typo takes (#3734).
        target = _refuse_relative(path)
        self.path = target if create else _refuse_stray_create(target)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._serial = 0           # bumps on our own commits
        self._txn_depth = 0
        self._cache: dict[str, tuple[tuple[int, int], Any]] = {}
        self.edges = _Edges(self)
        self.aliases = _Aliases(self)
        self.entities = _Entities(self)
        self.facts_idx = _FactsIdx(self)
        self._open()

    # ── connection ──────────────────────────────────────────────────────
    def _open(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.path), timeout=30.0, isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._conn = conn
            self._init_schema()
        except sqlite3.Error as exc:
            raise StoreUnavailable(f"cannot open {self.path}: {exc}") from exc

    def _init_schema(self) -> None:
        # executescript() commits on its own, so it must not run inside
        # transaction(). Every statement is IF NOT EXISTS; a crash between
        # two of them just means the next open finishes the job.
        with self._lock:
            self._conn.executescript(_SCHEMA)
        with self.transaction() as c:
            c.execute("INSERT INTO meta(key, value) VALUES ('schema_version', ?) "
                      "ON CONFLICT(key) DO NOTHING", (str(SCHEMA_VERSION),))
            # Additive migrations go here, `queue.py:_init_db` style:
            cols = {r[1] for r in c.execute("PRAGMA table_info(facts_idx)")}
            if "session_id" not in cols:
                # #1709: a live database predates the column, and `CREATE TABLE
                # IF NOT EXISTS` above will never add it. A full `reindex()`
                # backfills the value from the markdown; until then the column
                # is NULL for rows whose file has not been re-read.
                c.execute("ALTER TABLE facts_idx ADD COLUMN session_id TEXT")
            # After the ALTER, for the reason stated on the index in _SCHEMA.
            c.execute("CREATE INDEX IF NOT EXISTS facts_session "
                      "ON facts_idx(session_id)")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StoreUnavailable(f"{self.path} is closed")
        return self._conn

    # ── transactions ────────────────────────────────────────────────────
    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """`BEGIN IMMEDIATE` … `COMMIT`, nestable. The outermost level owns
        the commit; any exception rolls the whole thing back."""
        with self._lock:
            outer = self._txn_depth == 0
            if outer:
                try:
                    self.conn.execute("BEGIN IMMEDIATE")
                except sqlite3.Error as exc:
                    raise StoreUnavailable(f"cannot begin transaction on {self.path}: {exc}") from exc
            self._txn_depth += 1
            try:
                yield self.conn
            except BaseException:
                self._txn_depth -= 1
                if outer:
                    self.conn.execute("ROLLBACK")
                raise
            else:
                self._txn_depth -= 1
                if outer:
                    self.conn.execute("COMMIT")
                    self._serial += 1
                    self._cache.clear()

    def _query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            try:
                return self.conn.execute(sql, params).fetchall()
            except sqlite3.DatabaseError as exc:
                raise StoreUnavailable(f"read failed on {self.path}: {exc}") from exc

    # ── versioning / cache ──────────────────────────────────────────────
    def version(self) -> tuple[int, int]:
        """(data_version, local_serial). Changes on any commit from any process."""
        with self._lock:
            try:
                dv = self.conn.execute("PRAGMA data_version").fetchone()[0]
            except sqlite3.DatabaseError as exc:
                raise StoreUnavailable(f"read failed on {self.path}: {exc}") from exc
            return (int(dv), self._serial)

    def cached(self, key: str, build):
        """Memoise `build()` under `key` until the store version moves."""
        with self._lock:
            v = self.version()
            hit = self._cache.get(key)
            if hit is not None and hit[0] == v:
                return hit[1]
            value = build()
            self._cache[key] = (v, value)
            return value

    def invalidate_caches(self) -> None:
        with self._lock:
            self._cache.clear()

    # ── meta ────────────────────────────────────────────────────────────
    def meta_get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        rows = self._query("SELECT value FROM meta WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    def meta_set(self, key: str, value: Any) -> None:
        with self.transaction() as c:
            c.execute("INSERT INTO meta(key, value) VALUES (?, ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, str(value)))

    # ── resolution ──────────────────────────────────────────────────────
    def resolve(self, name: str) -> Optional[str]:
        """alias table → entity registry (exact, then case-insensitive)."""
        name = (name or "").strip()
        if not name:
            return None
        hit = self.aliases.resolve(name)
        if hit is not None:
            return hit
        return self.entities.lookup(name)

    # ── export / import / backup ────────────────────────────────────────
    def export_json(self, dest_dir: Path | str) -> dict[str, Path]:
        """Write `_relationships.json` and `entity-aliases.json` in the legacy
        format under `dest_dir`. Self-identities are included in the alias
        file (the legacy readers expected them). Returns the paths."""
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        from app.atomic_io import atomic_write_text
        edges = [self.edges._row_to_legacy(r) for r in self.edges.all_rows()]
        rel = dest / "_relationships.json"
        atomic_write_text(rel, json.dumps({"schema_version": 1, "edges": edges}, indent=2,
                                          ensure_ascii=False), fsync=True)
        alias_map = self.aliases.all()
        for name in self.entities.all():
            alias_map.setdefault(name, name)
        al = dest / "entity-aliases.json"
        atomic_write_text(al, json.dumps(alias_map, indent=2, sort_keys=True,
                                         ensure_ascii=False), fsync=True)
        return {"relationships": rel, "aliases": al}

    def import_json(self, rel_path: Optional[Path | str] = None,
                    alias_path: Optional[Path | str] = None,
                    *, classify_alias=None, origin: str = "migration") -> dict[str, int]:
        """Load the legacy JSON files. Idempotent on edges (an identical
        (source, target, type, created_at) row is not inserted twice) and on
        aliases (upsert). `classify_alias(surface, canonical) -> kind` names the
        alias kind; default is a shape guess."""
        stats = {"edges": 0, "edges_skipped": 0, "aliases": 0, "entities": 0}
        with self.transaction():
            if rel_path and Path(rel_path).exists():
                data = json.loads(Path(rel_path).read_text(encoding="utf-8"))
                if not isinstance(data, dict) or not isinstance(data.get("edges"), list):
                    raise StoreUnavailable(f"{rel_path} has no `edges` list")
                existing = {
                    (r["source"], r["target"], r["type"], r["created_at"])
                    for r in self._query("SELECT source, target, type, created_at FROM edges")
                }
                for e in data["edges"]:
                    key = (e.get("source"), e.get("target"), e.get("type"), e.get("created_at"))
                    if key in existing or not all(key[:3]):
                        stats["edges_skipped"] += 1
                        continue
                    self.edges._insert_raw(e, origin=e.get("origin") or origin, allow_dup_active=True)
                    existing.add(key)
                    stats["edges"] += 1
            if alias_path and Path(alias_path).exists():
                raw = json.loads(Path(alias_path).read_text(encoding="utf-8"))
                for surface, canonical in raw.items():
                    if not surface or not canonical:
                        continue
                    if surface == canonical:
                        if self.entities.register(canonical) is not None:
                            stats["entities"] += 1
                        continue
                    kind = classify_alias(surface, canonical) if classify_alias else _guess_kind(surface, canonical)
                    self.aliases.set(surface, canonical, kind=kind, origin=origin)
                    stats["aliases"] += 1
        return stats

    def backup(self, dest_path: Path | str) -> Path:
        """Consistent copy via the SQLite backup API — safe under writers."""
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        with self._lock:
            out = sqlite3.connect(str(tmp))
            try:
                self.conn.backup(out)
            finally:
                out.close()
        os.replace(tmp, dest)
        return dest

    def integrity_check(self) -> str:
        return self._query("PRAGMA integrity_check")[0][0]

    def stats(self) -> dict[str, int]:
        return {
            "edges_total": self.edges.count(active_only=False),
            "edges_active": self.edges.count(active_only=True),
            "aliases": self.aliases.count(),
            "entities": self.entities.count(),
            "facts": self.facts_idx.count(),
        }


_ALIAS_TOKEN_RE = __import__("re").compile(r"[a-z0-9]+")


def alias_kind(surface: str, canonical: str) -> str:
    """How a surface form differs from its canonical.

    The one implementation — entity_naming, _shared and the migration all
    call this, so an alias written by the extractor is classified the same
    way as one written by the sweep.

    Tokenises on non-alphanumerics rather than whitespace, so `vllm-engine`
    against `vLLM` reads as a suffix difference, not an unrelated semantic
    merge.
    """
    if surface == canonical:
        return "self"
    if surface.lower() == canonical.lower():
        return "case"
    st = _ALIAS_TOKEN_RE.findall(surface.lower())
    ct = _ALIAS_TOKEN_RE.findall(canonical.lower())
    if st == ct:
        return "punct"
    if st and ct and (st[:len(ct)] == ct or ct[:len(st)] == st):
        return "suffix"
    return "semantic"


# Back-compat name used by import_json's default.
_guess_kind = alias_kind


# ── Edges ────────────────────────────────────────────────────────────────────

_EDGE_TYPE_SEP_RE = re.compile(r"[-\s]+")

#: `origin` stamped on every row `normalize_types` writes, so a migration's own
#: rows are separable from the data it moved:
#: `SELECT count(*) FROM edges WHERE origin='migration:edge-type-spelling'`.
TYPE_MIGRATION_ORIGIN = "migration:edge-type-spelling"
#: The reason text recorded on both sides of every change the migration makes —
#: `expired_reason` on the row it retires, `reason` in the new row's `extra`.
TYPE_MIGRATION_REASON = "#1161 edge-type spelling normalization"


def canonical_edge_type(type_: str) -> str:
    """The store's one spelling for an edge type: lowercase, `_` between words.

    Edge types arrived two ways — the extractor and the classifier wrote
    `related_to`, while `conversation_relations.py` declared a wholly hyphenated
    vocabulary and persisted it verbatim — so at triage on 2026-09-18 the store
    held 5,615 `related_to` and 91 `related-to` active rows of one relation
    (backlog #1161; the live store was rebuilt since and its counts moved, which
    is why no count here is written in the present tense). Every type match here is exact
    (`find_active`, `active(types=)`), so the split silently hid the hyphenated
    half from any filtered read, and one (source, target) pair could be active
    under both spellings at once.

    Folding happens at the write boundary, not in a reader, because a reader
    cannot fix the dedupe lookup that let the duplicate row in.

    Spelling only, never vocabulary: `conflicts-with` becomes `conflicts_with`,
    **not** `competes_with`. Whether those two relations should be one is
    backlog #546's question, and folding one into the other would erase the
    identity of 683 real edges to settle it.
    """
    folded = _EDGE_TYPE_SEP_RE.sub("_", (type_ or "").strip().lower()).strip("_")
    while "__" in folded:
        folded = folded.replace("__", "_")
    return folded


#: The closed edge-type vocabulary (#546): every type a writer in this tree
#: emits, in canonical spelling. `fact_relate` refuses anything outside it,
#: because that tool took `type` verbatim and minted a one-off type per call
#: (`informs`, `ships`, `shares_mechanism_with`, `upgrade_candidate_for` were
#: all count-1 `fact_relate` rows). Retrieval's weights, the relation
#: classifier's `VOCABULARY` and the conversation linker's types are asserted
#: to be members by `tests/test_edge_type_vocabulary.py` rather than kept in
#: sync by comment. Adding a type is an edit here plus a weight in
#: `agent_mcp/retrieval.py` if it should rank above the default.
EDGE_TYPES: frozenset[str] = frozenset({
    # the relation classifier's vocabulary (classify-relationships.py)
    "uses", "depends_on", "implements", "supersedes", "part_of", "created_by",
    "discusses", "competes_with", "related_to", "mentions",
    # structural / cooccurrence edges retrieval down-weights
    "co_mentioned", "wiki_link_co_occurrence",
    # directional types retrieval can walk (DIRECTIONAL_EDGE_TYPES)
    "built_on", "describes",
    # the conversation linker (conversation_relations.py) and its default
    "designed_by", "superseded_by", "required_by", "derived_from", "produces",
    "conflicts_with", "co_accessed",
})


class _Edges:
    def __init__(self, store: KGStore):
        self._s = store

    # ── row shaping ─────────────────────────────────────────────────────
    @staticmethod
    def _row_to_dict(r: sqlite3.Row) -> dict:
        d = {k: r[k] for k in EDGE_COLUMNS}
        if d.get("classifier_meta"):
            try:
                d["classifier_meta"] = json.loads(d["classifier_meta"])
            except (TypeError, ValueError):
                pass
        extra = r["extra"]
        if extra:
            try:
                d.update(json.loads(extra))
            except (TypeError, ValueError):
                pass
        return d

    @classmethod
    def _row_to_legacy(cls, r: sqlite3.Row) -> dict:
        """Today's `_relationships.json` shape plus `id`/`origin`/`evidence`."""
        d = cls._row_to_dict(r)
        return {k: v for k, v in d.items() if v is not None or k in
                ("expired_at", "source_doc", "confidence", "provenance", "created_at")}

    def _insert_raw(self, e: dict, *, origin: str, allow_dup_active: bool = False) -> int:
        extra = {k: e[k] for k in _EDGE_EXTRA_FIELDS if e.get(k) is not None}
        for k, v in e.items():
            if k not in EDGE_COLUMNS and k not in _EDGE_EXTRA_FIELDS and k != "extra" and v is not None:
                extra[k] = v
        meta = e.get("classifier_meta")
        if isinstance(meta, (dict, list)):
            meta = json.dumps(meta, ensure_ascii=False)
        expired_at = e.get("expired_at") or None
        # One spelling per relation reaches the table, however the caller spelled
        # it. The fold sits here as well as in `add` because `retype`,
        # `rewrite_endpoint` and the legacy JSON import all insert through this
        # same statement (#1161).
        params = (
            e["source"], e["target"], canonical_edge_type(e["type"]),
            float(e.get("confidence", 0.5) or 0.0),
            e.get("provenance"), e.get("created_at") or _now(),
            expired_at, e.get("expired_reason"),
            e.get("source_doc"), e.get("evidence"),
            e.get("classifier_model"), meta,
            e.get("superseded_edge_id"), origin,
            json.dumps(extra, ensure_ascii=False, default=str) if extra else None,
        )
        sql = ("INSERT INTO edges(source, target, type, confidence, provenance, created_at, "
               "expired_at, expired_reason, source_doc, evidence, classifier_model, "
               "classifier_meta, superseded_edge_id, origin, extra) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
        c = self._s.conn
        try:
            cur = c.execute(sql, params)
        except sqlite3.IntegrityError:
            if not allow_dup_active or expired_at is not None:
                raise
            # Legacy data can hold two active rows for one key. Keep the
            # first as active and bring this one in expired, so nothing
            # is lost and the unique index holds from here on.
            params = params[:6] + (e.get("created_at") or _now(),
                                   "migration: duplicate active edge") + params[8:]
            cur = c.execute(sql, params)
        return int(cur.lastrowid)

    # ── reads ───────────────────────────────────────────────────────────
    def by_id(self, edge_id: int) -> Optional[dict]:
        rows = self._s._query("SELECT * FROM edges WHERE id=?", (edge_id,))
        return self._row_to_dict(rows[0]) if rows else None

    def all_rows(self, include_expired: bool = True) -> list[sqlite3.Row]:
        sql = "SELECT * FROM edges" + ("" if include_expired else " WHERE expired_at IS NULL")
        return self._s._query(sql + " ORDER BY id")

    def all(self, include_expired: bool = True) -> list[dict]:
        return [self._row_to_dict(r) for r in self.all_rows(include_expired)]

    def active_endpoints(self, exclude_types: Iterable[str] = (),
                         min_confidence: float = 0.0) -> list[tuple]:
        """`(source, target, type, confidence, provenance, created_at)` for
        every active edge, as bare tuples.

        For whole-graph views that need no more than that. `active()` shapes
        every row into a dict and parses `classifier_meta` and `extra`; over
        the 58k active edges that was ~1.3 s of the Memory graph's 1.5 s cold
        build, for columns the graph never read.
        """
        where = ["expired_at IS NULL"]
        params: list[Any] = []
        ex = list(exclude_types)
        if ex:
            where.append("type NOT IN (%s)" % ",".join("?" * len(ex))); params.extend(ex)
        if min_confidence > 0:
            where.append("confidence >= ?"); params.append(float(min_confidence))
        rows = self._s._query(
            "SELECT source, target, type, confidence, provenance, created_at FROM edges "
            "WHERE " + " AND ".join(where) + " ORDER BY id", tuple(params))
        return [tuple(r) for r in rows]

    def active(self, source: Optional[str] = None, target: Optional[str] = None,
               types: Optional[Iterable[str]] = None, *, either: Optional[str] = None,
               min_confidence: float = 0.0) -> list[dict]:
        """Active edges, optionally filtered. `either=name` matches source OR target."""
        where = ["+expired_at IS NULL" if either is not None else "expired_at IS NULL"]  # unary +: the #4033 note at file end
        params: list[Any] = []
        if source is not None:
            where.append("source=?"); params.append(source)
        if target is not None:
            where.append("target=?"); params.append(target)
        if either is not None:
            where.append("(source=? OR target=?)"); params.extend([either, either])
        if types:
            tl = list(types)
            where.append("type IN (%s)" % ",".join("?" * len(tl))); params.extend(tl)
        if min_confidence > 0:
            where.append("confidence >= ?"); params.append(float(min_confidence))
        rows = self._s._query("SELECT * FROM edges WHERE " + " AND ".join(where) + " ORDER BY id",
                              tuple(params))
        return [self._row_to_dict(r) for r in rows]

    def count(self, active_only: bool = True) -> int:
        sql = "SELECT COUNT(*) FROM edges" + (" WHERE expired_at IS NULL" if active_only else "")
        return int(self._s._query(sql)[0][0])

    def by_type(self, active_only: bool = True) -> list[dict]:
        """Edge types with their counts, highest first: `[{"type", "count"}]`.

        The store's side of the question #1161 was found by
        (`type GLOB '*-*'` over active rows, grouped), and the cheap one to
        re-run after a rebuild to prove the vocabulary is still one-spelled."""
        sql = ("SELECT type, COUNT(*) AS count FROM edges"
               + (" WHERE expired_at IS NULL" if active_only else "")
               + " GROUP BY type ORDER BY count DESC, type")
        return [dict(r) for r in self._s._query(sql)]

    def find_active(self, source: str, target: str, type_: str) -> Optional[dict]:
        rows = self._s._query(
            "SELECT * FROM edges WHERE source=? AND target=? AND type=? AND expired_at IS NULL",
            (source, target, type_))
        return self._row_to_dict(rows[0]) if rows else None

    def adjacency(self, min_confidence: float = 0.0) -> dict[str, list[dict]]:
        """node → [edge dict] over active edges; every edge listed under both
        endpoints. Cached until the store version moves; the confidence
        filter is applied on the cached structure."""
        def build():
            adj: dict[str, list[dict]] = {}
            for r in self._s._query(
                "SELECT id, source, target, type, confidence, provenance, source_doc "
                "FROM edges WHERE expired_at IS NULL"
            ):
                e = {"id": r["id"], "source": r["source"], "target": r["target"],
                     "type": r["type"], "confidence": float(r["confidence"] or 0.0),
                     "provenance": r["provenance"], "source_doc": r["source_doc"]}
                adj.setdefault(e["source"], []).append(e)
                if e["target"] != e["source"]:
                    adj.setdefault(e["target"], []).append(e)
            return adj
        adj = self._s.cached("adjacency", build)
        if min_confidence <= 0:
            return adj
        return {n: [e for e in es if e["confidence"] >= min_confidence] for n, es in adj.items()}

    def degree(self) -> dict[str, int]:
        """Entity → active-edge count. Cached until the store version moves."""
        def build():
            counts: dict[str, int] = {}
            for r in self._s._query(
                "SELECT source, target FROM edges WHERE expired_at IS NULL"):
                counts[r["source"]] = counts.get(r["source"], 0) + 1
                counts[r["target"]] = counts.get(r["target"], 0) + 1
            return counts
        return self._s.cached("degree", build)

    def degree_ci(self) -> dict[str, int]:
        """Lowercased entity → summed degree, for callers that key on lowercase."""
        def build():
            out: dict[str, int] = {}
            for name, n in self.degree().items():
                k = name.lower()
                out[k] = out.get(k, 0) + n
            return out
        return self._s.cached("degree_ci", build)

    def nodes(self) -> set[str]:
        return set(self.degree().keys())

    # ── writes ──────────────────────────────────────────────────────────
    def add(self, edge: dict, *, origin: Optional[str] = None) -> int:
        """Insert an active edge. Returns the id of the new row, or of the
        existing active (source, target, type) row when one is already there.
        Self-loops are refused.

        `type` is stored in its canonical spelling (`canonical_edge_type`), so
        `related-to` and `related_to` are one edge and one row — the two-active
        rows for one pair that #1161 found is what happens when the fold comes
        after this lookup instead of before it."""
        src, tgt = (edge.get("source") or "").strip(), (edge.get("target") or "").strip()
        # Fold BEFORE the dedupe lookup below: `find_active` matches `type`
        # exactly, so looking up the hyphenated spelling would miss the
        # canonical row and insert a second active edge for one relation.
        typ = canonical_edge_type(edge.get("type") or "")
        if not src or not tgt or not typ:
            raise ValueError("edge needs source, target and type")
        if src == tgt:
            raise ValueError(f"refusing self-loop edge on {src!r}")
        e = dict(edge, source=src, target=tgt, type=typ)
        e["expired_at"] = None
        with self._s.transaction():
            existing = self.find_active(src, tgt, typ)
            if existing is not None:
                return int(existing["id"])
            return self._insert_raw(e, origin=origin or e.get("origin") or "unknown")

    def expire(self, edge_id: int, reason: str, at: Optional[str] = None) -> bool:
        with self._s.transaction() as c:
            cur = c.execute(
                "UPDATE edges SET expired_at=?, expired_reason=? WHERE id=? AND expired_at IS NULL",
                (at or _now(), reason, edge_id))
            return cur.rowcount > 0

    def reactivate(self, edge_id: int) -> bool:
        """Undo `expire`. Any *other* active row on the same key is expired
        first so the unique index keeps holding."""
        with self._s.transaction() as c:
            row = self.by_id(edge_id)
            if row is None or row["expired_at"] is None:
                return False
            other = self.find_active(row["source"], row["target"], row["type"])
            if other is not None and other["id"] != edge_id:
                self.expire(other["id"], f"reactivated edge {edge_id} takes this key")
            c.execute("UPDATE edges SET expired_at=NULL, expired_reason=NULL WHERE id=?", (edge_id,))
            return True

    def retype(self, old_id: int, new_edge: dict, *, origin: str, reason: str = "retyped") -> int:
        """Expire `old_id` and add `new_edge` with `superseded_edge_id=old_id`,
        in one transaction. Any other active edge on the same (source, target)
        pair — whatever its type — is expired too, so one pair has one typed
        relation at a time."""
        with self._s.transaction():
            old = self.by_id(old_id)
            if old is None:
                raise ValueError(f"edge {old_id} not found")
            src = new_edge.get("source") or old["source"]
            tgt = new_edge.get("target") or old["target"]
            self.expire(old_id, reason)
            for other in self.active(source=src, target=tgt):
                if other["id"] != old_id:
                    self.expire(other["id"], f"{reason}: pair re-typed as {new_edge.get('type')}")
            e = dict(new_edge, source=src, target=tgt, superseded_edge_id=old_id)
            e.setdefault("source_doc", old.get("source_doc"))
            e.setdefault("created_at", _now())
            e["expired_at"] = None
            return self._insert_raw(e, origin=origin)

    def normalize_types(self, *, origin: str = TYPE_MIGRATION_ORIGIN,
                        reason: str = TYPE_MIGRATION_REASON,
                        dry_run: bool = False) -> dict:
        """Retype every active edge whose stored type is not canonical (#1161).

        These rows predate `canonical_edge_type`: `conversation_relations.py`
        persisted a hyphenated vocabulary of its own, so at triage on
        2026-09-18 97 active edges sat under `related-to`, `depends-on` and
        `conflicts-with` — invisible to every exact-match type filter, weighted
        at retrieval's 0.3 default instead of 0.6/1.0, and duplicated where the
        same pair also existed under the canonical spelling. A store rebuild on
        2026-09-23/24 re-derived the edges and the count is 0 today; this stays
        because the rebuild is not a fix (the linker writes hyphenated rows into
        whatever store it is pointed at) and a re-derived store can inherit rows
        from an older export.

        The rules, because this runs over a live store:

          * **Active rows only.** An expired hyphenated row is the record of a
            relation that already stopped being true; rewriting its type would
            falsify the history the expiry exists to keep.
          * **A collision expires, never deletes.** When the canonical spelling
            is already active on that (source, target) pair, the hyphenated row
            is retired with the surviving row's id named in `expired_reason`.
          * **A retype inserts before it expires**, so the relation is never
            absent between the two writes; the new row carries `origin`, the
            reason, `superseded_edge_id` and the old row's `extra` payload.
          * **Idempotent.** The second pass finds no candidate, because the fold
            in `_insert_raw` guarantees every row this wrote is canonical.

        Returns `{"candidates", "retyped", "expired", "dry_run"}`: `retyped` is
        canonical rows inserted, `expired` rows retired — a retype does both, a
        collision only expires.
        """
        candidates = [r for r in self._s._query(
            "SELECT * FROM edges WHERE expired_at IS NULL ORDER BY id")
            if canonical_edge_type(r["type"]) != r["type"]]
        report: dict[str, Any] = {"candidates": len(candidates), "retyped": 0,
                                  "expired": 0, "dry_run": dry_run}
        if not candidates:
            return report

        def plan(row) -> tuple[str, bool]:
            """(canonical type, does it collide with an active canonical row)"""
            canon = canonical_edge_type(row["type"])
            return canon, self.find_active(row["source"], row["target"], canon) is not None

        if dry_run:
            for row in candidates:
                _, collides = plan(row)
                report["expired" if collides else "retyped"] += 1
            return report

        with self._s.transaction():
            for row in candidates:
                old_id, old_type = int(row["id"]), row["type"]
                canon, collides = plan(row)
                if collides:
                    clash = self.find_active(row["source"], row["target"], canon)
                    self.expire(old_id, f"{reason}: duplicate of active edge "
                                        f"{clash['id']} after folding {old_type!r} "
                                        f"to {canon!r} (origin {origin})")
                    report["expired"] += 1
                    continue
                moved = dict(row)
                stored_extra = moved.pop("extra", None)
                if stored_extra:
                    try:
                        moved.update(json.loads(stored_extra))
                    except (TypeError, ValueError):
                        pass
                moved["type"] = canon
                moved["superseded_edge_id"] = old_id
                moved["reason"] = f"{reason}: {old_type!r} -> {canon!r}"
                moved["migrated_from"] = {"edge_id": old_id, "type": old_type,
                                          "origin": row["origin"]}
                moved["expired_at"] = None
                new_id = self._insert_raw(moved, origin=origin)
                self.expire(old_id, f"{reason}: retyped as edge {new_id} "
                                    f"({old_type!r} -> {canon!r})")
                report["retyped"] += 1
                report["expired"] += 1
        return report

    def rewrite_endpoint(self, old_name: str, new_name: str, *, origin: str,
                         reason: Optional[str] = None) -> list[tuple[int, int]]:
        """Merge helper: every active edge touching `old_name` is expired and
        re-added with `new_name` in its place. History survives; returns
        [(old_id, new_id)] so a revert can be exact. When the rewritten edge
        already exists active, new_id is that existing row's id."""
        reason = reason or f"merge: {old_name!r} -> {new_name!r}"
        pairs: list[tuple[int, int]] = []
        with self._s.transaction():
            for e in self.active(either=old_name):
                src = new_name if e["source"] == old_name else e["source"]
                tgt = new_name if e["target"] == old_name else e["target"]
                self.expire(e["id"], reason)
                if src == tgt:
                    # A merge that folds an edge onto itself has nothing to keep.
                    continue
                existing = self.find_active(src, tgt, e["type"])
                if existing is not None:
                    # Keep the earlier created_at and the higher confidence, as
                    # the JSON-era sweep did on rewrite-induced collisions.
                    self._s.conn.execute(
                        "UPDATE edges SET confidence=MAX(confidence, ?), "
                        "created_at=MIN(created_at, ?) WHERE id=?",
                        (e["confidence"], e["created_at"], existing["id"]))
                    pairs.append((e["id"], existing["id"]))
                    continue
                new = {k: v for k, v in e.items() if k not in ("id", "expired_at", "expired_reason")}
                new.update(source=src, target=tgt, superseded_edge_id=e["id"])
                new_id = self._insert_raw(new, origin=origin)
                pairs.append((e["id"], new_id))
        return pairs

    def revert_rewrites(self, pairs: Iterable[tuple[int, int]], *, reason: str) -> int:
        """Exact inverse of `rewrite_endpoint`: expire new_id, reactivate old_id."""
        n = 0
        with self._s.transaction():
            for old_id, new_id in pairs:
                new = self.by_id(new_id)
                if new is not None and new.get("superseded_edge_id") == old_id:
                    self.expire(new_id, reason)
                if self.reactivate(old_id):
                    n += 1
        return n


# ── Aliases ──────────────────────────────────────────────────────────────────

class _Aliases:
    def __init__(self, store: KGStore):
        self._s = store

    def resolve(self, name: str) -> Optional[str]:
        """Case-insensitive surface → canonical. Exact-case match wins."""
        name = (name or "").strip()
        if not name:
            return None
        rows = self._s._query(
            "SELECT surface, canonical FROM aliases WHERE surface_lc=? ORDER BY created_at",
            (name.lower(),))
        if not rows:
            return None
        for r in rows:
            if r["surface"] == name:
                return r["canonical"]
        return rows[0]["canonical"]

    def set(self, surface: str, canonical: str, *, kind: str, origin: str,
            report_path: Optional[str] = None) -> None:
        surface, canonical = surface.strip(), canonical.strip()
        if not surface or not canonical:
            raise ValueError("alias needs surface and canonical")
        if surface == canonical:
            # A self-identity is an entity registration, not an alias.
            self._s.entities.register(canonical)
            return
        if kind not in ALIAS_KINDS:
            raise ValueError(f"unknown alias kind {kind!r}")
        with self._s.transaction() as c:
            c.execute(
                "INSERT INTO aliases(surface, surface_lc, canonical, kind, origin, created_at, report_path) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(surface) DO UPDATE SET "
                "canonical=excluded.canonical, kind=excluded.kind, origin=excluded.origin, "
                "created_at=excluded.created_at, report_path=excluded.report_path",
                (surface, surface.lower(), canonical, kind, origin, _now(), report_path))

    def remove(self, surface: str) -> bool:
        with self._s.transaction() as c:
            return c.execute("DELETE FROM aliases WHERE surface=?", (surface,)).rowcount > 0

    def remove_where(self, *, canonical: str, surface_lc: Optional[str] = None) -> list[str]:
        """Drop aliases routing to `canonical` (optionally only one surface,
        case-insensitively). Returns the surfaces removed — for revert reports."""
        with self._s.transaction() as c:
            if surface_lc is not None:
                rows = c.execute("SELECT surface FROM aliases WHERE canonical=? AND surface_lc=?",
                                 (canonical, surface_lc.lower())).fetchall()
                c.execute("DELETE FROM aliases WHERE canonical=? AND surface_lc=?",
                          (canonical, surface_lc.lower()))
            else:
                rows = c.execute("SELECT surface FROM aliases WHERE canonical=?", (canonical,)).fetchall()
                c.execute("DELETE FROM aliases WHERE canonical=?", (canonical,))
            return [r["surface"] for r in rows]

    def remove_exact(self, surface: str, *, canonical: str, origin: str,
                     unreported: bool = True) -> bool:
        """Delete one row, keyed on everything that identifies it.

        Neither existing remover can answer "this row and only this row":
        `remove` keys on `surface` alone, so it takes whatever the surface
        routes to now, and `remove_where` keys on (`canonical`, `surface_lc`),
        so it also takes every case-variant of that surface — including the
        ones a different provenance wrote. A retraction that must leave other
        origins standing needs surface, canonical and origin all in the WHERE
        clause, and `unreported` keeps #475's protection in the statement
        rather than in the caller's memory."""
        sql = "DELETE FROM aliases WHERE surface=? AND canonical=? AND origin=?"
        args: list = [surface, canonical, origin]
        if unreported:
            sql += " AND report_path IS NULL"
        with self._s.transaction() as c:
            return c.execute(sql, args).rowcount > 0

    def for_canonical(self, canonical: str) -> list[dict]:
        return [dict(r) for r in self._s._query(
            "SELECT surface, kind, origin, created_at, report_path FROM aliases WHERE canonical=? ORDER BY surface",
            (canonical,))]

    def all(self) -> dict[str, str]:
        """surface → canonical (no self-identities; see entities.all())."""
        return {r["surface"]: r["canonical"] for r in
                self._s._query("SELECT surface, canonical FROM aliases ORDER BY surface")}

    def all_lower(self) -> dict[str, str]:
        """lowercased surface → canonical, plus every entity mapped to itself.
        Cached until the store version moves — this is the hot lookup map."""
        def build():
            out: dict[str, str] = {}
            for r in self._s._query("SELECT surface_lc, canonical FROM aliases ORDER BY created_at"):
                out.setdefault(r["surface_lc"], r["canonical"])
            for r in self._s._query("SELECT name_lc, name FROM entities ORDER BY created_at"):
                out.setdefault(r["name_lc"], r["name"])
            return out
        return self._s.cached("alias_map_lower", build)

    def rows(self) -> list[dict]:
        return [dict(r) for r in self._s._query("SELECT * FROM aliases ORDER BY surface")]

    def count(self) -> int:
        return int(self._s._query("SELECT COUNT(*) FROM aliases")[0][0])


# ── Entities ─────────────────────────────────────────────────────────────────

class _Entities:
    def __init__(self, store: KGStore):
        self._s = store

    def register(self, name: str, *, kind: Optional[str] = None,
                 definition: Optional[str] = None, source_hash: Optional[str] = None) -> Optional[str]:
        """Insert `name` if missing (exact case). Returns the name when a row
        was created, None when it already existed. Never merges cases: two
        directories that differ only by case are two rows, as on disk."""
        name = (name or "").strip()
        if not name:
            return None
        with self._s.transaction() as c:
            cur = c.execute(
                "INSERT INTO entities(name, name_lc, kind, definition, source_hash, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(name) DO NOTHING",
                (name, name.lower(), kind, definition, source_hash, _now(), _now()))
            if cur.rowcount == 0:
                if kind or definition or source_hash:
                    c.execute(
                        "UPDATE entities SET kind=COALESCE(?, kind), definition=COALESCE(?, definition), "
                        "source_hash=COALESCE(?, source_hash), updated_at=? WHERE name=?",
                        (kind, definition, source_hash, _now(), name))
                return None
            return name

    def exists(self, name: str) -> bool:
        return bool(self._s._query("SELECT 1 FROM entities WHERE name=?", (name,)))

    def lookup(self, name: str) -> Optional[str]:
        """Exact-case match first, then the earliest-registered case variant."""
        name = (name or "").strip()
        if not name:
            return None
        rows = self._s._query("SELECT name FROM entities WHERE name_lc=? ORDER BY created_at, name",
                              (name.lower(),))
        if not rows:
            return None
        for r in rows:
            if r["name"] == name:
                return name
        return rows[0]["name"]

    def get(self, name: str) -> Optional[dict]:
        rows = self._s._query("SELECT * FROM entities WHERE name=?", (name,))
        return dict(rows[0]) if rows else None

    def rename(self, old: str, new: str) -> bool:
        with self._s.transaction() as c:
            row = self.get(old)
            if row is None:
                return False
            c.execute("DELETE FROM entities WHERE name=?", (old,))
            c.execute(
                "INSERT INTO entities(name, name_lc, kind, definition, source_hash, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET updated_at=excluded.updated_at",
                (new, new.lower(), row["kind"], row["definition"], row["source_hash"],
                 row["created_at"], _now()))
            return True

    def remove(self, name: str) -> bool:
        with self._s.transaction() as c:
            return c.execute("DELETE FROM entities WHERE name=?", (name,)).rowcount > 0

    def all(self) -> list[str]:
        return [r["name"] for r in self._s._query("SELECT name FROM entities ORDER BY name")]

    def kinds(self) -> dict[str, str]:
        """name → kind, for every entity that has one. Cached on store version."""
        def build():
            return {r["name"]: r["kind"] for r in
                    self._s._query("SELECT name, kind FROM entities WHERE kind IS NOT NULL")}
        return self._s.cached("entity_kinds", build)

    def backfill_kinds(self, *, overwrite: bool = False) -> dict[str, int]:
        """Set `kind` from app.entity_kind, using each entity's own source
        document when the fact index knows one.

        The UI legend and the classifier's verb gate both read this, so it
        has to be derived once and stored rather than guessed per request.
        """
        from app.entity_kind import derive_kind
        source_docs = {
            r["entity"]: r["source_doc"] for r in self._s._query(
                "SELECT entity, MIN(source_doc) AS source_doc FROM facts_idx "
                "WHERE source_doc IS NOT NULL GROUP BY entity")
        }
        stats = {"set": 0, "unchanged": 0}
        with self._s.transaction() as c:
            rows = self._s._query(
                "SELECT name, kind FROM entities" if overwrite
                else "SELECT name, kind FROM entities WHERE kind IS NULL")
            for r in rows:
                kind = derive_kind(r["name"], source_docs.get(r["name"]))
                if kind == r["kind"]:
                    stats["unchanged"] += 1
                    continue
                c.execute("UPDATE entities SET kind=?, updated_at=? WHERE name=?",
                          (kind, _now(), r["name"]))
                stats["set"] += 1
        return stats

    def search(self, q: str, limit: int = 50) -> list[str]:
        """Entity names containing `q`, case-insensitive, shortest first.

        Shortest-first because a search for `lloyd` should surface `Lloyd`
        before `Lloyd Voice Pipeline Integration Notes`.
        """
        like = f"%{(q or '').lower()}%"
        return [r["name"] for r in self._s._query(
            "SELECT name FROM entities WHERE name_lc LIKE ? "
            "ORDER BY LENGTH(name), name LIMIT ?", (like, int(limit)))]

    def rows(self) -> list[dict]:
        return [dict(r) for r in self._s._query("SELECT * FROM entities ORDER BY name")]

    def count(self) -> int:
        return int(self._s._query("SELECT COUNT(*) FROM entities")[0][0])


# ── Fact index ───────────────────────────────────────────────────────────────

def parse_fact_file(path: Path) -> tuple[dict, list[dict]]:
    """(frontmatter, facts) for one markdown fact file. Corrupt or non-fact
    files come back as ({}, []); the caller decides what that means."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}, []
    if not text.startswith("---"):
        return {}, []
    end = text.find("\n---", 3)
    if end == -1:
        return {}, []
    try:
        fm = yaml.load(text[3:end], Loader=_YamlLoader) or {}
    except Exception:
        return {}, []
    if not isinstance(fm, dict):
        return {}, []
    facts = fm.get("facts")
    if not isinstance(facts, list):
        return fm, []
    return fm, [f for f in facts if isinstance(f, dict)]


class _FactsIdx:
    def __init__(self, store: KGStore):
        self._s = store

    # ── build ───────────────────────────────────────────────────────────
    #: How far a chained alias may be followed. Live table measured 2026-09-21:
    #: 107 rows whose canonical is itself a surface; the longest chain in the
    #: table is 3 hops (`nightly_reflection → nightly-reflection → Nightly
    #: Reflection → Nightly Reflection Pipeline`), and among surfaces that
    #: actually carry active facts the longest is 2 (`Codemode → CodeMode →
    #: Code Mode`). The bound is only a cycle guard — a table that somehow
    #: cycles cannot spin here. No cycle exists today, checked by walking every
    #: surface: `cycles present: 0`.
    _ALIAS_HOPS = 6

    def _canonical_key(self, name: str, memo: Optional[dict] = None) -> str:
        """The index key for an entity name: its canonical when the alias table
        declares one, the literal name when it does not.

        Three decisions live here, and each is load-bearing:

        * **Folded at index-build time, never by a one-off UPDATE.** The index is
          derived, not authoritative: the key is re-derived from the file's own
          `entity:` tag on every per-file reindex (which every fact-file write
          triggers, `agent_mcp/facts.py`) and on every full rebuild
          (`scripts/memory/kg_rebuild.py:772`). Rows retagged in place therefore
          revert the next time anyone touches the file — 17,202 active rows under
          1,430 alias surfaces were on the live index when this was written
          (2026-09-21, of 319,451 active rows).
        * **Follows declared alias rows only.** Name-shape similarity is not
          evidence: `Voice-Loop`, `Voice Pipeline` and `voice` are three distinct
          systems and keep three keys (`06f0e41`). That is also why a `None` from
          `Aliases.resolve` is answered with the literal, never a guess.
        * **Follows a chain to its end, applying `resolve` at each hop.** One hop
          is not enough on the live table: 107 alias rows point at a canonical
          that is itself a surface, which would leave 81 active rows across 11
          surfaces filed under a surface — the exact defect the fold removes,
          one level down. Every hop is a declared row, so this is still not a
          guess.

        The file's tag is deliberately left alone: the contamination gate reads
        the frontmatter (`scripts/memory/kg_hygiene.py:83-121`), and 872 active
        rows (2026-09-21) sit in directories that are themselves alias surfaces,
        so rewriting tags there would light up a gate that has nothing to do with
        the key. `file_path` likewise never moves — the files already sit in the
        canonical directory; only the key was wrong.

        `memo` is a caller-scoped cache; its lifetime is one `reindex` call so a
        row written mid-rebuild cannot be shadowed by a stale fold. A full-tree
        rebuild sees 27,688 distinct keys over 319,495 rows (2026-09-21), so the
        memo is what keeps the fold off the hot path: one lookup per name, not
        per row.
        """
        if memo is None:
            memo = {}
        hit = memo.get(name)
        if hit is not None:
            return hit
        key = name
        for _ in range(self._ALIAS_HOPS):
            nxt = self._s.aliases.resolve(key)
            if not nxt or nxt == key:
                break
            key = nxt
        memo[name] = key
        return key

    def _rows_for_file(self, path: Path, root: Path,
                       memo: Optional[dict] = None) -> list[tuple]:
        fm, facts = parse_fact_file(path)
        if not facts:
            return []
        entity = self._canonical_key(str(fm.get("entity") or path.parent.name), memo)
        category = str(fm.get("category") or (path.stem.rsplit("-", 1)[-1] if "-" in path.stem else "general"))
        # The one caller is `reindex`, which proves containment before it calls
        # (`_require_in_root`), so this cannot raise. It used to fall back to
        # `str(path)`, and that fallback is the half that actually landed the
        # absolute `/tmp/...` spellings in `file_path` (#4227).
        rel = str(path.relative_to(root))
        rows = []
        for f in facts:
            text = str(f.get("fact") or "")
            if not text.strip():
                continue
            rows.append((
                # A per-fact override is its own name: fold it too, or a file
                # that carries another entity's facts re-splits that family. The
                # same memo serves both folds, so a file that repeats one
                # override across hundreds of facts costs one lookup, not one
                # query per row.
                self._canonical_key(str(f.get("entity") or entity), memo),
                str(f.get("category") or category),
                f.get("id"), _text_hash(text), text,
                _float_or_none(f.get("confidence")),
                _jsonable(f.get("created_at")), _jsonable(f.get("valid_at")),
                f.get("source_doc"), f.get("source_hash"), f.get("provenance"),
                _jsonable(f.get("expired_at")), _jsonable(f.get("invalid_at")), rel,
                # #1709: attribution is read off the fact row, never off a
                # write-time argument, so a rebuild from the markdown reproduces
                # it exactly. An empty string in the row is "unattributed".
                (f.get("session_id") or None),
            ))
        return rows

    _INSERT = ("INSERT INTO facts_idx(entity, category, fact_id, text_hash, fact, confidence, "
               "created_at, valid_at, source_doc, source_hash, provenance, expired_at, invalid_at, "
               "file_path, session_id) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")

    #: One fact file's `file_path` spelling is decided here, once, for both
    #: `reindex`'s `DELETE … WHERE file_path=?` and `_rows_for_file`'s insert.
    #:
    #: Literal containment against **the root passed in**, never against
    #: `VAULT_FACTS_ROOT`: a temp tree is a legitimate root (`reindex(root=tmp_path
    #: / "facts")` in the tests, and the migrate, repair, quarantine, expiry and
    #: knowledge-health scripts all name their own), and the spelling accepted here
    #: is exactly the spelling that gets stored, so a path that passes cannot have
    #: its delete and its insert disagree on `file_path`. A `..` component is
    #: refused with the same rule: it sits under the root only as a string, and
    #: resolves straight out of it — which is why
    #: `scripts/memory/quarantine_general_facts.py::files_to_clear` refuses to feed
    #: such a stored path back to `reindex`.
    #:
    #: No `resolve()` on either side, deliberately: fact trees are written by
    #: `atomic_write_text`, so a symlinked entity dir is a spelling the store
    #: indexes correctly today (both sides of the comparison keep the same
    #: root-relative string), and resolving here would refuse it.
    #:
    #: The rule exists because `reindex` and `_rows_for_file` used to answer a
    #: `relative_to` ValueError by storing `str(path)` verbatim. That is how 6 rows
    #: of the live 204,999 came to name `/tmp/blastroute2_u9ny_mb6/{A,B,C,D}.md`
    #: with `created_at`, `source_doc` and `provenance` NULL (measured 2026-11-17):
    #: an ad-hoc trial indexed a scratch corpus against the live root. Such a row is
    #: unattributable, and since `/tmp` is tmpfs here it is also unresurrectable — a
    #: full `reindex()` walks `root` and can never re-derive a file outside it. The
    #: residue sweep's `_kg_index_residue` owns the rows that are already there;
    #: this refuses to add more. `_refuse_stray_create` applies the sibling rule to
    #: a store FILE's path; nothing had ever applied one to a row's.
    @staticmethod
    def _require_in_root(path: Path, root: Path) -> Path:
        """Return `path` if it sits under `root`; raise `ValueError` naming both if not."""
        esc = False
        try:
            esc = ".." in path.relative_to(root).parts
        except ValueError:
            esc = True
        if esc:
            raise ValueError(
                f"refusing to index the fact file {path}: it is not under the facts root "
                f"{root} it is being indexed against. `facts_idx.file_path` is stored "
                f"relative to that root, so an out-of-root path would be written verbatim "
                f"and could never be rebuilt from it (#4227).")
        return path

    def reindex(self, paths: Optional[Iterable[Path]] = None, root: Optional[Path] = None,
                *, register_entities: bool = True) -> dict[str, int]:
        """Rebuild the index from the markdown files. With `paths`, only those
        files are re-read (rows for each path are replaced); without, the
        whole tree under `root` is walked and the table replaced. Entity dirs
        seen are registered.

        With `paths`, every one of them is proven to sit under `root` before the
        transaction opens (see `_require_in_root`), so a call that refuses one path
        has neither written nor deleted anything — the whole batch is refused rather
        than half-applied. The walk (`paths=None`) needs no such proof: a file found
        under `root` is under it."""
        root = Path(root or VAULT_FACTS_ROOT)
        stats = {"files": 0, "facts": 0, "entities_registered": 0}
        if paths is None:
            # Sorted so a rebuild indexes in the same order every time: the
            # row order is what `for_entity` returns, and a diff of two
            # reindexes should be empty when nothing changed.
            files = sorted(p for d in sorted(root.iterdir())
                           if d.is_dir() and not d.name.startswith((".", "_"))
                           for p in d.glob("*.md")) if root.exists() else []
            full = True
        else:
            files = [self._require_in_root(Path(p), root) for p in paths]
            full = False
        with self._s.transaction() as c:
            if full:
                c.execute("DELETE FROM facts_idx")
            seen_dirs: set[str] = set()
            memo: dict[str, str] = {}     # one call's scope, see `_canonical_key`
            for p in files:
                # Containment is settled above (and holds by construction for the
                # walk), so this never raises: `rel` is always the tree-relative
                # spelling, which is the only spelling a row may carry.
                rel = str(p.relative_to(root))
                if not full:
                    c.execute("DELETE FROM facts_idx WHERE file_path=?", (rel,))
                if not p.exists():
                    continue
                rows = self._rows_for_file(p, root, memo)
                if rows:
                    c.executemany(self._INSERT, rows)
                stats["files"] += 1
                stats["facts"] += len(rows)
                seen_dirs.add(p.parent.name)
            if register_entities:
                for name in seen_dirs:
                    if self._s.entities.register(name) is not None:
                        stats["entities_registered"] += 1
            if full:
                c.execute("INSERT INTO meta(key, value) VALUES ('last_reindex', ?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (_now(),))
        return stats

    def update_file(self, path: Path, root: Optional[Path] = None,
                    *, register_entities: bool = True) -> int:
        """Re-read one fact file after a write. Returns rows indexed."""
        return self.reindex([path], root=root, register_entities=register_entities)["facts"]

    #: How many `file_path` values one `UPDATE … IN (…)` statement may carry.
    #: SQLite bounds the variables per statement (`SQLITE_MAX_VARIABLE_NUMBER`:
    #: 999 before 3.32, 32,766 after — this box runs 3.53.1), and a live clean
    #: hands over every fact file at once: 23,630 files over 142,824 rows measured
    #: through this module on 2026-10-09. That fits today's ceiling by a factor of
    #: 1.4 and would not have fit an older SQLite at all, so the retire below
    #: chunks instead of binding the bound's size to the size of the vault.
    _EXPIRE_CHUNK = 500

    def expire_files(self, paths: Iterable[Path | str], *,
                     root: Optional[Path | str] = None,
                     at: Optional[str] = None) -> int:
        """Retire every LIVE row belonging to a fact file that is being removed.

        Returns the number of rows this call expired — the rows are marked, never
        deleted, which is the store's own convention and is load-bearing twice:

        * `find_duplicate` refuses an incoming fact only on a live row
          (`expired_at IS NULL AND invalid_at IS NULL`), and its docstring says
          an expired copy "does not refuse a new one". A row whose file has been
          deleted therefore has to stop being live, or it refuses the very
          re-derivation that would have replaced it (#2483: a `--clean` rebuild
          lost the fact outright, and the `created_at` #2350 went to
          `capture_created_at` to preserve died with it, because the refused
          write never reaches the stamp site).
        * An expired row is still a row, so `exact_duplicate_stats` — the #499
          trend — counts the same `rows` before a clean as after it. Deleting
          instead (which is what `reindex(paths=…)` does to a path that no longer
          exists: `DELETE FROM facts_idx WHERE file_path=?` then skips the
          missing file) would unblock the refusal too, but by shrinking that
          denominator, so the measure of duplicate-ingestion would move whenever
          anyone ran a rebuild. Expiry was chosen for that reason.

        A row that already carries `expired_at` or `invalid_at` is left as it is:
        its verdict stands, and the count returned is the rows THIS call retired.

        `paths` are matched on the same tree-relative spelling `reindex` stored
        them with, so `root` must be the tree they were indexed against —
        `VAULT_FACTS_ROOT` for the live store, the caller's own facts dir for a
        temp one.
        """
        root = Path(root or VAULT_FACTS_ROOT)
        rels: set[str] = set()
        for p in paths:
            p = Path(p)
            try:
                rels.add(str(p.relative_to(root)))
            except ValueError:
                rels.add(str(p))
        rels.discard("")
        if not rels:
            return 0
        ordered, ts = sorted(rels), at or _now()
        total = 0
        with self._s.transaction() as c:
            for i in range(0, len(ordered), self._EXPIRE_CHUNK):
                chunk = ordered[i:i + self._EXPIRE_CHUNK]
                total += c.execute(
                    "UPDATE facts_idx SET expired_at=? "
                    "WHERE expired_at IS NULL AND invalid_at IS NULL "
                    f"AND file_path IN ({','.join('?' * len(chunk))})",
                    (ts, *chunk)).rowcount
        return total

    # ── reads ───────────────────────────────────────────────────────────
    @staticmethod
    def _row(r: sqlite3.Row) -> dict:
        return {k: r[k] for k in r.keys()}

    def for_entity(self, name: str, category: Optional[str] = None, as_of: Optional[str] = None,
                   include_expired: bool = False) -> list[dict]:
        where, params = ["entity=?"], [name]
        if category:
            where.append("category=?"); params.append(category)
        if not include_expired:
            if as_of:
                where.append("(valid_at IS NULL OR valid_at <= ?)"); params.append(as_of)
                where.append("(expired_at IS NULL OR expired_at > ?)"); params.append(as_of)
                where.append("(invalid_at IS NULL OR invalid_at > ?)"); params.append(as_of)
            else:
                where.append("expired_at IS NULL AND invalid_at IS NULL")
        rows = self._s._query("SELECT * FROM facts_idx WHERE " + " AND ".join(where) + " ORDER BY rowid",
                              tuple(params))
        return [self._row(r) for r in rows]

    def active_for_source(self, source_doc: str) -> list[dict]:
        """Every active row filed from one vault note, oldest first.

        The read half of superseding a re-extracted note
        (`agent_mcp.fact_supersede`): which facts that note's earlier bytes
        produced, with the `source_hash` each was extracted under. Read-only;
        the expiry itself goes through the fact files and `reindex`.
        """
        if not source_doc:
            return []
        rows = self._s._query(
            "SELECT * FROM facts_idx WHERE source_doc=? AND expired_at IS NULL "
            "AND invalid_at IS NULL ORDER BY rowid", (source_doc,))
        return [self._row(r) for r in rows]

    def active_counts_by_source_hash(self) -> list[dict]:
        """`[{source_doc, source_hash, n}]` over active rows that name both.

        What `scripts/memory/supersede_report.py` compares against each note's
        current bytes to say how many active facts came from earlier versions.
        """
        rows = self._s._query(
            "SELECT source_doc, source_hash, COUNT(*) AS n FROM facts_idx "
            "WHERE expired_at IS NULL AND invalid_at IS NULL "
            "AND source_doc IS NOT NULL AND source_doc != '' "
            "AND source_hash IS NOT NULL AND source_hash != '' "
            "GROUP BY source_doc, source_hash")
        return [self._row(r) for r in rows]

    def for_session(self, session_id: str) -> list[dict]:
        """Every row the index attributes to one session, oldest first (#1709).

        A turn's own write record: what a worker reconciles its self-reported
        count against. Empty for a session that wrote nothing, and for any
        session before #1709 — nothing before that carries the stamp.
        """
        if not session_id:
            return []
        rows = self._s._query(
            "SELECT * FROM facts_idx WHERE session_id=? ORDER BY rowid", (session_id,))
        return [self._row(r) for r in rows]

    def count_by_session(self, session_id: str) -> int:
        """How many facts one session's writes account for. See `for_session`."""
        if not session_id:
            return 0
        return int(self._s._query(
            "SELECT COUNT(*) FROM facts_idx WHERE session_id=?", (session_id,))[0][0])

    def count(self, entity: Optional[str] = None, active_only: bool = False) -> int:
        sql, params = "SELECT COUNT(*) FROM facts_idx", []
        where = []
        if entity is not None:
            where.append("entity=?"); params.append(entity)
        if active_only:
            where.append("expired_at IS NULL AND invalid_at IS NULL")
        if where:
            sql += " WHERE " + " AND ".join(where)
        return int(self._s._query(sql, tuple(params))[0][0])

    def entity_fact_counts(self, active_only: bool = True) -> dict[str, int]:
        """entity → fact count. Cached until the store version moves."""
        key = "fact_counts_active" if active_only else "fact_counts_all"
        def build():
            sql = "SELECT entity, COUNT(*) AS n FROM facts_idx"
            if active_only:
                sql += " WHERE expired_at IS NULL AND invalid_at IS NULL"
            sql += " GROUP BY entity"
            return {r["entity"]: int(r["n"]) for r in self._s._query(sql)}
        return self._s.cached(key, build)

    def file_row_counts(self) -> dict[str, int]:
        """`file_path` → how many rows the index holds for that file.

        Read-only, for a reader that reconciles the index against the markdown
        tree (#3849). The knowledge-health report walks the tree and this table
        counts the same facts from the other side, and nothing compared the two:
        `Provenance coverage` is measured over the index while every other hygiene
        metric is measured over the walk, so an index row whose file the walk never
        opened is certified by one check and inspected by none.

        Per path rather than one total, because a surplus has two causes with
        different remedies — a file that no longer exists, and a file the reader
        parsed fewer records out of than the index holds — and a count of distinct
        paths cannot tell them apart. `file_path` is stored relative to the root
        the write happened under (`_rows_for_file`), so a caller comparing it to a
        walk must resolve its own files against that same root.
        """
        return {r["file_path"]: int(r["n"]) for r in self._s._query(
            "SELECT file_path, COUNT(*) AS n FROM facts_idx GROUP BY file_path")}

    def categories_for(self, entity: str) -> list[str]:
        return [r["category"] for r in self._s._query(
            "SELECT DISTINCT category FROM facts_idx WHERE entity=? ORDER BY category", (entity,))]

    def find_duplicate(self, entity: str, text: str, *,
                       include_expired: bool = False) -> Optional[dict]:
        """The row that already holds `text` for `entity`, in ANY category.

        Keyed on `(entity, text_hash)` and read from the index rather than
        from the file a writer is about to append to. That distinction is the
        defect: of the 5,591 same-entity duplicate groups measured in the live
        store on 2026-09-12, 4,839 are cross-file AND cross-category, so a
        check scoped to the target file structurally cannot see them.

        Returns the earliest indexed copy (`entity`, `category`, `fact_id`,
        `text_hash`, `file_path`) or None. Expired/invalid copies do not
        refuse a new one unless `include_expired`: re-stating a superseded
        claim is a new claim — the same rule `remember` documents, and the
        reason this method refuses nothing and expires nothing.
        """
        where, params = ["entity=?", "text_hash=?"], [entity, _text_hash(text)]
        if not include_expired:
            where.append("expired_at IS NULL AND invalid_at IS NULL")
        rows = self._s._query(
            "SELECT entity, category, fact_id, text_hash, file_path FROM facts_idx WHERE "
            + " AND ".join(where) + " ORDER BY rowid LIMIT 1", tuple(params))
        return self._row(rows[0]) if rows else None

    def exact_duplicate_stats(self) -> dict:
        """Store-wide exact-duplicate totals, measured on `text_hash`.

        `fact_id` cannot answer this: it is a per-file counter (`fact-001`
        restarts in every entity/category file), so two rows sharing one are
        normal, not duplicated. Rows include expired and invalid ones — this
        is the number the #499 trend is read on, and a retired row is still a
        row ingestion wrote. `same_entity_*` is the #499 denominator: one text
        held twice by one entity, in any pair of categories.

        `same_source_*` (#1942) is the other denominator, and it is read on a
        DIFFERENT row set, which is why `active_rows` is returned beside it:
        over active rows only (`expired_at` and `invalid_at` both NULL), the
        `(entity, source_doc)` groups holding more than one row, and the rows
        in them beyond the first. Rows with no `source_doc` name no source and
        are in no group. These rows all carry distinct text, so `text_hash`
        has no traction on them (0 exact twins against 79,780 same-source
        rows of 121,127 active, 2026-10-01). It is a population at risk, not a
        duplicate count: one document legitimately supports many claims about
        one entity. Divide it by `active_rows`, never by `rows`.
        """
        r = self._s._query("SELECT COUNT(*), COUNT(DISTINCT text_hash) FROM facts_idx")[0]
        rows, distinct_texts = int(r[0]), int(r[1])
        groups = int(self._s._query(
            "SELECT COUNT(*) FROM (SELECT text_hash FROM facts_idx "
            "GROUP BY text_hash HAVING COUNT(*) > 1)")[0][0])
        se = self._s._query(
            "SELECT COUNT(*), COALESCE(SUM(n - 1), 0), COUNT(DISTINCT entity) FROM "
            "(SELECT entity, text_hash, COUNT(*) AS n FROM facts_idx "
            "GROUP BY entity, text_hash HAVING COUNT(*) > 1)")[0]
        active = "expired_at IS NULL AND invalid_at IS NULL"
        active_rows = int(self._s._query(
            f"SELECT COUNT(*) FROM facts_idx WHERE {active}")[0][0])
        ss = self._s._query(
            "SELECT COUNT(*), COALESCE(SUM(n - 1), 0) FROM "
            "(SELECT COUNT(*) AS n FROM facts_idx "
            f"WHERE {active} AND source_doc IS NOT NULL AND source_doc != '' "
            "GROUP BY entity, source_doc HAVING COUNT(*) > 1)")[0]
        return {"rows": rows, "distinct_texts": distinct_texts,
                "active_rows": active_rows,
                "same_source_paraphrase_groups": int(ss[0]),
                "same_source_redundant_rows": int(ss[1]),
                "duplicate_rows": rows - distinct_texts, "groups": groups,
                "same_entity_groups": int(se[0]),
                "same_entity_redundant_rows": int(se[1]),
                "entities_with_exact_dupes": int(se[2])}

    def entities_with_category(self, category: str) -> set[str]:
        return {r["entity"] for r in self._s._query(
            "SELECT DISTINCT entity FROM facts_idx WHERE category=?", (category,))}

    def last_reindex(self) -> Optional[str]:
        return self._s.meta_get("last_reindex")


def _float_or_none(v: Any) -> Optional[float]:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


# ── Process default ──────────────────────────────────────────────────────────

_default_lock = threading.Lock()
_default: Optional[KGStore] = None
_default_path: Path = VAULT_KG_DB


def _require_database(path: Path) -> Path:
    """Refuse a path that holds no database, before sqlite can invent one.

    `sqlite3.connect` CREATES the file and `_init_schema()` then fills it with
    empty tables, so a read against an absent path answers `0` for every count
    with no exception anywhere. That is the false clean bill rule 7 of
    `architecture/knowledge-graph.md` exists to stop, and it was reachable
    through the documented recipe itself: `_pipeline/` is gitignored, so it is
    never present in a self-modification worktree, and the same
    `facts_idx.count()` answered 0 from a worktree and 300k-odd from the live
    tree — both shaped like an answer. `app/uptake.py` had written this probe
    by hand for itself; the store owes it to every reader.

    A writer that means to CREATE a database says so by name: `KGStore(path)`
    and `configure(path)` still provision an absent path — inside the data root
    only beside the declared store, unless `create=True` (`_refuse_stray_create`).
    """
    if not path.is_file():
        raise StoreUnavailable(
            f"no knowledge-graph database at {path.resolve()}; refusing to read a "
            "row count from a store that is not there. Create one deliberately "
            "with KGStore(path) or configure(path)."
        )
    return path


def _refuse_relative(path: Path | str) -> Path:
    """Refuse a cwd-relative store path, whichever route arrives at it (#3734).

    ``Path("x/y.sqlite")`` resolves against the process cwd, and `_open()` mkdirs the
    parent and lets `sqlite3.connect` create the file, so a relative argument never
    fails: it lays an empty schema-only store in whatever directory the caller ran
    from, which then answers `0` for every count and `None` for every `resolve()` —
    a clean-looking non-answer. On 2026-11-03 an alias check passed
    `app.paths.KG_DB_RELATIVE` (`_pipeline/vault-derived/kg.sqlite`) with the cwd in
    the code tree and left an 81,920-byte store at
    ``<the code tree>/_pipeline/vault-derived/kg.sqlite``, beside a repo that reports
    itself clean because ``/_pipeline/`` is gitignored (``.gitignore:34``) — so
    nothing watched the directory it had just created.

    `_refuse_stray_create` cannot cover this, and must not be stretched to. Its rule
    is "inside the data root, a new store belongs beside the declared one", and it
    returns every path OUTSIDE the root untouched — `tests/test_kg_store.py`'s
    ``test_an_existing_file_and_a_path_outside_the_data_root_are_untouched`` pins
    exactly that, and the tmp scratch there depends on it. The code tree is not under
    the data root, so a cwd-resolved relative path walks straight past the root rule.
    This check is about RELATIVENESS and nothing else: it passes every absolute path
    through, in any tree.

    Resolving the argument against `DATA_ROOT` instead of refusing was the other
    option, and it is the wrong one: in a self-modification worktree `DATA_ROOT` is
    ``<tree>/.lloyd-data`` (`app.data_root.data_root_for_tree`), so a typo would lay
    the store inside the round's worktree — the same silent-empty-store class, a new
    location, still no error. A relative path has no correct resolution to find; the
    caller has to name the file.
    """
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    # What sqlite would really open: the argument joined onto the cwd, normalised,
    # with no symlink chasing — the caller's own path, shown back unedited.
    target = Path(os.path.abspath(candidate))
    raise StoreUnavailable(
        f"refusing to open the knowledge-graph store at the cwd-relative path "
        f"{str(path)!r}: that resolves to {target} against the current directory "
        f"({Path.cwd()}), and an absent file there would be created and read from as "
        f"if it were the store — every count answering 0. The live store is "
        f"{Path(VAULT_KG_DB).resolve()}: read it with app.kg_store.store(), or pass "
        f"that absolute path. `app.paths` exports both the absolute `VAULT_KG_DB` and "
        f"the relative `KG_DB_RELATIVE`; only the absolute one opens a store."
    )


def _refuse_stray_create(path: Path) -> Path:
    """Refuse to provision a new database inside the data root away from the store.

    `KGStore(path)` creates an absent file and fills it with the schema, so a
    probe that guesses the store's path wrong does not fail — it lays a valid,
    empty knowledge graph and reads `0` from it. On 2026-10-26 a worker's Bash
    heredoc ran `KGStore('<data root>/kg.sqlite')`; the 81,920-byte copy it left
    at the top of the root answered every count with 0 beside the populated
    `_pipeline/vault-derived/kg.sqlite` for three days, until the guardian's
    shadow check (#3481) alerted on it hourly.

    Inside the data root a new KG database belongs beside the declared store —
    the directory `VAULT_KG_DB_DEFAULT` sits in, where `kg_rebuild.py` builds
    `kg-rebuild.sqlite` too — or at `VAULT_KG_DB` itself. Anywhere else under the
    root is refused unless the caller says `create=True`. An existing file, and
    every path outside the data root (tests' `tmp_path`, scratch rebuilds), is
    untouched by this rule.
    """
    if path.exists():
        return path
    try:
        target = path.resolve()
        root = Path(DATA_ROOT).resolve()
    except OSError:
        return path
    if not target.is_relative_to(root):
        return path
    allowed_dir = Path(VAULT_KG_DB_DEFAULT).resolve().parent
    if target.parent == allowed_dir or target == Path(VAULT_KG_DB).resolve():
        return path
    raise StoreUnavailable(
        f"no knowledge-graph database at {target}, and refusing to create one there: "
        f"inside the data root a new store belongs in {allowed_dir}. The live store "
        f"is {Path(VAULT_KG_DB).resolve()} — open it with app.kg_store.store(). Pass "
        "create=True only to provision a new database at this path on purpose."
    )


def store() -> KGStore:
    """The process-wide store for `app.paths.VAULT_KG_DB` (or whatever
    `configure()` pointed it at). Opened lazily on first use.

    Raises `StoreUnavailable` naming the resolved path when no database is
    there (#1236) — a reader never gets `0 rows` out of an absent file.
    """
    global _default
    with _default_lock:
        if _default is None or _default.path != _default_path:
            _require_database(_default_path)
            if _default is not None:
                _default.close()
            _default = KGStore(_default_path)
        return _default


def configure(path: Path | str) -> KGStore:
    """Point the process default at `path` (tests, rebuilds). Returns it.

    This is a *provisioning* route: unlike `store()` it creates an absent
    database, which is what `tests/` and the rebuild scripts depend on. It is a
    provisioning route, not a licence for a relative path: it passes `create=True`,
    which bypasses `_refuse_stray_create`, so `_refuse_relative` is what stops
    `configure(app.paths.KG_DB_RELATIVE)` laying a store in the cwd (#3734) — and it
    runs before the globals are assigned, because a refusal that came after would
    leave `_default_path` pointing at a path no later `store()` will open.
    """
    global _default_path, _default
    target = _refuse_relative(path)
    with _default_lock:
        _default_path = target
        if _default is not None:
            _default.close()
        _default = KGStore(_default_path, create=True)
        return _default


def reset() -> None:
    """Close the default store and forget it (next `store()` reopens)."""
    global _default
    with _default_lock:
        if _default is not None:
            _default.close()
            _default = None


def read_only_registry(path: Path | str | None = None) -> tuple[list[str], set[str]]:
    """Entity names and lowercased alias surfaces, read through a `?mode=ro` handle.

    For a probe that must not be able to write: `KGStore()` runs `_init_schema()`
    (a write transaction) and sets `journal_mode=WAL` on every open, so even a
    dry-run through `store()` holds a writable handle on the live file. This one
    cannot — `uri=True` plus `mode=ro` refuses every write at the sqlite layer — and
    an absent path raises `StoreUnavailable` rather than answering an empty registry.
    It returns what `_Entities.all()` and `_Aliases.all_lower()` would (the alias
    half without the entity self-identities). The caller is
    `scripts/memory/regenerate_aliases.py --gold-check` (#4034).
    """
    target = _require_database(Path(path) if path is not None else _default_path)
    try:
        con = sqlite3.connect(f"file:{target.resolve()}?mode=ro", uri=True, timeout=30.0)
        try:
            names = [r[0] for r in con.execute("SELECT name FROM entities ORDER BY name")]
            aliases = {r[0] for r in con.execute("SELECT surface_lc FROM aliases")}
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise StoreUnavailable(f"cannot read {target} read-only: {exc}") from exc
    return names, aliases


# Why `_Edges.active(either=...)` spells its filter `+expired_at IS NULL` (#4033).
# With no `sqlite_stat1` the planner served `expired_at IS NULL AND (source=? OR
# target=?)` from `edges_expired` — a walk over every active row (66k on the live
# store, 26-35 ms per call). The unary `+` takes that index out of the running, so
# the OR is answered as a MULTI-INDEX OR over `edges_source` and `edges_target`
# (0.11 ms). Same rows: `+x IS NULL` is `x IS NULL` with no index use. Kept at the
# file's end so no line above moves (docs cite this file by line).


# ── one attribution definition, two readers (#5281) ───────────────────────────

#: A fact row is ATTRIBUTED when it names the document it came from
#: (`source_doc`) OR carries the id of the session that wrote it (`session_id`,
#: #1709). Either handle answers "what said so" well enough to find the
#: originating transcript and re-point or revert the claim, which is the
#: property both readers below are actually protecting.
#:
#: Before this they asked the question two different ways. `kg_rebuild`'s
#: `provenance_pct` gate demanded `created_at IS NOT NULL AND source_doc IS NOT
#: NULL` at 100, while `agent_mcp/facts.py` writes a `STATED` fact with no
#: document by design (a chat turn has none) and stamps the session instead — so
#: the standing writer route minted exactly the rows its own promotion gate
#: would refuse, and the live `facts/Bash/Bash-tool-contract.md` rows
#: (tool-001..tool-004, session `20261211_010039_autonomy_a13c`) sit in that
#: gap. `kg_hygiene.provenance_coverage` rounded the same hole to
#: `source_doc_pct 100.0`, so the health report printed a clean cell over it.
#:
#: One SQL definition, read by the health instrument AND the rebuild gate. It
#: lives here, below every other statement in this module, because prose and
#: tests cite this file by line number — the two self-loop guards at 745 and 893
#: must not move.
ATTRIBUTED_SQL = "(source_doc IS NOT NULL OR COALESCE(TRIM(session_id), '') <> '')"

#: Rows with neither handle: no document, and no writer session either. This is
#: the population the rebuild gate exists to catch.
UNATTRIBUTED_SQL = f"(source_doc IS NULL AND NOT {ATTRIBUTED_SQL})"


def attribution_counts(st: "KGStore") -> dict[str, int]:
    """How many fact rows carry a handle, and how many carry none.

    Integers, deliberately. At 247,718 rows a 4-row hole is 0.0016%, which
    `round(..., 2)` publishes as `100.0` — a percentage can never be the surface
    this gap shows up on, so both readers get these four numbers instead of
    recomputing a share their own way.

    The one caller pair is `scripts/memory/kg_hygiene.provenance_coverage` (the
    printed Provenance row) and `scripts/memory/kg_rebuild.provenance_check`
    (the rebuild gate's `provenance_pct`), which is the point: the number a
    human reads and the number that stops a swap are the same query.
    """
    row = st._query(
        "SELECT COUNT(*) AS facts, "
        "SUM(CASE WHEN source_doc IS NULL THEN 1 ELSE 0 END) AS source_doc_null, "
        f"SUM(CASE WHEN {ATTRIBUTED_SQL} THEN 1 ELSE 0 END) AS attributed, "
        f"SUM(CASE WHEN {UNATTRIBUTED_SQL} THEN 1 ELSE 0 END) AS unattributed_null "
        "FROM facts_idx")[0]
    return {"facts": int(row["facts"] or 0),
            "attributed": int(row["attributed"] or 0),
            "source_doc_null": int(row["source_doc_null"] or 0),
            "unattributed_null": int(row["unattributed_null"] or 0)}
