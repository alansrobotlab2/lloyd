"""#4969: one provenance record per worker production, cut offline from records that exist.

A worker run already stores three of the four facts a lineage needs and none of
the relationship between them. ``runs.artifact_path`` says what it produced.
``meta_json.session_ids`` names the transcript that holds its prompt and every
tool call it made. ``usage.db`` prices it. What is nowhere queryable is the
*comparison*: which earlier artifacts a run had in front of it, and which of
those its own output went on to name. The gap between those two sets is the
grounding signal - a run that read seven notes and cited none, or cited one it
never read, is the shape Lloyd's own corrections keep describing in prose ("a
landed-state sentence rots and the run that inherits it cites it instead of
re-reading the tree"), and no store can ask it today.

This module asks it, and only asks it. It reads a ``runs`` row, the transcript
its ``meta_json`` names, and the token row in ``usage.db``, and emits one JSONL
record per production with ``produced_ref``, ``parent_refs`` and ``cited_refs``
as three separate fields. ``parent_refs`` is what the prompt and the run's *read*
tool calls named; ``cited_refs`` is what its own output named. They are computed
independently and never unioned: a ref in one set and not the other is the
finding, and merging them would delete it.

NOT WIRED TO ANYTHING - that is the safety argument, not an apology. No gate,
promotion, dispatch decision or memory-write path imports this module; the only
caller is ``python -m app.run_provenance`` and the tests. Every published row
carries ``"gated_on": null``, which is the field a later reader checks to
confirm nothing acted on the measurement. The paper this came from is explicit
that pathology detectors are thermometers, not treatments, and #588 was closed
on exactly the failure mode of a provenance lookup that starts deciding at
dispatch.

Output lands under ``paths.RUN_PROVENANCE_DIR`` - inside ``~/lloyd-data/_pipeline/``,
never inside the code tree - because a worktree's copy of it must die with the
worktree (the 2026-09-22 rule recorded in ``app/paths.py``).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from app import paths

#: A ``runs.artifact_path`` that is this exact string is the run *declaring* it
#: produced nothing (``board-steward`` writes it: 322 of its runs in the 30 days
#: before this module was written). It is not the same fact as an empty or absent
#: ``artifact_path``, which means the source never wrote the field at all
#: (``autotriage`` 4,022, ``automod-review`` 959, ``youtube-digest`` 21), and the
#: two must not collapse into one published value or a share cannot say which
#: silence it is describing.
PRODUCED_NONE = "__none__"

#: The three published ``produced_ref_state`` values, one per input state.
STATE_NAMED = "named"                    # a path or ref, taken verbatim
STATE_DECLARED_NONE = "declared_none"    # the literal "__none__"
STATE_UNSTATED = "unstated"              # empty string or NULL

#: ``parent_refs_state``. A missing transcript is a measured silence, not a
#: reason to drop the row: dropping it would move the denominator, and a share
#: whose denominator moved is not comparable to the next window's.
PARENTS_EXTRACTED = "extracted"
PARENTS_TRANSCRIPT_MISSING = "transcript_missing"
PARENTS_TRANSCRIPT_UNREADABLE = "transcript_unreadable"

#: The single marker clause 3 asks an absent-transcript row to carry. One key,
#: one string value, so a reader can filter on it without knowing why.
PARENTS_UNSAID = "parent_refs_unsaid"
UNSAID_TRANSCRIPT_MISSING = "transcript not on disk: parents neither seen nor absent"
UNSAID_TRANSCRIPT_UNREADABLE = "transcript unparseable: parents neither seen nor absent"

#: Every row says what, if anything, acted on it. Nothing does.
GATED_ON = None

# --- reference grammar -----------------------------------------------------
#
# A ref is an anchor-relative canonical string, so the same note spelled as an
# absolute path in an artifact_path and as `~/obsidian/...` in prose resolves to
# one key. Four anchors, chosen because those are the four ways the fleet names
# an artifact to each other; anything else a run read stays out of both sets
# rather than becoming a ref whose identity cannot be compared across runs.
_BACKLOG_RE = re.compile(r"\bbacklog\s*#\s*(\d{1,7})\b", re.IGNORECASE)
_ROUND_RE = re.compile(r"\bround[:/]\s*(SM_\d{8}_\d{6})\b|\b(SM_\d{8}_\d{6})\b")
_REF_TAIL = r"([A-Za-z0-9._\-]+(?:/[A-Za-z0-9._\-]+)*\.(?:md|json|jsonl|canvas|csv|txt|sqlite))"
_VAULT_RE = re.compile(r"\bobsidian/" + _REF_TAIL)
_PIPELINE_RE = re.compile(r"\b_pipeline/" + _REF_TAIL)

#: A tool call counts as a *read* when its name starts with one of these. The
#: parent set is what the run looked at, so writes, sends and dispatches are
#: excluded by construction: a run that wrote a note did not thereby consume it.
_READ_TOOL_PREFIXES = ("read", "grep", "glob", "vault_", "session_read", "session_recall",
                       "fact_get", "fact_relationships", "graph_", "list", "search", "lookup")


def read_tools_only(name: str) -> bool:
    """True when a tool call of this name is a read and so can name a parent."""
    lowered = (name or "").strip().lower()
    return any(lowered.startswith(prefix) for prefix in _READ_TOOL_PREFIXES)


def canonical_refs(text: str) -> list[str]:
    """Anchor-relative refs named by ``text``, de-duplicated and sorted.

    Sorted, not in first-seen order, so two runs that read the same set publish
    the same bytes and a diff between two windows is a real change rather than a
    reordering.
    """
    if not text:
        return []
    found: set[str] = set()
    for match in _BACKLOG_RE.finditer(text):
        found.add(f"backlog#{int(match.group(1))}")
    for match in _ROUND_RE.finditer(text):
        found.add(f"round:{match.group(1) or match.group(2)}")
    for match in _VAULT_RE.finditer(text):
        found.add(f"vault:{match.group(1)}")
    for match in _PIPELINE_RE.finditer(text):
        found.add(f"pipeline:{match.group(1)}")
    return sorted(found)


def produced_ref(artifact_path: Any) -> dict[str, Any]:
    """Split ``runs.artifact_path`` into its verbatim value and which state it is.

    Three inputs, three distinguishable published values: a named reference
    publishes itself verbatim, the literal ``__none__`` publishes the literal
    ``__none__``, and an empty or absent value publishes ``null``. The
    ``produced_ref_state`` beside it names which silence was which, and
    ``produced_ref_canonical`` is the join key for the detector - verbatim is
    what clause 2 asks for, canonical is what a cross-run match needs, and the
    two live in different fields so neither has to degrade the other.
    """
    raw = artifact_path if isinstance(artifact_path, str) else None
    if raw is None or raw.strip() == "":
        return {"produced_ref": None, "produced_ref_state": STATE_UNSTATED,
                "produced_ref_canonical": None}
    if raw.strip() == PRODUCED_NONE:
        return {"produced_ref": PRODUCED_NONE, "produced_ref_state": STATE_DECLARED_NONE,
                "produced_ref_canonical": None}
    named = raw.strip()
    canonical = canonical_refs(named)
    return {"produced_ref": named, "produced_ref_state": STATE_NAMED,
            "produced_ref_canonical": (canonical[0] if len(canonical) == 1
                                       else (canonical or None))}


def _text_of(content: Any) -> str:
    """Plain text out of a message ``content``, which is a str or a block list."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def _tool_calls(messages: Iterable[Mapping[str, Any]]) -> Iterator[tuple[str, str]]:
    """Yield ``(tool_name, arguments_json)`` for every recorded tool call."""
    for message in messages:
        for call in (message.get("tool_calls") or []):
            if not isinstance(call, Mapping):
                continue
            function = call.get("function") or {}
            name = str(function.get("name") or call.get("name") or "")
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments or {}, ensure_ascii=False)
            yield name, arguments


