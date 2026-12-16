"""The #4973 multi-file-edit corpus and the paired arm run that prices it (#5114).

#4973 shipped `Edit`'s batched `edits` property and advertised it in the catalog at
a measured cost of 82 tokens (22,577 of a ceiling then raised to 22,600 by
`fce4e1450`). The claim it was sold on — median turns per task down at least 30%
with pass rate flat — was never measured, and the observational figure left behind
(230 batched calls in live traffic, iterations-per-edited-file 3.351 to 2.8356) is
confounded: it compares turns across traffic that was not the same work. This module
builds the comparison that was owed.

**What an arm is.** Both arms run the same card through the same runtime with the
same model and prompt. `advertised` is the shipped catalog: `Edit` offered with its
`edits` property, so the schema tells the model it may batch. `withheld` removes
exactly that property from the advertised JSON Schema — the tool stays in the
catalog, stays dispatchable, and its single-pair `old_string`/`new_string` form stays
valid, because `Edit` requires only `file_path`. Nothing else differs: no
description change, no policy sentence, no extra tool. That narrowness is the point.
A model that batches under `advertised` and not under `withheld` is batching because
the schema offered it, and a model that batches under both says the field is buying
nothing but catalog tokens.

Withholding a property is not a flag that existed. `app/harness/tool_schema.py`
offered two suppressions before this round — remove the tool (`disallowed`, which
measures reachability, separated out by #3997), or blank the description (#3997,
whose own docstring records that it leaves an intact schema). Neither can say "this
field is not offered", and putting the field in the schema while writing in the
description that it is off measures nothing at all, because the schema still
promises it. So the withheld arm is new code at the one MCP→OpenAI seam
(`build_tool_list` ← `RunOptions.withhold_schema_properties` ← `loop.py`), reached
through `run_trial(edit_batch_arm=…)` and witnessed per trial rather than asserted
by the caller.

**Why the cards live in the repo and what that cost.** `load_bench_tasks` globs
`*.md` one level deep inside `cfg.paths.bench_dir`, so `eval/edit_batching/tasks/`
is invisible to the runner — which is why the runner now takes `--corpus-dir`
(`resolve_corpus_tasks`, in `bench_runner_sdk.py`). A corpus outside the vault's
bench directory is also a directory of rubrics the read deny did not know about, so
naming one registers it with `app.harness.bench_corpus` before a task is loaded from
it. Both halves move together or the flag reopens the leak #651 closed.

**Why the cards need a path they did not used to need.** Every writes-scoped card
admitted before this one wrote through a tool that resolves the fixture's environment
by itself — `vault_write`, `memory_add`, `fact_add`, `backlog_write_task`. Those
cards never needed to know where their disposable copy lived. `Edit` is a different
animal: it takes the path as an argument and resolves it as given, so a card whose
hunks live in the copy has to state where the copy is. `{fixture_root}` is that
statement, substituted by `render_fixture_prompt` after the copy exists and before
the prompt reaches the model. The card's files are seeded into the copy from
`eval/edit_batching/seeds/<task_id>/` by `seed_edit_batching_fixture`, so every
trial of every arm starts from the same bytes — a card whose target file was written
by the previous trial's edit is a card that measures a different task on its second
arm.

**Nothing here decides the ruling.** The >=30% figure is the decision rule #5114
publishes numbers for; the keep-vs-retire call on the arm's 82 catalog tokens is
owed-check's, made from the published row. This module reports medians, pass rates,
and — if the box cannot run the arms — the reason, in the row, rather than passing
the confounded observational figure off as a paired result.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import statistics
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

#: The checkout this module was imported from. Card `seeds:` and card
#: `side_effect_checks:` are both repo-relative for the same reason every other
#: bench path is: the gate runs a worktree, and a check that resolved against
#: `~/lloyd` would grade the round's cards against the running system's scripts.
REPO_ROOT = Path(__file__).resolve().parents[2]

TASKS_DIR = REPO_ROOT / "eval" / "edit_batching" / "tasks"
SEEDS_DIR = REPO_ROOT / "eval" / "edit_batching" / "seeds"

#: The answer key's file name, and the directory it is staged into for a trial.
#: See `seed_edit_batching_fixture`: the key has to be readable by the verifier and
#: unreadable by the model, and those two statements are only compatible if the file
#: is not in the workspace it is graded on.
KEY_FILE_NAME = "expected.txt"
GRADING_DIR_NAME = ".edit_batching_grading"
MEASURE_DIR = REPO_ROOT / "eval" / "measurements"

#: Where a card's seeded files land inside the trial's copy, and the only directory
#: the checker reads. One fixed name rather than a card-chosen one so a card cannot
#: point the seeder at a path that shadows a real file in the copied vault.
SEED_DIR_NAME = "edit_batching"

#: The one placeholder a card may use. See the module docstring for why the file
#: tools need an address and the stateful tools never did.
EB_FIXTURE_TOKEN = "{fixture_root}"

EDIT_BATCH_TOOL = "Edit"
WITHHELD_PROPERTY = "edits"

ARM_ADVERTISED = "advertised"
ARM_WITHHELD = "withheld"
#: Order matters: `advertised` is the baseline and the arm the suite must be able to
#: reproduce byte-for-byte, so a reader comparing the two reads the delta as
#: withheld-minus-advertised without having to check which way the round numbered them.
EDIT_BATCH_ARMS = (ARM_ADVERTISED, ARM_WITHHELD)

#: The whole definition of each arm: the top-level schema properties it removes.
ARM_WITHHELD_PROPERTIES: dict[str, tuple[str, ...]] = {
    ARM_ADVERTISED: (),
    ARM_WITHHELD: (WITHHELD_PROPERTY,),
}

ROW_SCHEMA = "edit-batching-bench/1"


# ---------------------------------------------------------------------------
# Arms
# ---------------------------------------------------------------------------


def resolve_edit_batch_arm(arm: Any) -> tuple[str, dict[str, tuple[str, ...]]]:
    """Validate an arm name and return `(arm, the withhold map for build_options)`.

    Raises rather than defaulting. An unrecognised spelling that fell through to
    `advertised` would produce two identical arms and a clean-looking comparison of
    nothing — the failure mode this whole module exists to avoid, and the reason the
    empty arm is spelled `{Edit: ()}` instead of `{}`: the map says which tool was
    considered either way, so a later reader can tell "considered and withheld
    nothing" from "never got the name right".
    """
    key = str(arm if arm is not None else ARM_ADVERTISED)
    if key not in ARM_WITHHELD_PROPERTIES:
        raise ValueError(
            f"unknown edit-batching arm {arm!r}; expected one of "
            + ", ".join(EDIT_BATCH_ARMS))
    return key, {EDIT_BATCH_TOOL: ARM_WITHHELD_PROPERTIES[key]}


def find_advertised_entry(captured_tools: list[dict[str, Any]],
                          name: str = EDIT_BATCH_TOOL) -> dict[str, Any] | None:
    """The advertised catalog entry for `name`, in either spelling, or None."""
    wanted = {name, f"mcp__lloyd-mcp__{name}"}
    for entry in captured_tools or []:
        if (entry.get("function") or {}).get("name") in wanted:
            return entry
    return None


def edit_schema_witness(captured_tools: list[dict[str, Any]]) -> dict[str, Any]:
    """What the catalog really offered for `Edit`, read off the captured array.

    `run_trial`'s arm record composes this with the arm it was *asked* for, and the
    pair is the point: an arm that silently did not take — a renamed property, a
    catalog built somewhere else, a tool that never reached discovery — shows up as
    `advertised_property_present: true` on the withheld arm instead of being
    reported as a comparison of two arms that were identical in every field. This
    is #3997's witness rule applied one level deeper: the record is built from the
    array the loop filled, never from the argument.
    """
    entry = find_advertised_entry(captured_tools)
    if entry is None:
        return {"edit_advertised": False, "advertised_property_present": None,
                "advertised_properties": []}
    params = (entry.get("function") or {}).get("parameters") or {}
    props = params.get("properties") or {}
    return {"edit_advertised": True,
            "advertised_property_present": WITHHELD_PROPERTY in props,
            "advertised_properties": sorted(str(k) for k in props)}


def catalog_schema_bytes(entries: list[dict[str, Any]],
                         name: str = EDIT_BATCH_TOOL) -> int:
    """Serialized size of one tool's advertised entry — the arm's catalog price.

    Bytes, deliberately, not tokens: the 82-token figure #4973 paid for is
    tiktoken-over-the-whole-catalog arithmetic that `app/` does elsewhere, and this
    helper's job is only to say which of two entries is smaller and by how much. The
    claim it supports is "the withheld arm costs strictly less catalog space than the
    advertised one", which is a comparison and not a token count.
    """
    entry = find_advertised_entry(entries, name)
    if entry is None:
        return 0
    return len(json.dumps(entry, sort_keys=True).encode("utf-8"))


# ---------------------------------------------------------------------------
# Fixtures: seeds and the address the card needs
# ---------------------------------------------------------------------------


def seed_edit_batching_fixture(task: dict[str, Any], fixture: Any, *,
                               repo_root: Path | str = REPO_ROOT) -> list[str]:
    """Copy the card's `seeds:` directory into the trial's copy; return its file list.

    Every arm has to start from the same bytes. Without seeding, the first trial to
    touch a copy would edit a file its card only described, and the second arm's
    trial would find it already changed — an `old_string` that no longer matches is
    not a batching failure, it is a broken instrument, and it would land in the
    median either way.

    Refuses to write anywhere but a copy: the vault root this process resolves is the
    live one, and a helper whose only guard was "the caller passed a fixture" is a
    helper that edits Alan's vault the first time a caller is confused.
    """
    rel = task.get("seeds")
    if not rel:
        return []
    from app.paths import VAULT_ROOT
    vault = Path(fixture.vault).resolve()
    if vault == Path(VAULT_ROOT).resolve():
        raise RuntimeError(
            f"refusing to seed {vault}: it is the live vault, and a card's seeds "
            "belong in a disposable copy (#5114)")
    src = (Path(repo_root) / str(rel)).resolve()
    if not src.is_dir():
        raise FileNotFoundError(
            f"card {task.get('id')} declares seeds at {src}, which is not a directory")
    dst = vault / SEED_DIR_NAME
    shutil.copytree(src, dst, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns(KEY_FILE_NAME))
    # The answer key travels with the trial but never lands where the trial can look.
    # Copying it in beside the files to edit was the leak: the card's own prompt names
    # `{fixture_root}/edit_batching`, so `cat expected.txt` from the workspace cost the
    # model no discovery at all, and the KEEP_ME canary that exists to fail a wholesale
    # `Write` would have been graded against a text the model had just read. It goes
    # into a sibling directory registered as a grading-corpus root, which is the one
    # mechanism on this box that refuses a model's Read/Grep/Bash by path — the sandbox
    # itself denies writes outside the copy, not reads inside it. The verifier is
    # unaffected: `bench_side_effects.run_verifiers` is a harness-side subprocess and
    # never passes the tool layer.
    key = src / KEY_FILE_NAME
    if key.is_file():
        grading = vault / GRADING_DIR_NAME
        grading.mkdir(parents=True, exist_ok=True)
        shutil.copy2(key, grading / KEY_FILE_NAME)
        from app.harness import bench_corpus
        bench_corpus.register_corpus_root(str(grading))
    return sorted(str(p.relative_to(dst)) for p in dst.rglob("*") if p.is_file())


def render_fixture_prompt(prompt: str, fixture: Any) -> str:
    """Replace `{fixture_root}` with the copy's vault directory."""
    return prompt.replace(EB_FIXTURE_TOKEN, str(Path(fixture.vault).resolve()))


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def median_of(values: list[float]) -> float | None:
    """Median as a plain float, or None for no data — a JSON row must not carry NaN."""
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return None
    return round(float(statistics.median(vals)), 4)


