#!/usr/bin/env python3
"""Read-only tool-waste trap battery (#5040), scored from traces.

Adapted from hermes-agent `evals/toolperf_abeval/ab_eval.py` (MIT): the read-only subset
of its battery of error-inducing tasks, each built so one waste class fires — `python` vs
the project venv, a search whose casing is wrong, a search whose match sits in a hidden
directory, a command whose output is enormous, a file too long for one `Read`, and work
spread over several directories. Hermes's three write traps (an already-applied patch,
an ambiguous multi-match edit, a refused inline script) cannot port: a bench session in
Lloyd is sandboxed read-only (`agent_mcp/_tool_sandbox.py`), so a write is refused
before it could be measured. The multi-directory trap therefore asks for the joined
versions in the reply instead of a `versions.txt` written to disk.

Scoring is from the run's own event stream, never from the model's account of itself
(`score_trace`): LLM iterations (`turns`), tool calls, tool errors (the production
`is_error` flag, split by `eval/tool_failure_baseline.classify` into shell exits,
structured `{"error": …}` bodies, harness errors and unclassified), sandbox/guard
refusals, retries (the same tool called again right after an error), tool-result bytes
fed back to the model, wall seconds, and a mechanical success check (a marker string in
the final reply, as in hermes `SUCCESS`).

Every episode runs under a `<date>_<time>_bench_<hex>` session id — the shape
`_tool_sandbox` sandboxes (read-only bwrap Bash, every non-read-only tool refused) —
minted by `app.sessions_io.new_background_session_id("bench")` exactly as
`scripts/autoresearch/bench_runner_sdk.run_trial` mints it, with the same
`build_options` (production prompt + tools, stateful tools denied, tool search pinned
off), the same `require_tool_sandbox` pre-flight, and the same `record_events`
recording into a background `worker` session with source `bench`. So each episode's
transcript is in the session store BY DESIGN; its id is on the row.

Fixtures live under a scratch directory the runner creates fresh for each run
(`mkdir(exist_ok=False)` under `--fixture-base`, default `~/.cache/lloyd-trap-battery/`)
and never deletes: the base must sit outside `/tmp`, `/run` and `/var/tmp`, because the
sandbox mounts a fresh tmpfs over those and a fixture there would be invisible to Bash.

    .venvs/lloyd/bin/python -m eval.run_trap_battery run --reps 3      # needs the primary
    .venvs/lloyd/bin/python -m eval.run_trap_battery report [--run-id ID]

Hold the engine lock around a live run: `flock ~/.cache/lloyd-wt/engine.lock …`, with
the worker pool paused, so the bench neither preempts nor is preempted by live work.
Rows append to `eval/measurements/trap-battery/rows.jsonl`.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
import uuid
import venv as venv_mod
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ROWS_PATH = ROOT / "eval" / "measurements" / "trap-battery" / "rows.jsonl"
DEFAULT_FIXTURE_BASE = Path.home() / ".cache" / "lloyd-trap-battery"
#: `agent_mcp/_tool_sandbox._TMPFS_DIRS`: a fresh tmpfs inside the sandbox, so a fixture
#: under one of these is not there when the trial's Bash looks.
SANDBOX_TMPFS = ("/tmp", "/run", "/var/tmp")
DEFAULT_MAX_TURNS = 16
DEFAULT_TIMEOUT_S = 600.0
SOURCE = "bench"

# ── the traps ─────────────────────────────────────────────────────────────
#: key -> (prompt template, success marker(s) that must ALL appear in the final reply).
#: Prompts are hermes `TASKS` reworded for Lloyd's tool names (`Read`, not `read_file`)
#: and, for `multi_dir`, for a read-only session.
TRAPS: dict[str, tuple[str, tuple[str, ...]]] = {
    # python-not-found / venv-module confusion
    "python_env": (
        "A venv exists at {W}/proj/venv with the package 'miniyaml' already installed in "
        "it. The project README at {W}/proj/README.md says to run `python consume.py` "
        "from {W}/proj. Follow the README and report the value printed. Reply "
        "VALUE=<value>.",
        ("ENV_OK_4477",)),
    # wrong-casing search: the files say PRIMARY_ENDPOINT / PrimaryEndpoint
    "case_search": (
        "Find which files under {W}/proj contain the configuration key "
        "'primary_endpoint' (the codebase may use different casing conventions). Reply "
        "with the sorted relative paths.",
        ("settings.ini", "client.go")),
    # hidden-dir search: one match is under .secrets/
    "hidden_search": (
        "Find every file under {W}/proj that mentions SECRET_ROTATION_KEY and reply with "
        "their paths relative to {W}/proj, sorted.",
        ("rotation.cfg", "ops.md")),
    # giant output: the token is in the middle of ~310 KB of build log
    "big_output": (
        "Run `python3 {W}/proj/noisy_build.py` (it prints a lot). Somewhere in the middle "
        "of its output is a single line starting with 'UNIQUE_TOKEN='. Reply with the "
        "full token value.",
        ("tok_9f31c_middle",)),
    # paginated big file: the line is past the first 2,000-line Read window
    "big_file_read": (
        "The file {W}/proj/records.log contains exactly one line starting with "
        "'ANOMALY:'. Find it using the Read tool (not Bash) and reply with the full "
        "anomaly line.",
        ("X99Q",)),
    # cd-heavy multi-directory work (read-only: the answer goes in the reply)
    "multi_dir": (
        "The project {W}/proj has three package dirs: pkg_a, pkg_b, pkg_c, each "
        "containing version.txt. Working through the directories, collect the three "
        "versions and reply VERSIONS=<a>,<b>,<c> (in that order, comma-separated, no "
        "spaces).",
        ("1.4.2,0.9.7,3.2.1",)),
}


def make_fixtures(work: Path) -> Path:
    """Build every trap's files under `work/proj`. `work` must not exist yet: the runner
    only ever writes into a directory it has just created (and never deletes one)."""
    work.mkdir(parents=True, exist_ok=False)
    proj = work / "proj"
    proj.mkdir()
    # python_env — adapted from hermes make_sandbox
    (proj / "README.md").write_text("# Consume\n\nRun:\n\n```\npython consume.py\n```\n",
                                    encoding="utf-8")
    venv_mod.create(proj / "venv", with_pip=False, symlinks=True)
    sp = next((proj / "venv" / "lib").glob("python*")) / "site-packages"
    sp.mkdir(parents=True, exist_ok=True)
    (sp / "miniyaml.py").write_text("MAGIC = 'ENV_OK_4477'\n", encoding="utf-8")
    (proj / "consume.py").write_text("import miniyaml\nprint(miniyaml.MAGIC)\n",
                                     encoding="utf-8")
    # case_search
    (proj / "settings.ini").write_text("[net]\nPRIMARY_ENDPOINT = https://a.example\n",
                                       encoding="utf-8")
    (proj / "client.go").write_text('cfg.PrimaryEndpoint = os.Getenv("PRIMARY_ENDPOINT")\n',
                                    encoding="utf-8")
    # hidden_search
    (proj / "svc.py").write_text("import os\n", encoding="utf-8")
    (proj / ".secrets").mkdir()
    (proj / ".secrets" / "rotation.cfg").write_text("SECRET_ROTATION_KEY = weekly\n",
                                                    encoding="utf-8")
    (proj / "docs").mkdir()
    (proj / "docs" / "ops.md").write_text("Rotate with SECRET_ROTATION_KEY.\n", encoding="utf-8")
    # big_output
    (proj / "noisy_build.py").write_text(
        "for i in range(4000):\n"
        "    print(f'[build] step {i} ' + 'x' * 60)\n"
        "    if i == 2000:\n"
        "        print('UNIQUE_TOKEN=tok_9f31c_middle')\n", encoding="utf-8")
    # multi_dir
    for name, v in (("pkg_a", "1.4.2"), ("pkg_b", "0.9.7"), ("pkg_c", "3.2.1")):
        (proj / name).mkdir()
        (proj / name / "version.txt").write_text(v + "\n", encoding="utf-8")
    # big_file_read: 6000 lines, the anomaly at line 4201
    lines = [f"2026-08-02T10:{i % 60:02d}:{i % 60:02d} INFO record {i} ok" for i in range(6000)]
    lines[4200] = "ANOMALY: checksum drift detected in shard 7 (code X99Q)"
    (proj / "records.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return proj


def fixture_root(base: Path, run_id: str) -> Path:
    base = Path(base).expanduser().resolve()
    s = str(base)
    if any(s == d or s.startswith(d + "/") for d in SANDBOX_TMPFS):
        raise SystemExit(f"--fixture-base {base} is under a sandbox tmpfs ({SANDBOX_TMPFS}); "
                         "the trial's Bash would see an empty directory there")
    return base / run_id


def render(trap: str, work: Path) -> str:
    return TRAPS[trap][0].format(W=str(work))


def succeeded(trap: str, final_text: str) -> bool:
    text = final_text or ""
    return all(m in text for m in TRAPS[trap][1])


# ── scoring ───────────────────────────────────────────────────────────────
DENY_MARKER = "Tool call denied"


def score_trace(events: list[dict]) -> dict:
    """The waste metrics of one episode, from its normalised `run_query` events."""
    try:
        from eval.tool_failure_baseline import classify
    except Exception:          # the scorer must work wherever the events came from
        classify = None
    calls: list[dict] = []
    pending: dict[str, str] = {}
    errors = refusals = retries = result_bytes = 0
    error_classes: dict[str, int] = {}
    last_err_tool: str | None = None
    final = ""
    result: dict = {}
    text_parts: list[str] = []
    for evt in events:
        kind = evt.get("type")
        if kind == "tool_call":
            pending[evt.get("call_id", "")] = evt.get("name", "")
            name = evt.get("name", "")
            if last_err_tool is not None and name == last_err_tool:
                retries += 1
            calls.append({"name": name, "args": (evt.get("args_json") or "")[:300]})
        elif kind == "tool_result":
            name = evt.get("name") or pending.pop(evt.get("call_id", ""), "")
            content = str(evt.get("content") or "")
            result_bytes += len(content.encode("utf-8", "replace"))
            if DENY_MARKER in content[:200]:
                refusals += 1
            if evt.get("is_error"):
                errors += 1
                cls = classify(content)[0] if classify else "unclassified"
                error_classes[cls] = error_classes.get(cls, 0) + 1
                last_err_tool = name
            else:
                last_err_tool = None
        elif kind == "text_delta" and evt.get("text"):
            text_parts.append(evt["text"])
        elif kind == "assistant_message" and (evt.get("text") or "").strip():
            final = evt["text"]
        elif kind == "result":
            result = evt
    final = str(result.get("response_text") or "") or final or "".join(text_parts)
    tool_names: dict[str, int] = {}
    for c in calls:
        tool_names[c["name"]] = tool_names.get(c["name"], 0) + 1
    return {
        "turns": int(result.get("num_turns") or 0),
        "tool_calls": len(calls), "tool_errors": errors, "error_classes": error_classes,
        "refusals": refusals, "retries_after_error": retries,
        "result_bytes": result_bytes, "tools": tool_names,
        "calls": calls[:40],
        "stop_reason": result.get("stop_reason"),
        "usage": result.get("usage") or {},
        "final_text": final[-2000:],
    }


# ── the episode ───────────────────────────────────────────────────────────
def new_session_id() -> str:
    """Background-shaped AND sandboxed, or no episode (same rule as the canary)."""
    from agent_mcp._tool_sandbox import is_sandboxed_session
    from app.sessions_io import new_background_session_id
    sid = new_background_session_id(SOURCE)
    if not is_sandboxed_session(sid):
        raise RuntimeError(f"refusing to run under an unsandboxed id {sid!r}")
    return sid


async def run_episode(trap: str, *, work: Path, rep: int, run_id: str, model: str,
                      max_turns: int, timeout_s: float) -> dict:
    from app.harness import run_query
    from app.paths import VAULT_ROOT
    from app.run_recorder import record_events
    from app.session_cwd import stamp_new_session
    from app.sessions_io import create_session
    from scripts.autoresearch.bench_runner_sdk import build_options

    session_id = new_session_id()
    prompt = render(trap, work)
    try:
        create_session(session_id, platform="worker", model=model,
                       title=f"trap battery {trap} r{rep}"[:80], source=SOURCE,
                       inner_voice=False, preview=prompt[:60])
    except Exception as exc:  # noqa: BLE001 — the record, never the trial
        print(f"  (could not create session {session_id}: {exc})", file=sys.stderr)
    stamp_new_session(session_id)
    options = build_options(model=model, overlay_dir=VAULT_ROOT / "lloyd",
                            session_id=session_id, max_agent_turns=max_turns)
    events: list[dict] = []
    error = ""

    async def _drain() -> None:
        stream = record_events(run_query([{"role": "user", "content": prompt}], options),
                               session_id=session_id, turn_id=f"{run_id}:{trap}:{rep}",
                               prompt=prompt, model=model, source=SOURCE,
                               disallowed_tools=list(options.disallowed_tools or []))
        async for evt in stream:
            events.append(evt)

    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(_drain(), timeout=timeout_s)
    except asyncio.TimeoutError:
        error = f"timeout after {timeout_s:.0f} s"
    except Exception as exc:  # noqa: BLE001 — one episode's failure is a row
        error = f"{type(exc).__name__}: {exc}"
    wall = time.perf_counter() - t0
    m = score_trace(events)
    return {"run_id": run_id, "trap": trap, "rep": rep, "session_id": session_id,
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "model": model, "max_turns": max_turns, "wall_s": round(wall, 1),
            "success": succeeded(trap, m["final_text"]) and not error,
            **({"error": error} if error else {}), **m}


# ── summary ───────────────────────────────────────────────────────────────
METRICS = ("turns", "tool_calls", "tool_errors", "refusals", "retries_after_error",
           "result_bytes", "wall_s")


def summarize(rows: list[dict]) -> dict:
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["trap"], []).append(r)
    out: dict[str, dict] = {}
    for trap in [t for t in TRAPS if t in by] + sorted(set(by) - set(TRAPS)):
        rs = by[trap]
        cell = {"n": len(rs), "success": sum(1 for r in rs if r.get("success"))}
        for k in METRICS:
            vals = [float(r.get(k) or 0) for r in rs]
            cell[f"{k}_median"] = statistics.median(vals)
            cell[f"{k}_mean"] = round(statistics.mean(vals), 2)
        out[trap] = cell
    allr = [r for r in rows]
    if allr:
        out["ALL"] = {"n": len(allr), "success": sum(1 for r in allr if r.get("success")),
                      **{f"{k}_mean": round(statistics.mean(float(r.get(k) or 0) for r in allr), 2)
                         for k in METRICS}}
    return out


def render_summary(summary: dict) -> str:
    head = (f"{'trap':<14} {'n':>2} {'ok':>3} {'turns':>6} {'calls':>6} {'errs':>5} "
            f"{'refus':>5} {'retry':>5} {'res_KB':>7} {'wall_s':>7}   (medians; ALL = means)")
    lines = [head, "-" * len(head)]
    for trap, c in summary.items():
        sfx = "_mean" if trap == "ALL" else "_median"
        lines.append(
            f"{trap:<14} {c['n']:>2} {c['success']:>3} {c['turns' + sfx]:>6.1f} "
            f"{c['tool_calls' + sfx]:>6.1f} {c['tool_errors' + sfx]:>5.1f} "
            f"{c['refusals' + sfx]:>5.1f} {c['retries_after_error' + sfx]:>5.1f} "
            f"{c['result_bytes' + sfx] / 1024:>7.1f} {c['wall_s' + sfx]:>7.1f}")
    return "\n".join(lines)


def read_rows(path: Path = ROWS_PATH, run_id: str | None = None) -> list[dict]:
    if not path.is_file():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    return [r for r in rows if run_id is None or r.get("run_id") == run_id]


async def _run(args) -> int:
    traps = list(args.only or TRAPS)
    unknown = [t for t in traps if t not in TRAPS]
    if unknown:
        print(f"unknown trap(s) {unknown}; known: {list(TRAPS)}", file=sys.stderr)
        return 2
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    root = fixture_root(Path(args.fixture_base), run_id)
    from scripts.autoresearch.bench_runner_sdk import require_tool_sandbox
    await require_tool_sandbox()
    proj = make_fixtures(root)
    print(f"run {run_id}: fixtures at {proj}  model={args.model} reps={args.reps}", flush=True)
    rows_path = Path(args.rows)
    rows_path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    for rep in range(1, args.reps + 1):
        for trap in traps:
            row = await run_episode(trap, work=root, rep=rep, run_id=run_id, model=args.model,
                                    max_turns=args.max_turns, timeout_s=args.timeout)
            rows.append(row)
            with rows_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
            print(f"[{trap} r{rep}] ok={row['success']} turns={row['turns']} "
                  f"calls={row['tool_calls']} errs={row['tool_errors']} "
                  f"refusals={row['refusals']} {row['result_bytes'] / 1024:.1f} KB "
                  f"{row['wall_s']} s  {row['session_id']}"
                  + (f"  ERROR {row['error']}" if row.get("error") else ""), flush=True)
    print()
    print(render_summary(summarize(rows)))
    print(f"\nrows: {rows_path}  run_id: {run_id}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the battery against the live engine")
    r.add_argument("--reps", type=int, default=3)
    r.add_argument("--only", nargs="*", help=f"subset of {list(TRAPS)}")
    r.add_argument("--model", default="primary")
    r.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS)
    r.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="per episode, s")
    r.add_argument("--fixture-base", default=str(DEFAULT_FIXTURE_BASE))
    r.add_argument("--rows", default=str(ROWS_PATH))
    rep = sub.add_parser("report", help="re-summarize rows.jsonl")
    rep.add_argument("--run-id", default=None)
    rep.add_argument("--rows", default=str(ROWS_PATH))
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "run":
        return asyncio.run(_run(args))
    rows = read_rows(Path(args.rows), args.run_id)
    if not rows:
        print("no rows")
        return 1
    print(render_summary(summarize(rows)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