def prompt_text(transcript: Mapping[str, Any]) -> str:
    """What the run was handed: its user messages only.

    User messages and nothing else - a run's own assistant text is output, and
    counting it as input would let a run parent itself.
    """
    return "\n".join(_text_of(m.get("content")) for m in transcript.get("messages") or []
                     if m.get("role") == "user")


def read_call_text(transcript: Mapping[str, Any]) -> str:
    """The arguments of every *read* tool call the run made, joined."""
    return "\n".join(arguments for name, arguments in
                         _tool_calls(transcript.get("messages") or [])
                     if read_tools_only(name))


def output_text(transcript: Mapping[str, Any], summary: str = "") -> str:
    """What the run said back: its final assistant text plus the ``runs.summary``.

    The final message and not every one, because the intermediate assistant text
    in this harness is largely narration around tool calls, and a ref merely
    *mentioned* while looking for a file is not the run putting that ref forward
    as what it made. ``summary`` is the fleet's own published one-line outcome,
    which is where ``backlog#4967`` and ``b6aa6459``-class references actually
    live for a run that filed rather than wrote.
    """
    messages = transcript.get("messages") or []
    final = ""
    for message in reversed(messages):
        if message.get("role") == "assistant" and _text_of(message.get("content")).strip():
            final = _text_of(message.get("content"))
            break
    return "\n".join(part for part in (final, summary or "") if part)