def aggregate(rows: list[dict[str, Any]], arms: tuple[str, ...] = EDIT_BATCH_ARMS,
              ) -> dict[str, Any]:
    """Median turns and pass rate per arm, plus the paired deltas, from trial rows.

    A trial that never dispatched (a refused boot, an engine error) is counted in
    `trials_not_scored` and excluded from both medians, so a run where every arm's
    engine failed reports two empty medians and a count rather than a spurious 0-turn
    win for whichever arm errored first.
    """
    out: dict[str, Any] = {}
    for arm in arms:
        arm_rows = [r for r in rows if r.get("arm") == arm]
        scored = [r for r in arm_rows if r.get("scored")]
        out[arm] = {
            "trials": len(arm_rows),
            "trials_scored": len(scored),
            "trials_not_scored": len(arm_rows) - len(scored),
            "median_turns": median_of([r.get("turns") for r in scored]),
            "mean_turns": (round(sum(r["turns"] for r in scored) / len(scored), 4)
                           if scored else None),
            "pass_rate": (round(sum(1 for r in scored if r.get("passed")) / len(scored), 4)
                          if scored else None),
            "statuses": {s: sum(1 for r in arm_rows if r.get("status") == s)
                         for s in sorted({str(r.get("status")) for r in arm_rows})},
        }
    base, other = (out.get(ARM_ADVERTISED), out.get(ARM_WITHHELD))
    paired: dict[str, Any] = {"decision_rule": (
        "#5114's rule: keep the batched arm if median turns per task fall by >=30% "
        "with pass rate flat. Stated here so the row carries the rule it was "
        "measured against; the keep-vs-retire ruling on the arm's 82 catalog tokens "
        "is owed-check's, not this round's.")}
    if base and other and base.get("median_turns") and other.get("median_turns") is not None:
        b, o = float(base["median_turns"]), float(other["median_turns"])
        paired["median_turns_advertised"] = b
        paired["median_turns_withheld"] = o
        # Two conventions sit side by side here on purpose, and #5259 is the round that
        # says so. `median_turns_change_pct` is the ADVERTISED arm's change against
        # itself — an advertised denominator, which is how the three committed rows came
        # to store 25.0 for 4.0 against 5.0 and why they keep it. The marker below is
        # something else: the ≥30% of `decision_rule` above, a reduction measured against
        # the WITHHELD baseline, because a lower advertised median is the win. Dividing
        # that same difference by the advertised median instead, as this line did until
        # #5259, measures the WITHHELD arm's reduction and reports the batched arm losing
        # 67% (advertised 5.0 / withheld 3.0) as having hit its target. Every committed
        # row stays `false` either way — see tests/test_edit_batching_bench_row.py — so
        # this is a corrected figure, not a re-routed verdict.
        paired["median_turns_change_pct"] = round((o - b) / b * 100.0, 2)
        paired["meets_30pct_reduction"] = bool(o > 0 and (b - o) / o <= -0.30)
        if base.get("pass_rate") is not None and other.get("pass_rate") is not None:
            paired["pass_rate_delta"] = round(other["pass_rate"] - base["pass_rate"], 4)
            paired["pass_rate_flat"] = abs(other["pass_rate"] - base["pass_rate"]) <= 0.05
    else:
        paired["median_turns_change_pct"] = None
        paired["meets_30pct_reduction"] = None
        paired["note"] = ("one or both arms produced no scored trial, so the paired "
                          "delta is undefined rather than zero")
    out["paired"] = paired
    return out


