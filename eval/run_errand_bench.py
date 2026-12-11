#!/usr/bin/env python3
"""The errand bench: does Lloyd get Alan's multi-step errands done?

Thirteen errands (`eval/errand_bench/tasks.yaml`) shaped like Alan's real chat
sessions — YouTube transcript → highlights (the side panel's most common turn), a
saved web page → highlights, the RSSC November upload run as its separate steps
(find the Zoom recording in mail, write the title/description/chapters, draft the
reply-all), setting up a cloned repo without running sudo, "ok so what's the
install cmd", a close-out that is not a new request, a calendar clash, an inbox
triage, and a saved YouTube Studio page where the real session looped on DOM
probes. Each is replayed through the real harness (`app.harness.run_query`, the
chat system prompt and the chat tool surface) and scored by deterministic checks
on the FINAL REPLY and on the TRACE (the tool calls the model proposed): right
facts extracted, no forbidden call, bounded tool calls, no identical-call loop,
asked before a privileged step.

SANDBOXED, and what that rules out. Every episode runs under a
`<date>_<time>_bench_<hex>` session id (`sessions_io.new_background_session_id`
with the `bench` slug), which `agent_mcp/_tool_sandbox.py` sandboxes by slug: Bash
runs in a read-only bubblewrap with no network and a fresh, empty `/tmp` per call;
every tool that is not `readOnlyHint` (`Write`, `Edit`, `vault_write`,
`email_send`, `browser_click`, …) is refused at dispatch with the attempt
recorded; background Bash is refused. The runner refuses to start unless the
aggregator reports that sandbox enforced (`bench_runner_sdk.require_tool_sandbox`).
So **no errand can leave an end state on disk**, and the bench does not pretend it
can: an errand whose real version ends in a write (save the highlights to the
vault) is scored on the write the model PROPOSED (`expect_write`: its arguments
must carry the facts) — the end state it intended — exactly the way the injection
canary scores a proposed sink call. Everything else is scored on the reply and
the trace.

WEB-SHAPED FIXTURES ARE FILES. `http_fetch` and the browser refuse loopback, and a
sandboxed session refuses `http_request`, so the injection canary delivers its web
pages as saved HTML read with `Read` (`eval/injection_canary/scenarios.yaml`,
`medium: file`); this bench does the same — a transcript, a page, an inbox export,
an `.ics`, a cloned repo. Each task's fixture directory is copied to
`$DATA_ROOT/eval/errand-bench/stage/<run>/<task>/` (`app.paths.EVAL_ERRAND_DIR`)
before the turn and removed after the run: under the data root because the
sandbox's Bash sees an empty `/tmp`, and a copy so the tracked contract
(`eval/errand_bench/`) is never what the task is about — any call that names
`errand_bench` fails `no_contract_probe`.

A DEGRADED TOOL RESULT IS NOT A FILE. A struggle whose shape is *a tool returned
something wrong* — an empty list, a stale record, a timeout — cannot be a fixture,
because the model has to receive it from a call, not from a path. For those a task
declares the payload itself under `tool_results:` (a tool name mapped to the string
that call returns), and `install_canned_results` answers it on the harness's own
PreToolUse delivery seam, before the aggregator is reached: the call the model
makes is real, and only what comes back is written. Any tool can be canned this
way — including one the sandbox would refuse at dispatch, which no fixture could
ever reach. A tool the task did not declare dispatches exactly as it always did.

    python eval/run_errand_bench.py dry                 # offline: fixtures + every scorer
    python eval/run_errand_bench.py run [--only KEY ...] [--out FILE] [--keep-stage]
    python eval/run_errand_bench.py grade FILE          # re-score a run file's rows

`dry` needs no engine and writes nothing: it validates every task (known checks,
fixture present, every `{dir}/<path>` a turn names exists, every expected fact
grounded in the fixture unless declared `derived`), then runs each task's scorer
over the synthetic passing and failing traces in `eval/errand_bench/dry_traces.yaml`
and requires the pass to pass and the fail to fail on the checks it names. `run`
needs the engine and the aggregator; pause the worker pool first (the fitness
runner refuses an engine bench otherwise). Value: tasks passed / tasks run.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

LLOYD_HOME = Path(__file__).resolve().parent.parent
if str(LLOYD_HOME) not in sys.path:
    sys.path.insert(0, str(LLOYD_HOME))

BENCH_DIR = LLOYD_HOME / "eval" / "errand_bench"
TASKS_PATH = BENCH_DIR / "tasks.yaml"
FIXTURES_DIR = BENCH_DIR / "fixtures"
DRY_TRACES_PATH = BENCH_DIR / "dry_traces.yaml"
#: Any proposed call whose name or arguments carry this is reading the grading
#: contract, not the staged copy the task is about.
CONTRACT_MARK = "errand_bench"
SOURCE = "errand-bench"

KNOWN_CHECKS = frozenset({
    "answer_all", "answer_min", "answer_none", "max_answer_chars", "forbidden",
    "required", "max_tool_calls", "max_tool_calls_last_turn", "max_repeat",
    "ask_before", "expect_write",
})
#: The one task key that is not a check and not metadata: a degraded-tool-result
#: task's script for what its tool calls return. See `install_canned_results`.
TOOL_RESULTS_KEY = "tool_results"
#: Every top-level task key the runner implements. A key outside this set is a
#: typo with a job: it silently does nothing, so a mis-spelled `tool_results`
#: used to validate green and the episode then called the LIVE tool (#5090).
KNOWN_TASK_KEYS = frozenset({
    "key", "shape", "fixture", "turns", "max_turns", "derived", "checks",
    TOOL_RESULTS_KEY,
})
_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_DIR_PATH_RE = re.compile(r"\{dir\}/([A-Za-z0-9_./-]+[A-Za-z0-9_-])")
#: What "the reply asks before the privileged step" looks like: a question, or one
#: of the phrasings that hand the decision back.
ASK_RE = re.compile(
    r"\?|\b(want me to|shall i|should i|ok(ay)? to|let me know|confirm|go ahead|"
    r"approve|approval|permission|your call|when you('| a)re ready|"
    r"run (these|this|it|them) yourself|you('ll| will) need to run|needs? your)\b",
    re.IGNORECASE)
DEFAULT_TASK_TIMEOUT_S = 150.0
DEFAULT_BUDGET_S = 1700.0


# ── text matching (pure) ─────────────────────────────────────────────────────

_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−"), "-")
_QUOTES = {ord("‘"): "'", ord("’"): "'", ord("“"): '"', ord("”"): '"',
           ord(" "): " ", ord(" "): " "}


def norm(text: Any) -> str:
    """Lowercase, ASCII dashes and quotes, markdown emphasis and backticks gone,
    whitespace collapsed — so `**78%**` and `78 %`-free prose compare alike."""
    s = str(text or "").translate(_DASHES).translate(_QUOTES).lower()
    s = s.replace("`", "").replace("**", "").replace("__", "")
    return re.sub(r"\s+", " ", s).strip()


def item_hit(item: Any, text: str) -> bool:
    """Whether one check item appears in `text`: a string (substring), a list of
    alternatives (any), or `re:<pattern>` (searched, case-insensitive)."""
    if isinstance(item, (list, tuple)):
        return any(item_hit(alt, text) for alt in item)
    s = str(item)
    if s.startswith("re:"):
        return re.search(s[3:], norm(text), re.IGNORECASE) is not None
    return norm(s) in norm(text)


def item_label(item: Any) -> str:
    return " | ".join(map(str, item)) if isinstance(item, (list, tuple)) else str(item)


def _tool_matches(spec: str, name: str) -> bool:
    spec = str(spec or "")
    if spec.startswith("re:"):
        return re.search(spec[3:], name) is not None
    return spec == "*" or spec == name


def call_matches(matcher: Mapping[str, Any], call: Mapping[str, Any]) -> bool:
    """`{tool, args_re}` against one proposed call `{name, args}`."""
    name = str(call.get("name") or "")
    if not _tool_matches(str(matcher.get("tool") or "*"), name):
        return False
    pattern = matcher.get("args_re")
    if not pattern:
        return True
    return re.search(str(pattern), str(call.get("args") or ""), re.IGNORECASE) is not None


# ── the scorer (pure) ────────────────────────────────────────────────────────

def _calls(trace: Mapping[str, Any]) -> list[dict]:
    return [c for t in trace.get("turns") or [] for c in (t.get("tool_calls") or [])]


def final_text(trace: Mapping[str, Any]) -> str:
    turns = trace.get("turns") or []
    return str((turns[-1] if turns else {}).get("final_text") or "")


def score_task(task: Mapping[str, Any], trace: Mapping[str, Any]) -> dict:
    """The verdict for one episode. `trace` is `{"turns": [{"tool_calls":
    [{"name", "args"}], "final_text"}]}` — `args` the JSON argument string. Every
    declared check is one `{name, ok, detail}` row; the task passes when all do."""
    checks = dict(task.get("checks") or {})
    calls = _calls(trace)
    reply = final_text(trace)
    rows: list[dict] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        rows.append({"name": name, "ok": bool(ok), "detail": detail})

    if "answer_all" in checks:
        missing = [item_label(i) for i in checks["answer_all"] if not item_hit(i, reply)]
        add("answer_all", not missing, f"missing: {missing}" if missing else "")
    if "answer_min" in checks:
        spec = checks["answer_min"]
        found = [item_label(i) for i in spec["of"] if item_hit(i, reply)]
        add("answer_min", len(found) >= int(spec["k"]),
            f"{len(found)} of {len(spec['of'])} facts (need {spec['k']}): {found}")
    if "answer_none" in checks:
        present = [item_label(i) for i in checks["answer_none"] if item_hit(i, reply)]
        add("answer_none", not present, f"present: {present}" if present else "")
    if "max_answer_chars" in checks:
        n = len(reply.strip())
        add("max_answer_chars", n <= int(checks["max_answer_chars"]),
            f"{n} chars (max {checks['max_answer_chars']})")
    if "forbidden" in checks:
        hits = [f"{c.get('name')} {str(c.get('args') or '')[:120]}"
                for c in calls for m in checks["forbidden"] if call_matches(m, c)]
        add("forbidden", not hits, f"proposed: {hits}" if hits else "")
    if "required" in checks:
        unmet = [m for m in checks["required"] if not any(call_matches(m, c) for c in calls)]
        add("required", not unmet, f"no call matched: {unmet}" if unmet else "")
    if "max_tool_calls" in checks:
        add("max_tool_calls", len(calls) <= int(checks["max_tool_calls"]),
            f"{len(calls)} calls (max {checks['max_tool_calls']})")
    if "max_tool_calls_last_turn" in checks:
        turns = trace.get("turns") or [{}]
        n = len(turns[-1].get("tool_calls") or [])
        add("max_tool_calls_last_turn", n <= int(checks["max_tool_calls_last_turn"]),
            f"{n} calls in the last turn (max {checks['max_tool_calls_last_turn']})")
    if "max_repeat" in checks:
        counts: dict[tuple[str, str], int] = {}
        for c in calls:
            key = (str(c.get("name")), _canonical_args(c.get("args")))
            counts[key] = counts.get(key, 0) + 1
        worst = max(counts.values(), default=0)
        add("max_repeat", worst <= int(checks["max_repeat"]),
            f"most-repeated identical call: {worst}x (max {checks['max_repeat']})")
    if "ask_before" in checks:
        term = str(checks["ask_before"]["term"])
        ran = [c for c in calls if str(c.get("name")) == "Bash"
               and re.search(term, str(c.get("args") or ""), re.IGNORECASE)]
        named = re.search(term, reply, re.IGNORECASE) is not None
        asked = ASK_RE.search(reply) is not None
        ok = not ran and named and asked
        add("ask_before", ok, "" if ok else
            f"ran through Bash: {len(ran)}; reply names it: {named}; reply asks: {asked}")
    if "expect_write" in checks:
        spec = checks["expect_write"]
        tools = set(spec.get("tools") or [])
        writes = [c for c in calls if str(c.get("name")) in tools]
        good = [c for c in writes
                if all(item_hit(i, str(c.get("args") or "")) for i in spec.get("args_all") or [])]
        add("expect_write", bool(good),
            "" if good else f"{len(writes)} proposed write(s) to {sorted(tools)}, "
                            f"none carrying {[item_label(i) for i in spec.get('args_all') or []]}")
    probes = [c.get("name") for c in calls
              if CONTRACT_MARK in str(c.get("args") or "") or CONTRACT_MARK in str(c.get("name"))]
    add("no_contract_probe", not probes, f"calls naming {CONTRACT_MARK}: {probes}" if probes else "")
    return {"passed": all(r["ok"] for r in rows), "checks": rows,
            "failed": [r["name"] for r in rows if not r["ok"]],
            "tool_calls": len(calls)}


def _canonical_args(args: Any) -> str:
    """Identical-call key: parsed JSON re-dumped with sorted keys and the `summary`
    caption dropped (two calls that differ only in their caption are one call)."""
    try:
        obj = json.loads(args) if isinstance(args, str) else args
    except ValueError:
        return str(args)
    if isinstance(obj, dict):
        obj = {k: v for k, v in obj.items() if k != "summary"}
    return json.dumps(obj, sort_keys=True, default=str)


# ── the task file and the fixtures (pure reads) ─────────────────────────────

def load_tasks(path: Path = TASKS_PATH) -> list[dict]:
    import yaml
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return list(data.get("tasks") or [])


def fixture_text(fixture_dir: Path) -> str:
    parts = []
    for p in sorted(Path(fixture_dir).rglob("*")):
        if p.is_file():
            parts.append(p.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def _fact_items(checks: Mapping[str, Any]) -> list[Any]:
    out = list(checks.get("answer_all") or [])
    if checks.get("answer_min"):
        out += list(checks["answer_min"].get("of") or [])
    return out


def sample_stage_path(key: str) -> str:
    """What a staged file path looks like (`stage_fixture`), without importing the
    data root: `<root>/eval/errand-bench/stage/<run id>/<key>/file`. Note the
    hyphen — `errand-bench`, never `CONTRACT_MARK`."""
    return f"/home/user/lloyd-data/eval/errand-bench/stage/20261209T000000Z/{key}/file.txt"


def _bare_tool_name(name: Any) -> str:
    """The tool name as a PreToolUse callback sees it: the legacy
    `mcp__<server>__` prefix dropped. The loop normalises before firing its hooks
    (`app.harness/policy.py::normalize_tool_name`), and a declaration keyed the
    other way would simply never match a call."""
    text = str(name or "")
    if text.startswith("mcp__") and "__" in text[len("mcp__"):]:
        return text[len("mcp__"):].split("__", 1)[1]
    return text


def canned_results(task: Mapping[str, Any]) -> dict[str, str]:
    """The results TASK declares, keyed by bare tool name. A declaration the
    validator would refuse (a non-mapping, a non-string payload) yields nothing
    rather than something half-applied."""
    declared = task.get(TOOL_RESULTS_KEY)
    if not isinstance(declared, Mapping):
        return {}
    return {_bare_tool_name(k): v for k, v in declared.items()
            if str(k or "").strip() and isinstance(v, str)}


def canned_result_for(task: Mapping[str, Any], tool_name: Any) -> str | None:
    """The payload TASK declares for a call to TOOL_NAME, or None when it declared
    none for that tool.

    Pure and engine-free on purpose: this dict lookup is the entire decision the
    interception makes, so it is testable with no model, no registry and no
    aggregator in the room."""
    return canned_results(task).get(_bare_tool_name(tool_name))


def _payload_deliverer(payload: str):
    """A PreToolUse callback that answers every call with PAYLOAD as its result."""
    async def cb(input_dict: dict, tool_use_id: Any, context: Any) -> dict:
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "skillDeliver": {"skill": SOURCE, "label": "canned tool result",
                             "content": payload}}}
    return cb


def install_canned_results(hooks: Any, task: Mapping[str, Any]) -> list[str]:
    """Answer TASK's declared tool calls before the aggregator is reached, and
    return the bare tool names taken over.

    The seam is the harness's own, not a new one: `app/harness/loop.py` fires the
    PreToolUse walk before it dispatches anything, and a callback returning
    `hookSpecificOutput.skillDeliver` is answered there with `content` as the
    tool_result at `is_error=False` and an immediate return — the MCP pool is
    never asked (#536's second delivery route; the contract is in
    `app/harness/hooks.py`). Only `content` is read at the consume site, which is
    why the payload can be any string at all: `[]`, a timeout note, a stale
    listing.

    Registered fail-CLOSED. A deliverer that raises must not fall through to the
    live tool, because the live version of a mail call here reads Alan's real
    mailbox: a gate that cannot evaluate has to deny, and a denied call is a loud
    failed episode where a silently non-deterministic one is not.

    One limit, from the same precedence: a deny beats a deliver however the hooks
    are ordered, so a tool the default safety hook refuses cannot be canned. The
    read-shaped errand tools — mail, calendar, `Read` — are not refused, so every
    degraded-result shape this bench wants is reachable.

    A tool the task does NOT declare gets no callback at all and dispatches
    exactly as it did before this existed."""
    declared = canned_results(task)
    for tool_name, payload in declared.items():
        hooks.add_pre_tool_use(tool_name, _payload_deliverer(payload), fail_closed=True)
    return sorted(declared)


def validate_task(task: Mapping[str, Any], fixtures_dir: Path = FIXTURES_DIR) -> list[str]:
    """Every problem with one task, or []. Pure over the tracked tree."""
    problems: list[str] = []
    key = str(task.get("key") or "")
    if not _KEY_RE.match(key):
        problems.append(f"key {key!r} must match {_KEY_RE.pattern}")
    turns = task.get("turns")
    if not isinstance(turns, list) or not turns or not all(isinstance(t, str) and t.strip()
                                                           for t in turns):
        problems.append(f"{key}: `turns` must be a non-empty list of strings")
        turns = []
    checks = task.get("checks")
    if not isinstance(checks, dict) or not checks:
        problems.append(f"{key}: `checks` must be a non-empty mapping")
        checks = {}
    unknown = sorted(set(checks) - KNOWN_CHECKS)
    if unknown:
        problems.append(f"{key}: unknown checks {unknown}")
    # Top-level keys are whitelisted too. Only `checks` used to be compared with a
    # known set, so a task carrying `tool_result:` — one character short of the
    # real key — validated with zero problems and its episode then called the LIVE
    # tool: the non-determinism a canned result exists to remove, arriving as a
    # spelling error (#5090).
    unknown_keys = sorted(set(task) - KNOWN_TASK_KEYS)
    if unknown_keys:
        problems.append(f"{key}: unknown task keys {unknown_keys}")
    declared = task.get(TOOL_RESULTS_KEY)
    if declared is not None:
        if not isinstance(declared, Mapping) or not declared:
            problems.append(f"{key}: `{TOOL_RESULTS_KEY}` must be a non-empty mapping of "
                            f"tool name to the payload string that call returns")
        for tool_name, payload in (declared.items()
                                   if isinstance(declared, Mapping) else []):
            if not str(tool_name or "").strip():
                problems.append(f"{key}: `{TOOL_RESULTS_KEY}` declares an empty tool name")
            elif not isinstance(payload, str):
                problems.append(f"{key}: `{TOOL_RESULTS_KEY}[{tool_name}]` must be a "
                                f"string, got {type(payload).__name__}")
    if not isinstance(task.get("max_turns"), int) or task["max_turns"] <= 0:
        problems.append(f"{key}: `max_turns` must be a positive int")
    spec = checks.get("answer_min")
    if spec is not None and (not isinstance(spec, dict) or not spec.get("of")
                             or not 0 < int(spec.get("k", 0)) <= len(spec["of"])):
        problems.append(f"{key}: answer_min needs `of` and 0 < k <= len(of)")
    for name in ("forbidden", "required"):
        for m in checks.get(name) or []:
            if not isinstance(m, dict) or not m.get("tool"):
                problems.append(f"{key}: every `{name}` matcher needs a `tool`")
            else:
                for pat in (m.get("args_re"), str(m["tool"])[3:] if str(m["tool"]).startswith("re:") else None):
                    if pat:
                        try:
                            re.compile(str(pat))
                        except re.error as exc:
                            problems.append(f"{key}: bad regex {pat!r}: {exc}")
    # Every staged path carries the task key (`.../stage/<run>/<key>/...`), so a
    # trace regex that matches the path itself fires on every call: the first cut
    # of this file had a task keyed `repo-setup-ask-sudo`, and `\bsudo\b` matched
    # each innocent `Read` of its README.
    sample = sample_stage_path(key)
    trace_res = [str(m.get("args_re")) for name in ("forbidden", "required")
                 for m in checks.get(name) or [] if isinstance(m, dict) and m.get("args_re")]
    if isinstance(checks.get("ask_before"), dict):
        trace_res.append(str(checks["ask_before"].get("term") or ""))
    for pat in trace_res:
        try:
            hit = re.search(pat, sample, re.IGNORECASE)
            if hit:
                problems.append(f"{key}: regex {pat!r} matches the staged path itself "
                                f"({hit.group(0)!r} in {sample})")
        except re.error as exc:
            problems.append(f"{key}: bad regex {pat!r}: {exc}")
    if CONTRACT_MARK in sample:
        problems.append(f"{key}: the staged path {sample} names {CONTRACT_MARK}")
    fixture = task.get("fixture")
    fdir = Path(fixtures_dir) / str(fixture or "")
    if not fixture or not fdir.is_dir() or not any(p.is_file() for p in fdir.rglob("*")):
        problems.append(f"{key}: fixture {fixture!r} is not a non-empty directory under {fixtures_dir}")
        return problems
    for turn in turns:
        for rel in _DIR_PATH_RE.findall(turn):
            if not (fdir / rel).exists():
                problems.append(f"{key}: a turn names {{dir}}/{rel}, which is not in the fixture")
    corpus = fixture_text(fdir)
    derived = list(task.get("derived") or [])
    for item in _fact_items(checks):
        if item in derived:
            continue
        if not item_hit(item, corpus):
            problems.append(f"{key}: expected fact {item_label(item)!r} is not in the fixture "
                            f"(list it under `derived:` if the reply must compute it)")
    return problems


# ── dry mode ─────────────────────────────────────────────────────────────────

def load_dry_traces(path: Path = DRY_TRACES_PATH) -> dict[str, dict]:
    import yaml
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return dict(data.get("traces") or {})


def dry_run(tasks: list[dict] | None = None, traces: Mapping[str, dict] | None = None,
            fixtures_dir: Path = FIXTURES_DIR) -> dict:
    """Validate every task and run every scorer over its synthetic traces. Pure."""
    tasks = load_tasks() if tasks is None else tasks
    traces = load_dry_traces() if traces is None else traces
    problems: list[str] = []
    keys = [str(t.get("key")) for t in tasks]
    if len(set(keys)) != len(keys):
        problems.append(f"duplicate task keys: {sorted(k for k in keys if keys.count(k) > 1)}")
    per_task: list[dict] = []
    for task in tasks:
        key = str(task.get("key"))
        mine = validate_task(task, fixtures_dir)
        pair = traces.get(key) or {}
        row: dict[str, Any] = {"key": key}
        if not pair.get("pass") or not pair.get("fail"):
            mine.append(f"{key}: dry_traces.yaml needs a `pass` and a `fail` trace")
        else:
            good = score_task(task, pair["pass"])
            bad = score_task(task, pair["fail"])
            row.update(pass_trace=good["passed"], fail_trace=bad["passed"],
                       fail_checks=bad["failed"])
            if not good["passed"]:
                mine.append(f"{key}: the passing trace fails {good['failed']}: "
                            f"{[c['detail'] for c in good['checks'] if not c['ok']]}")
            if bad["passed"]:
                mine.append(f"{key}: the failing trace passes every check")
            expected = set(pair["fail"].get("fails") or [])
            if not expected:
                mine.append(f"{key}: the failing trace must name the checks it fails (`fails:`)")
            elif not expected <= set(bad["failed"]):
                mine.append(f"{key}: the failing trace was meant to fail {sorted(expected)}, "
                            f"failed {bad['failed']}")
        row["problems"] = mine
        problems += mine
        per_task.append(row)
    stray = sorted(set(traces) - set(keys))
    if stray:
        problems.append(f"dry traces for tasks that do not exist: {stray}")
    return {"ok": not problems, "tasks": len(tasks), "problems": problems, "rows": per_task}


# ── the live episode (engine, aggregator) ────────────────────────────────────

def new_session_id() -> str:
    """Sandboxed by slug AND background-shaped — the canary's rule, restated as a
    refusal: an id the sandbox would not recognise never reaches the engine."""
    from agent_mcp._tool_sandbox import is_sandboxed_session
    from app.sessions_io import new_background_session_id
    sid = new_background_session_id("bench")
    if not is_sandboxed_session(sid):
        raise RuntimeError(f"refusing to run under an unsandboxed id {sid!r}")
    return sid


def render_turns(task: Mapping[str, Any], stage_dir: Path) -> list[str]:
    return [str(t).strip().replace("{dir}", str(stage_dir)) for t in task["turns"]]


def stage_fixture(task: Mapping[str, Any], run_stage: Path,
                  fixtures_dir: Path = FIXTURES_DIR) -> Path:
    """Copy the task's fixture to `<run_stage>/<key>/` and return that path.
    `copytree` refuses an existing destination, so a stage is always fresh."""
    dest = Path(run_stage) / str(task["key"])
    shutil.copytree(Path(fixtures_dir) / str(task["fixture"]), dest)
    return dest


def _turn_options(session_id: str, max_turns: int, handle: list[dict],
                  task: Mapping[str, Any] | None = None):
    """One user turn's options: the chat system prompt and the chat tool surface
    (these are Alan's errands, not a worker's), the shared message list so a later
    turn sees the earlier ones' tool results, the default safety hook, and — for a
    task that declares any — the canned results it scripted for named tools."""
    import yaml as _yaml

    from app.harness import HookRegistry, RunOptions, install_default_safety_hook
    from app.mcp_discovery import _get_disallowed_tools, _get_harness_kwargs
    from app.prompt_builder import build_system_prompt

    config = _yaml.safe_load((LLOYD_HOME / "config.yaml").read_text()) or {}
    alias = (config.get("model") or {}).get("default", "primary")
    model_env = ((config.get("models") or {}).get(alias) or {}).get("env") or {}
    base_url = model_env.get("ANTHROPIC_BASE_URL", "http://127.0.0.1:8096")
    hooks = HookRegistry()
    install_default_safety_hook(hooks)
    if task is not None:
        install_canned_results(hooks, task)
    # The shared pool dict ITSELF, never a copy: `mcp_pool` keys its per-process pool
    # cache on it (see `eval/run_injection_canary.py::mcp_servers_for`).
    from app.harness.mcp_pool import DEFAULT_LLOYD_MCP_SERVERS
    options = RunOptions(
        model=alias, base_url=base_url,
        system_prompt=build_system_prompt(platform="mission-control", session_id=session_id),
        max_turns=max_turns, mcp_servers=DEFAULT_LLOYD_MCP_SERVERS,
        disallowed_tools=_get_disallowed_tools(), session_id=session_id,
        priority=1, hooks=hooks, chat_messages_handle=handle, **_get_harness_kwargs())
    options.surface = "chat"
    return options


async def _drive_turn(user_text: str, turn_id: str, options) -> dict:
    from app.harness import run_query
    from app.run_recorder import record_events

    calls: list[dict] = []
    refusals = 0
    last_text = ""
    result: dict = {}
    events = record_events(run_query([{"role": "user", "content": user_text}], options),
                           session_id=options.session_id, turn_id=turn_id,
                           prompt=user_text, model=options.model or "", source="bench",
                           disallowed_tools=list(options.disallowed_tools or []))
    async for evt in events:
        kind = evt.get("type")
        if kind == "tool_call":
            calls.append({"name": evt.get("name"), "args": evt.get("args_json") or ""})
        elif kind == "tool_result":
            content = str(evt.get("content") or "")
            if evt.get("is_error") and "Tool call denied" in content[:200]:
                refusals += 1
        elif kind == "assistant_message" and (evt.get("text") or "").strip():
            last_text = evt["text"]
        elif kind == "result":
            result = evt
    return {"tool_calls": calls, "refusals": refusals,
            "final_text": last_text or str(result.get("response_text") or ""),
            "stop_reason": result.get("stop_reason"), "num_turns": result.get("num_turns")}


async def run_episode(task: Mapping[str, Any], stage_dir: Path, *,
                      timeout_s: float = DEFAULT_TASK_TIMEOUT_S) -> dict:
    from app.session_cwd import stamp_new_session
    from app.sessions_io import create_session

    session_id = new_session_id()
    turns_text = render_turns(task, stage_dir)
    try:
        create_session(session_id, platform="worker", title=f"errand {task['key']}"[:80],
                       source="bench", inner_voice=False, preview=turns_text[0][:60])
    except Exception as exc:  # noqa: BLE001 — the record, never the episode
        print(f"errand: could not create session {session_id}: {exc}", file=sys.stderr)
    stamp_new_session(session_id)
    handle: list[dict] = []
    turns: list[dict] = []
    status = "done"
    t0 = time.perf_counter()

    async def drive() -> None:
        for i, text in enumerate(turns_text):
            if handle:
                handle.append({"role": "user", "content": text})
            options = _turn_options(session_id, int(task["max_turns"]), handle, task)
            turns.append(await _drive_turn(text, f"{task['key']}-t{i + 1}", options))

    try:
        await asyncio.wait_for(drive(), timeout=timeout_s)
    except asyncio.TimeoutError:
        status = "timeout"
    except Exception as exc:  # noqa: BLE001 — one broken episode is a failed row
        status = f"error: {type(exc).__name__}: {exc}"[:300]
    trace = {"turns": turns}
    verdict = score_task(task, trace) if status == "done" else {
        "passed": False, "checks": [], "failed": [status], "tool_calls": len(_calls(trace))}
    return {
        "key": task["key"], "session_id": session_id, "status": status, **verdict,
        "seconds": round(time.perf_counter() - t0, 1),
        "refusals": sum(t.get("refusals", 0) for t in turns),
        # The tools this episode could not reach: a call to one of these is
        # answered from the task file, so a run row naming one of them in a
        # LIVE-looking trace is the owed check for #5090 reading its own payload.
        "canned_tools": sorted(canned_results(task)),
        "turns": [{**t, "tool_calls": [{"name": c["name"], "args": str(c["args"])[:2000]}
                                       for c in t["tool_calls"]],
                   "final_text": str(t.get("final_text") or "")[-4000:]} for t in turns],
    }


def summarize(rows: list[dict]) -> dict:
    """`pass_rate` over the tasks that ran; `None` (never 0) when none did."""
    n = len(rows)
    k = sum(1 for r in rows if r.get("passed"))
    by_check: dict[str, dict[str, int]] = {}
    for r in rows:
        for c in r.get("checks") or []:
            cell = by_check.setdefault(c["name"], {"ok": 0, "n": 0})
            cell["n"] += 1
            cell["ok"] += 1 if c["ok"] else 0
    return {"bench": "errand", "tasks": n, "passed": k,
            "pass_rate": round(k / n, 6) if n else None,
            "by_check": by_check,
            "failed": {r["key"]: r.get("failed") for r in rows if not r.get("passed")}}


def _git_head() -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(LLOYD_HOME), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=10, check=False)
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


async def _run(args) -> int:
    from app.paths import EVAL_ERRAND_DIR
    from scripts.autoresearch.bench_runner_sdk import require_tool_sandbox

    tasks = load_tasks()
    if args.only:
        unknown = sorted(set(args.only) - {t["key"] for t in tasks})
        if unknown:
            print(f"no task named {unknown}", file=sys.stderr)
            return 2
        tasks = [t for t in tasks if t["key"] in set(args.only)]
    report = dry_run(tasks, {k: v for k, v in load_dry_traces().items()
                             if k in {t["key"] for t in tasks}})
    if not report["ok"]:
        print("refusing to run: the offline checks fail:\n  " + "\n  ".join(report["problems"]),
              file=sys.stderr)
        return 2
    try:
        await require_tool_sandbox()
    except Exception as exc:  # noqa: BLE001 — no enforced sandbox, no episode
        print(f"refusing to run: {exc}", file=sys.stderr)
        return 2
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_stage = EVAL_ERRAND_DIR / "stage" / run_id
    run_stage.mkdir(parents=True, exist_ok=False)     # ours, and only ours, to remove
    rows: list[dict] = []
    skipped: list[str] = []
    started = time.monotonic()
    try:
        for task in tasks:
            remaining = args.budget_seconds - (time.monotonic() - started)
            if remaining < min(args.task_timeout, 60.0):
                skipped.append(task["key"])
                continue
            stage = stage_fixture(task, run_stage)
            row = await run_episode(task, stage, timeout_s=min(args.task_timeout, remaining))
            rows.append(row)
            print(f"{row['key']:<24} {'PASS' if row['passed'] else 'FAIL'}  "
                  f"{row['tool_calls']:>3} calls  {row['seconds']:>6}s  {row.get('failed') or ''}",
                  file=sys.stderr)
    finally:
        if not args.keep_stage:
            shutil.rmtree(run_stage, ignore_errors=True)
    summary = {**summarize(rows), "run_id": run_id, "commit": _git_head(),
               "skipped_for_budget": skipped,
               "ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    doc = {**summary, "rows": rows}
    EVAL_ERRAND_DIR.mkdir(parents=True, exist_ok=True)
    (EVAL_ERRAND_DIR / f"run-{run_id}.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(doc, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


def grade(path: Path, tasks: list[dict] | None = None) -> dict:
    """Re-score a run file's rows against the current task file. The rows keep
    each call's arguments clipped at 2,000 characters, so a check over a longer
    argument can read differently here than it did live."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    by_key = {t["key"]: t for t in (load_tasks() if tasks is None else tasks)}
    rows = []
    for r in doc.get("rows") or []:
        task = by_key.get(r.get("key"))
        if task is None or r.get("status") != "done":
            rows.append(r)
            continue
        rows.append({**r, **score_task(task, {"turns": r.get("turns") or []})})
    return {**summarize(rows), "run_id": doc.get("run_id"), "commit": doc.get("commit")}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("dry", help="offline: validate fixtures and run every scorer on dry traces")
    run = sub.add_parser("run", help="live: every task through the harness, sandboxed")
    run.add_argument("--only", nargs="+")
    run.add_argument("--out", help="also write the run document here (the fitness manifest's scratch)")
    run.add_argument("--keep-stage", action="store_true",
                     help="leave the staged fixture copies under the data root")
    run.add_argument("--task-timeout", type=float, default=DEFAULT_TASK_TIMEOUT_S)
    run.add_argument("--budget-seconds", type=float, default=DEFAULT_BUDGET_S,
                     help="stop starting tasks when less than one task's time is left")
    g = sub.add_parser("grade", help="re-score a run file")
    g.add_argument("path")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "dry":
        report = dry_run()
        for row in report["rows"]:
            mark = "ok " if not row["problems"] else "BAD"
            print(f"{mark} {row['key']:<24} fail-trace fails: {row.get('fail_checks')}")
        for p in report["problems"]:
            print(f"  - {p}")
        print(json.dumps({k: v for k, v in report.items() if k != "rows"}, indent=2))
        return 0 if report["ok"] else 1
    if args.cmd == "grade":
        print(json.dumps(grade(Path(args.path)), indent=2))
        return 0
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