def transcript_path(session_id: str, sessions_dir: Path | None = None) -> Path:
    return (Path(sessions_dir) if sessions_dir else paths.SESSIONS_DIR) / f"{session_id}.json"


def session_ids_from_meta(meta_json: Any) -> list[str]:
    """Session ids a ``runs`` row points at, from either key it actually uses.

    Two sources spell it ``session_ids`` (a list) and two spell it
    ``session_id`` (a bare string); a worker that reads only the list form
    silently loses every ``youtube-digest`` run, which is the one source kind
    this item starts with.
    """
    meta = _meta(meta_json)
    ids: list[str] = []
    listed = meta.get("session_ids")
    if isinstance(listed, list):
        ids.extend(str(s) for s in listed if s)
    single = meta.get("session_id")
    if isinstance(single, str) and single and single not in ids:
        ids.append(single)
    return ids


def _meta(meta_json: Any) -> Mapping[str, Any]:
    if isinstance(meta_json, Mapping):
        return meta_json
    if not meta_json:
        return {}
    try:
        loaded = json.loads(meta_json)
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, Mapping) else {}


def _open_ro(path: Path) -> sqlite3.Connection:
    """A read-only handle, by URI, so no code path in this module can write.

    Every database this instrument touches is somebody else's store - the live
    ``workers.db`` is the job queue and ``usage.db`` is the accounting row behind
    the cost reports - and an instrument that measures the fleet must not be able
    to damage it. Read-write by accident is the failure mode #4263's audit and the
    one-owner rule on the fact store both exist to prevent, which is why the
    literal name of that store appears nowhere in this module: the test that
    greps for it is only a check if the grep has one possible answer.
    """
    return sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)


def token_totals(session_ids: Iterable[str], usage_db: Path | None = None) -> dict[str, Any]:
    """Sum ``usage.db`usage` for these sessions; 0 when the store or row is absent.

    Token counts are the price of record and they are populated. ``cost_usd`` is
    not: as measured on 2026-12-07 every one of the 31,380 rows in ``usage.db``
    carries ``cost_usd = 0`` (``sqlite3 'file:~/lloyd-data/usage.db?mode=ro' "select
    count(*), sum(cost_usd), sum(cost_usd>0) from usage"`` -> ``31380|0.0|0``), so a
    published ``0.0`` there is an *absent* price and not a free production. That is
    why ``priced_rows`` travels with it: it counts the rows that actually carry a
    non-zero price, and it is the number that lets the report say which of the two
    silences it is publishing rather than letting the reader guess.
    """
    ids = [s for s in session_ids if s]
    out = {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "usage_rows": 0,
           "priced_rows": 0}
    if not ids:
        return out
    db = Path(usage_db) if usage_db else paths.USAGE_DB
    if not db.is_file():
        return out
    conn = _open_ro(db)
    try:
        marks = ",".join("?" * len(ids))
        row = conn.execute(
            "SELECT COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), "
            "COALESCE(SUM(cost_usd),0.0), COUNT(*), "
            "COALESCE(SUM(CASE WHEN cost_usd > 0 THEN 1 ELSE 0 END), 0) FROM usage "
            f"WHERE session_id IN ({marks})", ids).fetchone()
        out.update(tokens_in=int(row[0] or 0), tokens_out=int(row[1] or 0),
                   cost_usd=float(row[2] or 0.0), usage_rows=int(row[3] or 0),
                   priced_rows=int(row[4] or 0))
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return out