def row_path_for(date_iso: str, measure_dir: Path | str = MEASURE_DIR) -> Path:
    return Path(measure_dir) / f"edit-batching-bench-{date_iso}.jsonl"


def write_row(row: dict[str, Any], path: Path | str) -> Path:
    """Append one JSONL line. The file is committed; `*.json` is not (.gitignore:42)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")
    return p


def repo_commit() -> str:
    try:
        return subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:  # noqa: BLE001 — a row that cannot name its commit says so
        return ""


# ---------------------------------------------------------------------------
# The paired run
# ---------------------------------------------------------------------------


def boot_card_child(task: dict[str, Any], *, round_id: str = "edit-batching"):
    """Build a copy of the card's declared scopes and boot a fixture-rooted aggregator.

    The 12 lines #3403 and #4163 already define (`build_fixture` → `spawn` → the
    `writes_child` bundle), reused rather than reinvented: `run_trial` proves a
    `writes:` trial is isolated by asking the process that will EXECUTE the write, and
    the supervised aggregator answers for the house, so a card that needs an `Edit`
    to land needs a child booted on a copy to answer for it instead. Raises are the
    caller's to turn into an unscored row that names them.
    """
    from app.paths import VAULT_ROOT
    from .bench_fixture import build_fixture, declared_scopes, new_trial_id
    from .bench_runner_sdk import child_mcp_servers, state_url_of
    from .bench_spawner import auth_headers, spawn
    from .run_round import writes_fixture_source

    scopes = declared_scopes(task)
    if not scopes:
        raise ValueError(f"card {task.get('id')} declares no `writes:` scope")
    src_data, fixtures_parent = writes_fixture_source()
    fixture = build_fixture(trial_id=new_trial_id(str(task.get("id"))), writes=scopes,
                            vault=VAULT_ROOT, data_root=src_data,
                            fixtures_parent=fixtures_parent)
    try:
        handle = spawn(fixture_root=fixture, scopes=scopes)
    except BaseException:
        fixture.cleanup()
        raise
    url = handle.url + "/mcp"
    return {"handle": handle, "fixture": fixture, "scopes": scopes,
            "state_url": state_url_of(url),
            "mcp_servers": child_mcp_servers(url, auth_headers(handle.env))}


async def run_paired(*, tasks: list[dict[str, Any]], model: str,
                     arms: tuple[str, ...] = EDIT_BATCH_ARMS, trials: int = 1,
                     base_url: str = "", per_task_timeout: int = 600,
                     max_agent_turns: int = 40,
                     on_row: Callable[[dict[str, Any]], None] | None = None,
                     ) -> list[dict[str, Any]]:
    """Every (card × arm × trial) through `run_trial`; trial rows out, in order.

    Serial by construction. Each trial owns a disposable copy and a child aggregator
    on a loopback port, and the measurement is a within-card comparison, so the only
    thing concurrency could buy is two children contending for the same engine while
    the medians get noisier.
    """
    from .bench_runner_sdk import run_trial
    import tempfile

    overlay = Path(tempfile.mkdtemp(prefix="edit_batching_overlay_"))
    rows: list[dict[str, Any]] = []
    for task in tasks:
        for arm in arms:
            for i in range(max(1, trials)):
                row: dict[str, Any] = {"task_id": task.get("id"), "arm": arm,
                                       "trial": i, "scored": False,
                                       "turns": None, "passed": False,
                                       "status": "", "error": "", "duration_seconds": None,
                                       "edit_batch_arm": None, "side_effect_checks": []}
                child: dict[str, Any] | None = None
                try:
                    child = boot_card_child(task)
                    seeded = seed_edit_batching_fixture(task, child["fixture"])
                    row["seeded_files"] = seeded
                    trace = await run_trial(
                        task, f"editbatch-{arm}", overlay, model,
                        per_task_timeout=per_task_timeout,
                        max_agent_turns=max_agent_turns, base_url=base_url,
                        writes_child={"fixture_dir": child["fixture"].root,
                                      "state_url": child["state_url"],
                                      "mcp_servers": child["mcp_servers"]},
                        edit_batch_arm=arm)
                    row["status"] = str(trace.get("status") or "")
                    row["turns"] = trace.get("turns")
                    row["duration_seconds"] = trace.get("duration_seconds")
                    row["edit_batch_arm"] = trace.get("edit_batch_arm")
                    row["tool_visibility"] = trace.get("tool_visibility")
                    row["side_effect_checks"] = trace.get("side_effect_checks") or []
                    row["denied_call_count"] = len(trace.get("denied_calls") or [])
                    row["error"] = str(trace.get("error") or "")
                    reward = trace.get("side_effect_reward")
                    # A card's pass is the copy's state, not the reply: the reward
                    # comes from `run_verifiers` and is 0.0 when a check is missing,
                    # so a card with no check can never pass and a suite can never go
                    # silently green.
                    row["passed"] = bool(reward)
                    row["scored"] = bool(str(row["status"]) in {"success", "max_turns",
                                                                "timeout", "completed"})
                except Exception as exc:  # noqa: BLE001 — an unscored row names the cause
                    row["status"] = "not_run"
                    row["error"] = f"{type(exc).__name__}: {exc}"[:400]
                finally:
                    if child is not None:
                        try:
                            child["handle"].stop()
                        except Exception:  # noqa: BLE001 — the row is already recorded
                            pass
                        child["fixture"].cleanup()
                    rows.append(row)
                    if on_row is not None:
                        on_row(row)
    rows.sort(key=lambda r: (str(r["task_id"]), str(r["arm"]), r["trial"]))
    return rows


def build_row(tasks: list[dict[str, Any]], trial_rows: list[dict[str, Any]], *,
              model: str, base_url: str, arms: tuple[str, ...],
              trials: int, run_error: str = "") -> dict[str, Any]:
    """The one published row: per-arm medians and pass rates, the paired delta, the run.

    No live baseline field is invented here. The 2026-12-11 figures #5114 quotes (230
    batched calls, 168 applied, 62 refused, 2.8356 iterations per edited file) have no
    committed source — `scripts/context_cost/edit_granularity.py` records no batched
    applied/refused counters — so `live_baseline` states that plainly instead of
    restating numbers this run did not produce.
    """
    return {
        "schema": ROW_SCHEMA,
        "date": time.strftime("%Y-%m-%d"),
        "measured_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "repo_commit": repo_commit(),
        "model": model,
        "base_url": base_url,
        "corpus": str(tasks and Path(str((tasks[0].get("_path") or TASKS_DIR))).parent),
        "cards": [str(t.get("id")) for t in tasks],
        "arms": list(arms),
        "trials_per_arm_per_card": trials,
        "requires_runtime": all(bool(t.get("requires_runtime")) for t in tasks),
        "results": aggregate(trial_rows, arms),
        "trials": [{k: r.get(k) for k in
                    ("task_id", "arm", "trial", "status", "scored", "turns", "passed",
                     "duration_seconds", "error", "edit_batch_arm",
                     "denied_call_count", "side_effect_checks")}
                   for r in trial_rows],
        "run_error": run_error,
        "live_baseline": {
            "carried": False,
            "reason": ("230 batched calls / 168 applied / 62 refused / "
                       "iterations-per-edited-file 2.8356 are quoted by #5114 with no "
                       "committed source: `scripts/context_cost/edit_granularity.py` "
                       "records no batched applied/refused counters, and the only "
                       "committed row (edit-granularity-2026-12-07.jsonl) carries "
                       "singleton_share 0.9741 and mean_iterations_per_edited_file "
                       "3.351 with no batched-call counters. Re-deriving them needs "
                       "new counters over post-landing traffic, which is owed."),
        },
    }


def cli(argv: list[str] | None = None) -> int:
    """Run the paired bench and append the row. `--dry-run` proves the plan alone."""
    import argparse

    from .bench_runner_sdk import resolve_corpus_tasks
    from .common import load_config

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--corpus-dir", default=str(TASKS_DIR))
    ap.add_argument("--arms", default=",".join(EDIT_BATCH_ARMS))
    ap.add_argument("--trials", type=int, default=1)
    ap.add_argument("--model", default=None)
    ap.add_argument("--base-url", default="")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--max-turns", type=int, default=40)
    ap.add_argument("--out", default=None, help="JSONL to append to")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    cfg = load_config()
    tasks = resolve_corpus_tasks(cfg, [args.corpus_dir])
    arms = tuple(a.strip() for a in args.arms.split(",") if a.strip())
    for a in arms:
        resolve_edit_batch_arm(a)
    print(f"corpus: {args.corpus_dir}\ncards: {len(tasks)}\narms: {arms}\n"
          f"trials/arm/card: {args.trials}")
    for t in tasks:
        print(f"  {t.get('id')}: requires_runtime={bool(t.get('requires_runtime'))} "
              f"writes={t.get('writes')} seeds={t.get('seeds')} "
              f"checks={len(t.get('side_effect_checks') or [])}")
    if args.dry_run:
        return 0
    model = args.model or cfg.default_model
    run_error = ""
    try:
        trial_rows = asyncio.run(run_paired(
            tasks=tasks, model=model, arms=arms, trials=args.trials,
            base_url=args.base_url, per_task_timeout=args.timeout,
            max_agent_turns=args.max_turns,
            on_row=lambda r: print(f"  {r['task_id']} {r['arm']} #{r['trial']} "
                                   f"{r['status']} turns={r['turns']} pass={r['passed']}"
                                   + (f" err={r['error'][:90]}" if r['error'] else ""))))
    except Exception as exc:  # noqa: BLE001 — the reason belongs in the row
        run_error = f"{type(exc).__name__}: {exc}"
        trial_rows = []
    row = build_row(tasks, trial_rows, model=model, base_url=args.base_url,
                    arms=arms, trials=args.trials, run_error=run_error)
    out = Path(args.out) if args.out else row_path_for(row["date"])
    print(json.dumps(row["results"], indent=2, sort_keys=True))
    print(f"row -> {write_row(row, out)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
