#!/usr/bin/env python3
"""How many edits does one Lloyd iteration actually carry, and what does each cost?

Backlog #4973. The question came from a talk (AI Engineer, "I deleted 90% of my
harness", Philipp Schmid, 2026-12-07) whose transferable claim is about
**mutation granularity**: a model handed dedicated file tools issues its reads in
parallel and then its edits one per turn, while a model handed only Bash applies
the same change in one script. His cost column: ~10 turns vs ~2, ~10x the tokens
for an identical end state.

This recorder prices the same shape on Lloyd's own turns. It is read-only and it
settles nothing on its own: it counts, and the decision it feeds lives in
`architecture/editing-safeguards.md`.

## The unit

One **mutating iteration** = one assistant message that issues at least one
`Edit`/`Write`, keyed by `(turn_id, stats.iteration)`. The pair matters. A
session JSON holds many assistant messages under one `turn_id`, and `stats`
rides the message, not the document, so `turn_id` alone would collapse an entire
autonomy run into a single "turn" and report a singleton share of about zero for
a model that edited forty times. `iteration` alone would collide two turns of
one chat. Together they are the unit the harness itself charges for: one
iteration is one round trip, and one round trip re-sends the whole message leg —
the #4924 ledger measures that amplification at mean 26.35x, p95 92.0.

## What it reports

- `edits_per_iteration` — the histogram, so the shape is visible and not just a mean.
- `singleton_share` — the share of mutating iterations carrying exactly one Edit/Write.
- `mean_iterations_per_edited_file` — iterations per distinct `(session, file)`.
  A file that takes 3.3 iterations to finish is 3.3 message legs re-sent.
- `re_edit_share` — mutating iterations editing a file that iteration already touched earlier in the same session.
- `priced_observation` — the bytes one edit's own result adds to every later
  re-send, multiplied by the amplification the #4924 row reports. Read from that
  row, never re-derived here.

## Streaming

One session document is held at a time: each file is opened and `json.load`'d
into memory on its own and dropped before the next, and the store's filenames are
walked with `os.scandir` rather than read into a list — no `read_text()` over a
directory, which is the failure mode this recorder was told to avoid (`sessions/`
is ~9k files and the retained store is far past the 1 MiB witness ceiling). A
document over `--max-file-bytes` is **skipped and counted**, not slurped, so the
peak is bounded by a flag and not by luck.

Usage:

    .venvs/lloyd/bin/python -m scripts.context_cost.edit_granularity \
        [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--json OUT.json]

The output names its own window, its sample size and the store it read, so a
figure quoted later can be re-derived or refuted.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

# The names that mutate a tracked file. `Bash` is deliberately NOT here: a
# `sed -i` mutates the file and this recorder would not see it, which is exactly
# the point architecture/editing-safeguards.md makes about the scripted path —
# counting it as an edit would hide the very granularity difference being priced.
MUTATING_TOOLS = frozenset({"Edit", "Write"})

# A session file whose name contains one of these is not a session transcript:
# `.microcompact-reduced.json` is a sidecar of cleared call ids ({"schema": 1,
# "reduced_call_ids": [...]}, no messages at all) and `.tool-results/` holds
# spilled tool outputs. Both are excluded by name, checked before opening.
SIDECAR_MARKERS = (".microcompact-reduced.", ".tool-results")

# The shipped default. The largest session on this box at the time of writing is
# 2.4 MB, so this skips nothing today and bounds the peak if it ever stops being
# true — a recorder that OOMs on a runaway transcript is worse than one that
# reports a smaller sample.
DEFAULT_MAX_FILE_BYTES = 64 * 1024 * 1024

# Where #4924's recorder appends its rows. The amplification multiplier is READ
# from here and never recomputed: two independent measurements of the same
# quantity would disagree eventually and nothing would say which is stale.
TOKEN_LEDGER_RELPATH = Path("_pipeline/context-cost/token-ledger.jsonl")
RESEND_AMPLIFICATION_KEY = "resend_amplification"


def _iter_session_paths(store: Path, since: date | None, until: date | None):
    """Session JSON paths in the window, one yielded at a time, never a list.

    The date is taken from the filename prefix (`20261128_142042_autocode_29f2`),
    which is how the store is ordered and costs no `stat`. A name that does not
    parse as a date sorts outside every window and is reported under
    `skipped_undated` rather than silently included.
    """
    with os.scandir(store) as it:
        for entry in sorted(it, key=lambda e: e.name):
            if not entry.name.endswith(".json") or entry.is_dir():
                continue
            if any(m in entry.name for m in SIDECAR_MARKERS):
                continue
            if since is not None or until is not None:
                try:
                    day = datetime.strptime(entry.name[:8], "%Y%m%d").date()
                except ValueError:
                    # A name with no date cannot be placed in a window, so it is
                    # reported as skipped rather than quietly joining the sample.
                    yield False, entry.path
                    continue
                if since is not None and day < since:
                    continue
                if until is not None and day > until:
                    continue
            yield True, entry.path


def _tool_call_name(call) -> tuple[str, str]:
    """`(name, file_path)` for one tool call, across both argument spellings.

    An OpenAI-shape call carries `{"function": {"name", "arguments"}}` where
    `arguments` is a JSON string; the harness's own shape carries `name` and
    `arguments` as a dict. Both appear in the retained transcripts, and a
    recorder that read only one would report a sample that is silently the
    subset from one era.
    """
    if not isinstance(call, dict):
        return "", ""
    fn = call.get("function") if isinstance(call.get("function"), dict) else None
    name = str(call.get("name") or (fn or {}).get("name") or "")
    args = call.get("arguments")
    if args is None and fn is not None:
        args = fn.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, TypeError):
            return name, ""
    if not isinstance(args, dict):
        return name, ""
    return name, str(args.get("file_path") or "")


def _result_text(msg: dict) -> str:
    """The text a tool result carries, flattened across content-block shapes."""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(str(block.get("text") or ""))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return "" if content is None else str(content)


def measure_store(store: Path, *, since: date | None = None,
                  until: date | None = None,
                  max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
                  resend_amplification: float | None = None) -> dict:
    """The granularity census over `store`. Read-only; nothing is written here."""
    if not store.is_dir():
        raise SystemExit(f"session store not found: {store}")

    hist: dict[int, int] = {}
    mutating_iterations = 0
    singletons = 0
    edited_files: dict[tuple[str, str], int] = {}
    re_edits = 0
    edit_result_bytes: list[int] = []
    with_diagnostics = 0
    sessions_seen: set[str] = set()
    sources: set[str] = set()
    oversized = 0
    undated = 0
    unreadable = 0
    files_read = 0

    for dated, path in _iter_session_paths(store, since, until):
        if not dated:
            undated += 1
            continue
        try:
            if os.path.getsize(path) > max_file_bytes:
                oversized += 1
                continue
            # One document at a time, opened as a handle: `json.load` on a file
            # object lets the decoder consume it incrementally instead of
            # materialising the whole text beside the object it builds.
            with open(path, encoding="utf-8", errors="replace") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            unreadable += 1
            continue
        files_read += 1

        messages = doc.get("messages")
        if not isinstance(messages, list) or not messages:
            continue
        session_id = str(doc.get("session_id") or Path(path).stem)
        sessions_seen.add(session_id)
        sources.add(str(doc.get("source") or ""))

        # `tool_call_id` -> the file that call named, so a result's bytes can be
        # attributed to an Edit rather than to whatever tool answered last.
        edit_calls: dict[str, str] = {}
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            for call in msg.get("tool_calls") or []:
                name, file_path = _tool_call_name(call)
                if name in MUTATING_TOOLS and file_path:
                    cid = str(call.get("id") or "")
                    if cid:
                        edit_calls[cid] = file_path

        # Group first, count second. Parallel dispatch means one iteration can
        # arrive as several assistant messages sharing one
        # `(turn_id, stats.iteration)`; counting messages instead of that key
        # would score a genuinely batched five-edit iteration as five singletons
        # and report the exact opposite of the truth — which is the one thing
        # this recorder exists to distinguish. `iteration` is the harness's own
        # counter and is present on every assistant message that issued a call in
        # this era; where it is absent the pair still separates distinct
        # messages, so the unit degrades to one per message rather than
        # collapsing a whole run into one row.
        groups: dict[tuple, list[str]] = {}
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            calls = msg.get("tool_calls") or []
            if not calls:
                continue
            stats = msg.get("stats") if isinstance(msg.get("stats"), dict) else {}
            key = (str(msg.get("turn_id") or ""), stats.get("iteration"))
            for name, file_path in (_tool_call_name(c) for c in calls):
                if name in MUTATING_TOOLS:
                    groups.setdefault(key, []).append(file_path)

        # Ordered by first appearance, so `re_edit_share` counts an edit against
        # a file the same session touched *earlier*, not one it touches later.
        for _key, files in groups.items():
            mutating_iterations += 1
            n = len(files)
            hist[n] = hist.get(n, 0) + 1
            if n == 1:
                singletons += 1
            for file_path in files:
                ident = (session_id, file_path)
                if ident in edited_files:
                    re_edits += 1
                edited_files[ident] = edited_files.get(ident, 0) + 1

        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "tool":
                continue
            cid = str(msg.get("tool_call_id") or "")
            if cid in edit_calls:
                text = _result_text(msg)
                edit_result_bytes.append(len(text.encode("utf-8")))
                # The majority of Edit results are empty of diagnostics, because
                # `_edit_diagnostics.python_block` returns '' when the pyflakes
                # delta is empty. The mean size is therefore a mean over a
                # population that is mostly the bare confirmation sentence, and
                # saying so needs this count rather than an assumption.
                if "<diagnostics" in text:
                    with_diagnostics += 1

    total_edits = sum(k * v for k, v in hist.items())
    mean_result = (sum(edit_result_bytes) / len(edit_result_bytes)) if edit_result_bytes else 0.0
    priced = {
        "edit_result_bytes_mean": round(mean_result, 1),
        "edit_results_observed": len(edit_result_bytes),
        "resend_amplification": resend_amplification,
        # One edit's observation, priced the way the #4924 row prices a digest:
        # bytes -> tokens at ~4 B/token, times the mean number of times a
        # message is re-sent. Rough by construction; it is a magnitude, not a bill.
        "re_sent_tokens_per_observation": (
            round(mean_result / 4.0 * resend_amplification, 1)
            if resend_amplification else None),
        # The mean above is a mean over a population that is mostly the bare
        # `Edited <path> (1 replacement)` sentence: a result carries a
        # `<diagnostics>` block only when the pyflakes delta is non-empty. Without
        # this share a reader would price the block into every edit and over-state
        # the cost of the thing the batch is meant to save.
        "results_with_diagnostics": with_diagnostics,
        "results_with_diagnostics_share": (
            round(with_diagnostics / len(edit_result_bytes), 4) if edit_result_bytes else None),
    }

    return {
        "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "store": str(store),
        "window": {"since": since.isoformat() if since else None,
                   "until": until.isoformat() if until else None},
        "sample": {
            "session_files_read": files_read,
            "sessions_with_messages": len(sessions_seen),
            "sources": sorted(s for s in sources if s),
            "source_count": len([s for s in sources if s]),
            "skipped_oversized": oversized,
            "skipped_undated": undated,
            "skipped_unreadable": unreadable,
        },
        "mutating_iterations": mutating_iterations,
        "mutating_calls": total_edits,
        "mutating_sessions": len({s for (s, _f) in edited_files}),
        "edits_per_iteration": {str(k): hist[k] for k in sorted(hist)},
        # The histogram's `1` key is this number; it is also named directly
        # because it is the count the architecture page quotes, and a figure that
        # is only reachable through a dict key is one re-formatting away from
        # being unreachable.
        "singleton_iterations": singletons,
        "singleton_share": (round(singletons / mutating_iterations, 4)
                            if mutating_iterations else None),
        "mean_iterations_per_edited_file": (
            round(mutating_iterations / len(edited_files), 4) if edited_files else None),
        "distinct_edited_files": len(edited_files),
        "re_edit_share": (round(re_edits / total_edits, 4) if total_edits else None),
        "priced_observation": priced,
    }


def _read_resend_amplification(data_root: Path) -> float | None:
    """The mean the #4924 row already reports, from the newest row that has it."""
    path = data_root / TOKEN_LEDGER_RELPATH
    if not path.is_file():
        return None
    value = None
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            block = row.get(RESEND_AMPLIFICATION_KEY)
            if isinstance(block, dict) and isinstance(block.get("mean"), (int, float)):
                value = float(block["mean"])
            elif isinstance(block, (int, float)):
                value = float(block)
    return value