def artifact_fingerprints(produced_ref_value: Any) -> dict[str, Any]:
    """``(sha256 of the bytes, sha256 of the normalized text)`` of what was produced.

    ``None`` pair for anything that is not a readable file - ``backlog#4967`` is a
    backlog item, not bytes - which is what keeps Arm A honest about its own
    denominator: the detector can only compare productions it can actually read,
    and a share computed over a silent mix of readable and unreadable productions
    would be a number about nothing.
    """
    out = {"artifact_bytes": None, "artifact_sha256": None, "artifact_norm_sha256": None}
    if not isinstance(produced_ref_value, str) or produced_ref_value in ("", PRODUCED_NONE):
        return out
    candidate = Path(produced_ref_value).expanduser()
    if not candidate.is_absolute():
        candidate = (paths.VAULT_ROOT / produced_ref_value)
    if not candidate.is_file():
        return out
    try:
        raw = candidate.read_bytes()
    except OSError:
        return out
    out["artifact_bytes"] = len(raw)
    out["artifact_sha256"] = hashlib.sha256(raw).hexdigest()
    out["artifact_norm_sha256"] = hashlib.sha256(
        normalize_text(raw.decode("utf-8", "replace")).encode("utf-8")).hexdigest()
    return out


def normalize_text(text: str) -> str:
    """NFKC, casefolded, every whitespace run to one space, trimmed.

    Arm A's second stage and it is deliberately shallow: it catches a re-run that
    reflowed the same bytes, and it is *expected* to miss a rename-and-reword,
    which is the disguised regime the judge arm exists for. Deep similarity here
    would be the cosine mistake this item's own source measured at 0.54.
    """
    folded = unicodedata.normalize("NFKC", text or "").casefold()
    return re.sub(r"\s+", " ", folded).strip()


def extract_record(run: Mapping[str, Any], *,
                   sessions_dir: Path | None = None,
                   usage_db: Path | None = None,
                   transcripts: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """One provenance record for one ``runs`` row.

    ``transcripts`` is an optional ``session_id -> parsed json | None`` map so a
    batch reads each file once; a value of ``None`` means "on disk, unparseable".
    """
    ids = session_ids_from_meta(run.get("meta_json"))
    ref = produced_ref(run.get("artifact_path"))
    summary = str(run.get("summary") or "")

    parent_refs: list[str] = []
    # `runs.summary` is the fleet's own published one-line outcome and it is the
    # only output text that survives a missing transcript - automod-review writes
    # "#4967 witness ... at b6aa6459f" there, so its 949 transcriptless runs still
    # get a cited set even though their parent set is unsaid. Parents stay empty by
    # construction: nothing about a missing transcript may be inferred into them.
    cited_refs: list[str] = canonical_refs(summary)
    parents_state = PARENTS_EXTRACTED
    unsaid: str | None = None
    if not ids:
        parents_state = PARENTS_TRANSCRIPT_MISSING
        unsaid = UNSAID_TRANSCRIPT_MISSING
    else:
        loaded = []
        for session_id in ids:
            if transcripts is not None and session_id in transcripts:
                transcript = transcripts[session_id]
            else:
                transcript = _load_transcript(session_id, sessions_dir)
            if transcript is None:
                continue
            loaded.append(transcript)
        if not loaded:
            # Nothing on disk at all is a different fact from something on disk
            # that will not parse, and only the first one is the fleet-wide shape
            # (automod-review: 949 runs, backlog-cluster: 173).
            on_disk = any(_transcript_exists(s, sessions_dir) for s in ids)
            parents_state = (PARENTS_TRANSCRIPT_UNREADABLE if on_disk
                             else PARENTS_TRANSCRIPT_MISSING)
            unsaid = (UNSAID_TRANSCRIPT_UNREADABLE if on_disk else UNSAID_TRANSCRIPT_MISSING)
        else:
            for transcript in loaded:
                parent_refs.extend(canonical_refs(prompt_text(transcript)))
                parent_refs.extend(canonical_refs(read_call_text(transcript)))
                cited_refs.extend(canonical_refs(
                    output_text(transcript, str(run.get("summary") or ""))))
            parent_refs = sorted(set(parent_refs))
            cited_refs = sorted(set(cited_refs))

    record: dict[str, Any] = {
        "run_id": run.get("run_id"),
        "source": run.get("source"),
        "kind": run.get("kind"),
        "status": run.get("status"),
        "completed_at": run.get("completed_at"),
        "session_ids": ids,
        **ref,
        "parent_refs": parent_refs,
        "parent_refs_state": parents_state,
        "cited_refs": cited_refs,
        "parents_only": [r for r in parent_refs if r not in set(cited_refs)],
        "cited_only": [r for r in cited_refs if r not in set(parent_refs)],
        **artifact_fingerprints(ref["produced_ref"]),
        **token_totals(ids, usage_db),
        # Which tree emitted this. A canary or worktree run resolves DATA_ROOT
        # inside its own checkout, where SESSIONS_DIR is empty or partial, so its
        # records are a measurement of nothing - `paths.describe_tree()` exists so
        # "zero parents" and "zero parents because this is a worktree" cannot be
        # read as the same row.
        "tree": paths.describe_tree(),
        "gated_on": GATED_ON,
    }
    if unsaid:
        record[PARENTS_UNSAID] = unsaid
    return record


def _transcript_exists(session_id: str, sessions_dir: Path | None = None) -> bool:
    return transcript_path(session_id, sessions_dir).is_file()


def _load_transcript(session_id: str,
                     sessions_dir: Path | None = None) -> Mapping[str, Any] | None:
    path = transcript_path(session_id, sessions_dir)
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, Mapping) else None


