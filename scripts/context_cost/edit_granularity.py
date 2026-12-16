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

## The batched arm (#5256)

`Edit` has taken an `edits: [...]` array since #4973, and the recorder was blind to
it: it appended one entry per *call* and never read `arguments.edits`, so both
keep-vs-retire rulings on that arm had to count its usage by ad-hoc scan. The
`batched_*` keys are what lets the arm be judged off a committed row:

- `batched_calls` — `Edit` calls whose `arguments.edits` is a list with at least one
  entry, at any length. `batched_definition` restates that rule inside the row.
- `batched_entries` — the hunks those calls carry. One batched call contributes all
  of its entries to `edits_per_iteration` and to `re_edit_share` — the array applies
  its hunks in order, so they are indistinguishable from separate edits at the unit
  this recorder measures — while the call tally counts it as one call.
- `batched_applied` + `batched_refused` — each batched call's outcome, read off the
  tool result matched by `tool_call_id`, the same match `priced_observation` uses.
  Outcome is a per-CALL fact, not a per-entry one: `_edit_steps`
  (`agent_mcp/builtin_fs.py`) refuses the whole call naming the failing `edits[i]`
  and applies all entries otherwise, so the two counters sum to `batched_calls`
  except for calls whose result says neither, which
  `batched_outcome_unclassified` counts, and calls with no result message at all,
  which `batched_calls_without_result` counts, rather than either side inflating.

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

# The rule `batched_calls` books, written into every row so the figure cannot be
# re-derived differently by whoever re-runs it. A call is batched when it is an
# `Edit` whose `arguments.edits` is a list holding at least one entry — at ANY
# length. That is the tool's own decision point: `_edit_steps`
# (`agent_mcp/builtin_fs.py`) routes an absent or empty array to the single-pair
# checks and refuses a non-list, so an array-shaped call is one the arm really
# served. The competing rule — only calls with 2+ entries — is a different
# population, and the gap is real traffic, not a rounding error: the committed
# post-landing row `eval/measurements/edit-granularity-2026-12-16.jsonl` carries 378
# batched calls of which 119 passed a single-entry array, so the two rules book
# shares of 0.2217 and 0.1519 for the same traffic. Whether a single-entry array
# counts as using the arm is a ruling #5256 leaves to a human, which is exactly why
# the row names the rule it booked instead of choosing one silently — and why
# `batched_calls_one_entry` exists, so the other reading is one subtraction away
# rather than another scan of a scratch store.
BATCHED_DEFINITION = (
    "an Edit call whose arguments.edits is a list with at least one entry, at any "
    "length — the shape `_edit_steps` routes through the batched arm; a 2+-entry "
    "restriction is NOT applied"
)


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


def _call_args(call) -> tuple[str, dict]:
    """`(name, arguments)` for one tool call, across both argument spellings.

    An OpenAI-shape call carries `{"function": {"name", "arguments"}}` where
    `arguments` is a JSON string; the harness's own shape carries `name` and
    `arguments` as a dict. Both appear in the retained transcripts, and a
    recorder that read only one would report a sample that is silently the
    subset from one era — which for the batched arm would mean booking the array
    only wherever the transcript happens to use the newer spelling.
    """
    if not isinstance(call, dict):
        return "", {}
    fn = call.get("function") if isinstance(call.get("function"), dict) else None
    name = str(call.get("name") or (fn or {}).get("name") or "")
    args = call.get("arguments")
    if args is None and fn is not None:
        args = fn.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, TypeError):
            return name, {}
    if not isinstance(args, dict):
        return name, {}
    return name, args


def _tool_call_name(call) -> tuple[str, str]:
    """`(name, file_path)` for one tool call — `_call_args` plus the one key."""
    name, args = _call_args(call)
    return name, str(args.get("file_path") or "")