def main(argv: list[str] | None = None) -> int:
    from app.paths import DATA_ROOT

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=str(DATA_ROOT / "sessions"),
                    help="session store directory (default: the live one)")
    ap.add_argument("--data-root", default=str(DATA_ROOT),
                    help="where the #4924 token ledger lives, for the multiplier")
    ap.add_argument("--since", help="YYYY-MM-DD, inclusive, on the session filename")
    ap.add_argument("--until", help="YYYY-MM-DD, inclusive, on the session filename")
    ap.add_argument("--max-file-bytes", type=int, default=DEFAULT_MAX_FILE_BYTES)
    ap.add_argument("--no-amplification", action="store_true",
                    help="skip the token-ledger multiplier (fixture runs)")
    ap.add_argument("--json", dest="json_out", help="write the row here")
    args = ap.parse_args(argv)

    since = date.fromisoformat(args.since) if args.since else None
    until = date.fromisoformat(args.until) if args.until else None
    amp = None if args.no_amplification else _read_resend_amplification(Path(args.data_root))

    row = measure_store(Path(args.root), since=since, until=until,
                        max_file_bytes=args.max_file_bytes,
                        resend_amplification=amp)

    if args.json_out:
        dest = Path(args.json_out)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    print(json.dumps(row, indent=2, sort_keys=True))
    print(f"\nsingleton share {row['singleton_share']} over "
          f"{row['mutating_iterations']} mutating iteration(s) in "
          f"{row['sample']['sessions_with_messages']} session(s) from "
          f"{row['sample']['source_count']} source(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