RUN_COLUMNS = ("run_id", "source", "task_id", "status", "started_at", "completed_at",
               "duration_seconds", "summary", "artifact_path", "meta_json")


def iter_runs(workers_db: Path | None = None, *, days: int = 30,
              source: str | None = None, limit: int | None = None) -> Iterator[dict[str, Any]]:
    """Successful ``runs`` rows in the last ``days``, oldest first, read-only.

    Only ``success`` rows: a failed run's ``artifact_path`` is a path it intended,
    not an artifact, and counting intentions as productions is how a redundancy
    share gets a denominator the fleet cannot audit.
    """
    db = Path(workers_db) if workers_db else paths.WORKERS_DB
    if not db.is_file():
        return
    # `completed_at` is stored ISO-8601 with a `T` and a `Z` (the fleet writes UTC,
    # per the one-clock rule), while SQLite's `datetime('now')` renders with a
    # space. A bare string comparison then ranks every live row ABOVE "now" - `T`
    # is a higher byte than a space - and a window built that way reads as a clean
    # zero rather than an error. Normalizing the separator and dropping the zone
    # suffix to 19 characters makes both sides the same shape before comparing.
    stamp_sql = "substr(replace(completed_at, 'T', ' '), 1, 19)"
    sql = (f"SELECT {', '.join(RUN_COLUMNS)} FROM runs "
           f"WHERE status = 'success' AND {stamp_sql} >= datetime('now', ?) "
           f"AND {stamp_sql} <= datetime('now')")
    params: list[Any] = [f"-{int(days)} day"]
    if source:
        sql += " AND source = ?"
        params.append(source)
    sql += " ORDER BY completed_at ASC, run_id ASC"
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    conn = _open_ro(db)
    try:
        conn.row_factory = sqlite3.Row
        for row in conn.execute(sql, params):
            yield dict(row)
    finally:
        conn.close()


def extract_records(*, workers_db: Path | None = None, days: int = 30,
                    source: str | None = None, limit: int | None = None,
                    sessions_dir: Path | None = None,
                    usage_db: Path | None = None) -> Iterator[dict[str, Any]]:
    """One record per production for every run in the window - never fewer rows.

    A row is never dropped here, because the published share's denominator has to
    be the fleet's production count and not "the productions this instrument could
    find a transcript for"; the two are reported as different columns by the
    report writer instead.
    """
    cache: dict[str, Any] = {}

    def load(session_id: str) -> Any:
        if session_id not in cache:
            cache[session_id] = _load_transcript(session_id, sessions_dir)
        return cache[session_id]

    for run in iter_runs(workers_db, days=days, source=source, limit=limit):
        ids = session_ids_from_meta(run.get("meta_json"))
        yield extract_record(run, sessions_dir=sessions_dir, usage_db=usage_db,
                             transcripts={i: load(i) for i in ids})


def stamp(now: _dt.datetime | None = None) -> str:
    return (now or _dt.datetime.now(_dt.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def write_jsonl(records: Iterable[Mapping[str, Any]], out_dir: Path | None = None, *,
                source: str = "all", as_at: str | None = None) -> Path:
    """Dated JSONL under ``RUN_PROVENANCE_DIR``; the dir is created by the writer."""
    directory = Path(out_dir) if out_dir else paths.RUN_PROVENANCE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{as_at or stamp()}.{source}.provenance.jsonl"
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--source", default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--out-dir", default=None)
    args = parser.parse_args(argv)
    path = write_jsonl(extract_records(days=args.days, source=args.source, limit=args.limit,
                                       usage_db=None),
                       Path(args.out_dir) if args.out_dir else None,
                       source=args.source or "all")
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