def _edit_demand(name: str, args: dict) -> tuple[bool, list[str]]:
    """`(batched, file_path_per_hunk)` for one mutating call.

    `batched` is the shape rule booked as `BATCHED_DEFINITION`: an `Edit` whose
    `arguments.edits` is a list holding at least one entry, at any length. A
    `Write` is never batched — it takes `content`, not entries — and an absent,
    empty, or non-list `edits` is the pair form, which is exactly how `_edit_steps`
    routes it.

    The second half is the hunk list: one path per `edits` entry for a batched call,
    one for the pair form, each carrying the call's own `file_path` (`""` when the
    call named none — the recorder has always counted a path-less mutating call, and
    a batched one with no path is still a batched call, which is why `batched_calls`
    is counted from calls while the histogram is built from hunks).
    """
    if name not in MUTATING_TOOLS:
        return False, []
    entries = args.get("edits") if name == "Edit" else None
    if isinstance(entries, list) and entries:
        return True, [str(args.get("file_path") or "")] * len(entries)
    return False, [str(args.get("file_path") or "")]


def _outcome(text: str) -> str | None:
    """`applied` / `refused` for a tool result, or None when it says neither.

    The reading the `priced_observation` block already makes implicitly about every
    edit result, named so an outcome can be booked per call. `Edit` answers a
    refused call with a JSON object carrying an `error` key — the argument checks,
    `_gate_check`'s read-before-edit and stale-file refusals, and the deny-set
    refusal all take that shape — and an applied one with the `Edited <path> …`
    sentence, which for the array form is `Edited <path> (N replacements) across K
    edits`. A harness-layer policy refusal arrives as prose naming
    `Tool call denied`. Anything else is None rather than a guess: this decides
    whether an advertised schema arm is used, so an unrecognised result must show up
    as an unclassified count, not silently inflate either side.
    """
    if "Tool call denied" in text:
        return "refused"
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except ValueError:
            # A `{`-leading result that is not whole JSON is a cut-down error block;
            # a real success never starts with `{`, so this cannot misread one.
            return "refused"
        if isinstance(payload, dict) and payload.get("error"):
            return "refused"
    if text.startswith("Edited "):
        return "applied"
    return None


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
    # Counted from the calls themselves, which is what `mutating_calls` has always
    # meant: one `Edit` carrying three entries is one call and three hunks, so the
    # call figure and the histogram's sum are two different quantities (#5256).
    mutating_calls = 0
    edit_call_count = 0
    singletons = 0
    edited_files: dict[tuple[str, str], int] = {}
    re_edits = 0
    edit_result_bytes: list[int] = []
    with_diagnostics = 0
    batched_calls = 0
    batched_calls_one_entry = 0
    batched_entries = 0
    batched_applied = 0
    batched_refused = 0
    batched_unclassified = 0
    batched_no_result = 0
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
        # attributed to an Edit rather than to whatever tool answered last. Walked
        # over every message, and only over calls that named a file and carried an id:
        # an id-less call has no result that can ever be matched to it. Unchanged by
        # #5256 — the bytes mean is quoted on the architecture page, and widening this
        # index would silently move it.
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

        # The batched arm's calls, keyed the same way, because the harness answers one
        # call with one result and the array's outcome is that result — all the
        # entries applied, or a refusal naming the `edits[i]` that failed. A call with
        # no id is not booked here at all: nothing could ever be matched to it, and a
        # counter that booked calls it cannot classify is how the row's sum stops
        # closing.
        batched_ids: set[str] = set()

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
            for call in calls:
                name, args = _call_args(call)
                batched, paths = _edit_demand(name, args)
                if not paths:
                    continue
                # The histogram is in HUNKS: one `Edit` whose array carries three
                # entries is three hunks in one iteration, which is the difference
                # between an arm that is used and one that is not — a call count would
                # score it as one and leave the singleton share where it was while a
                # fifth of the traffic batched. A pair call still appends exactly one
                # path, including the empty one it has always appended when the call
                # named no file.
                groups.setdefault(key, []).extend(paths)
                mutating_calls += 1
                if name == "Edit":
                    edit_call_count += 1
                if batched:
                    batched_calls += 1
                    batched_entries += len(paths)
                    if len(paths) == 1:
                        # Booked because it is the one number that decides the ruling
                        # this recorder is fed to: an array carrying a single hunk is
                        # the pair form wearing the array's clothes, and a share that
                        # counts it is a different share. Subtracting this from
                        # `batched_calls` is the other reading, and the row has to
                        # support both or a human has to re-scan the store to make one.
                        batched_calls_one_entry += 1
                    cid = str(call.get("id") or "")
                    if cid:
                        batched_ids.add(cid)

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

        unresolved = set(batched_ids)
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
            if cid in unresolved:
                # First answer wins, which is also the only answer for any call seen
                # in this store: the harness writes one result per call id.
                unresolved.discard(cid)
                outcome = _outcome(_result_text(msg))
                if outcome == "applied":
                    batched_applied += 1
                elif outcome == "refused":
                    batched_refused += 1
                else:
                    batched_unclassified += 1

        # A batched call whose id has no result message in the document — an aborted
        # turn, or a transcript that was cut where its result spilled to the
        # `.tool-results/` sidecar this recorder will not read. Counted, never guessed
        # at: `batched_applied + batched_refused + batched_unclassified +
        # batched_no_result == batched_calls` is the row's own definition of done, and
        # the two escape hatches are what say when the simpler claim
        # `applied + refused == calls` is safe to quote.
        batched_no_result += len(unresolved)

    total_hunks = sum(k * v for k, v in hist.items())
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
        # The histogram's sum: the HUNK count. Before the array arm the two figures
        # could not differ — every call contributed exactly one path — so every
        # committed row up to #5256 has `mutating_hunks == mutating_calls`, and a row
        # where they differ is a row whose traffic took the arm.
        "mutating_hunks": total_hunks,
        "mutating_calls": mutating_calls,
        # The denominator `batched_share` is booked against: `Edit` calls only, array
        # or pair, because `Write` has no batched form to be measured against.
        "edit_call_count": edit_call_count,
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
        "re_edit_share": (round(re_edits / total_hunks, 4) if total_hunks else None),
        # ---- the batched arm (#5256) ----
        # The two keep-vs-retire rulings on this arm (#5114, #4973) had to count its
        # usage by ad-hoc scan because the recorder could not see a batch at all, so
        # the published falsifier had nothing to fire on and the usage figure existed
        # only in owed-check prose. These keys are what let it be judged off a row.
        "batched_definition": BATCHED_DEFINITION,
        "batched_calls": batched_calls,
        "batched_calls_one_entry": batched_calls_one_entry,
        "batched_entries": batched_entries,
        "batched_share": (round(batched_calls / edit_call_count, 4)
                          if edit_call_count else None),
        # Hunks per batched call — the one quantity the call share cannot answer, and
        # the one that decides whether the arm is used for batches or for show.
        "batched_entries_per_call": (round(batched_entries / batched_calls, 3)
                                     if batched_calls else None),
        "batched_applied": batched_applied,
        "batched_refused": batched_refused,
        # Both zero on a clean corpus. Naming them is what makes the headline identity
        # `batched_applied + batched_refused == batched_calls` checkable rather than
        # true by silence: a classifier that fails to recognise a result shape lands
        # here, and the architecture page may only quote the identity when they are.
        "batched_outcome_unclassified": batched_unclassified,
        "batched_calls_without_result": batched_no_result,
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
    # Printed beside the share rather than only inside the JSON, because the share is
    # the number the batched arm is judged on and the singleton share next to it is the
    # one that misleads: a corpus can batch a fifth of its calls and still show a
    # higher singleton share, since that share counts calls, not hunks (#5256).
    print(f"batched {row['batched_calls']} of {row['edit_call_count']} Edit call(s) "
          f"= share {row['batched_share']}, {row['batched_entries']} entries, "
          f"{row['batched_calls_one_entry']} of them a single-entry array, "
          f"{row['batched_applied']} applied / {row['batched_refused']} refused, "
          f"{row['batched_outcome_unclassified']} unclassified, "
          f"{row['batched_calls_without_result']} with no result", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
