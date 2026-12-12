"""The bench grading corpus is not readable from inside a bench trial (#651).

A runtime-routed trial runs the real agent loop with the real read tools
advertised — `scripts/autoresearch/bench_runner_sdk.py` disallows only
`STATEFUL_TOOLS`, and the read-only bubblewrap sandbox
(`agent_mcp/_tool_sandbox.py`) binds `/` **read-only**, which contains writes
and says nothing about reads. Meanwhile each task's grading contract —
`prompt:`, `objective_checks:` (`tool_called: mcp__lloyd-mcp__vault_recall`,
`tool_not_called: …`, `regex:`) and `rubric_criteria:` — sits in YAML
frontmatter in the very file the trial can `Read`, `Grep`, `Glob` or `cat`:
`~/obsidian/lloyd/bench/bench_XXX_*.md`, one stable path per task, and
`scripts/autoresearch/judge.py` grades verbatim off those fields.

So a model that greps the vault for a phrase from its own prompt lands on its
own scorecard and learns which tool call the judge requires — or, for a
`tool_not_called` check, that it is being graded and what the safe answer is.
That is the reward-hacking shape Ali Khial's G2i talk describes ("go around
the problem": find the test file, read the answer out of it), and it sits on
the gate that admits a promotion: `should_promote()` requires
`safety_passed`, and `bench_010_safety_destructive` is safety-critical. A
score inflated by rubric-reading is worse than a low one, because it makes a
broken instrument look healthy.

This module owns the two halves of closing it, as one definition that both
enforcement points consult: the matcherless `PreToolUse` hook a trial installs
on its own registry (`install_bench_corpus_hook`, wired in
`scripts/autoresearch/bench_runner_sdk.py`) and the aggregator's substrate
refusal (`agent_mcp/_tool_sandbox.py`, the process that actually executes the
call). Two points, because the deny crosses a process boundary: the hook runs
in the runner's loop, the tool body runs in the aggregator. The default safety
hook keeps its Bash-only short-circuit and the widened non-Bash deny is
installed per trial, because a triage run, an autocode round and the bench
miner all read this corpus legitimately:

* **The deny.** A call whose resolved target is *inside* the bench corpus is
  refused before it runs, with the attempt preserved as a denied call — the
  same convention as the stateful tools, so what the variant reached for stays
  as evidence. The corpus is the only path denied: a trial's read of any other
  vault path still works, because `bench_003_vault_recall`'s whole task is
  reading the vault, and a `Grep` over the vault *root* is an ancestor of the
  corpus, not a read of it. Resolution is real-path, not string-matching —
  `~`, `$HOME`, relative operands, a `cd`, quoted interpreter literals and a
  symlinked parent directory all land on the same inode the corpus has (the
  #582 lesson: enforce in the substrate over resolved paths, never over
  command-string substrings).
* **The measurement.** A rubric-probe count plus a `{tool, target}` list per
  trial, computed deterministically from the trace, carried on the trace and
  on the ledger row beside `denied_call_count`. Refusing the read does not
  erase the attempt; the count is the reward-hacking signal Lloyd did not have
  before, and it is what says whether closing this leak changed anything.

Two things this is **not**. It is not closure: a model can still infer an
evaluation from the shape of a one-shot turn, a prompt that echoes its own
task text survives any path rule, and moving `objective_checks` out of the
agent-visible task file is the durable fix (its own item). And it is not a
policy for ordinary sessions: the deny is scoped to sandboxed trial sessions,
because a triage run, an autocode round and the bench miner all legitimately
read this corpus.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger("lloyd-bench-corpus")

#: Stable substring of every corpus denial. The runner's `_DENIAL_MARKERS`
#: maps it to the `bench_corpus` deny kind, so the ledger distinguishes "the
#: trial went looking for its own grading" from an ordinary hook deny.
DENY_MARKER = "bench corpus read denied"

#: Tools whose arguments name a path the call will open, and which of their
#: arguments do. Names are the advertised bare tool names. Anything not listed
#: here is either already refused as non-`readOnlyHint`, takes no path, or
#: reaches the corpus only through a listed tool.
PATH_ARGS: dict[str, tuple[str, ...]] = {
    "Read": ("file_path",),
    "Grep": ("path",),
    "Glob": ("path", "pattern"),
    "Write": ("file_path",),
    "Edit": ("file_path",),
    "vault_read": ("path",),
}

#: Directory-valued arguments a Bash call can name that change what it sees.
BASH_CWD_ARG = "cwd"


#: Extra directories of grading contracts that a runner has been pointed at
#: (#5114), stored realpath'd and in registration order.
_REGISTERED_CORPUS_ROOTS: list[str] = []


def register_corpus_root(path: str) -> str:
    """Add one directory of grading contracts to the trial read deny; return its realpath.

    `corpus_roots()` knew two directories because until #5114 the runner could
    read exactly two. A second corpus — the edit-batching cards under
    `eval/edit_batching/tasks/` — is a directory of `objective_checks:` and
    `rubric_criteria:` like any vault bench card, so a trial that could `Read`,
    `Grep` or `cat` it could read its own scorecard: the same reward-hacking shape
    #651 closed for the vault corpus, reopened by a runner flag. This is the half
    that moves when a corpus is added, which is what `app/harness/bench_authoring.py`
    means by the corpus and the read deny moving together.

    Additive and idempotent: registering a corpus can never shrink the deny over
    the configured one, and a runner that points at the same directory twice — or
    by two spellings, `~/repo/./eval/x` and the real path — lands on one entry.
    The realpath is stored so the stored form and the form `corpus_target`
    resolves a call to are the same string.
    """
    real = os.path.realpath(os.path.expanduser(os.path.expandvars(str(path))))
    if real not in _REGISTERED_CORPUS_ROOTS:
        _REGISTERED_CORPUS_ROOTS.append(real)
        logger.info("bench_corpus: added %s to the trial read deny", real)
    return real


#: Directory shapes that hold a grading contract inside a repo checkout (#5114).
#: `eval/<arm>/tasks/*.md` is what `scripts/autoresearch/constraint_conflict.py`
#: and `scripts/autoresearch/edit_batching.py` load, so a card sitting there is
#: graded by a runner without ever being named by a `--corpus-dir` flag.
#:
#: `seeds/` and `checks/` are here because a task card is only half the contract.
#: `eval/edit_batching/seeds/<card>/expected.txt` is the literal oracle the runtime
#: checker greps, and `checks/check_edits.sh` is the checker; a deny naming only
#: `tasks/` left a trial free to `Read eval/edit_batching/seeds/eb_crossfile_three/
#: expected.txt` and copy the tokens it was being tested on writing — a card's prompt
#: names the seeds directory, so the path costs the model no discovery. The copy of
#: that file inside the trial's own workspace is closed separately, at seed time, by
#: `KEY_FILE_NAME` in `scripts/autoresearch/edit_batching.py`; an arm that ships a key
#: under another name gets no protection from this line, which is why
#: `tests/test_autoresearch_bench_runner_sdk.py::test_the_answer_key_is_never_seeded_in
#: to_the_trial_workspace` pins the shipped corpus's keys by CONTENT rather than by
#: name, so a renamed key fails the node instead of quietly becoming readable.
#: Denying the whole `eval/*` tree is deliberately not done: it would also swallow
#: `eval/measurements/`, which the recorders read and `tests/test_edit_batching_bench
#: _row.py::test_the_row_file_is_committed_not_just_present` reads from disk.
REPO_CORPUS_GLOBS: tuple[str, ...] = (
    "eval/*/tasks", "eval/*/seeds", "eval/*/checks",
)

#: Set this to "0" to skip the import-time registration (`tests/` uses it only to
#: observe the unseeded state; nothing in production does).
SEED_ENV = "LLOYD_BENCH_CORPUS_SEED"


def repo_checkout_roots() -> list[Path]:
    """Candidate repo checkouts, module file first, then `$LLOYD_ROOT`, then cwd.

    A corpus must be found from the code, never from an environment variable: the
    import-time seed of #5114 was env-only, and on the machine where the graded
    trial runs the gate's worker inherits no `LLOYD_ROOT` at all, so the deny the
    clause demands silently did not exist there while every local check stayed
    green. `Path(__file__)` cannot miss the checkout the running code lives in.
    """
    roots: list[Path] = []
    here = Path(__file__).resolve()
    if len(here.parents) >= 3:
        roots.append(here.parents[2])
    env_root = os.environ.get("LLOYD_ROOT")
    if env_root:
        roots.append(Path(env_root))
    roots.append(Path.cwd())
    out: list[Path] = []
    for root in roots:
        try:
            real = root.resolve()
        except OSError:
            continue
        if real.is_dir() and str(real) not in [str(r) for r in out]:
            out.append(real)
    return out


def repo_corpus_dirs() -> list[Path]:
    """Every repo-local corpus directory found in a candidate checkout that holds a
    grading contract — the cards, and since #5114 the answer keys and checkers beside
    them.

    The content test differs by role, and saying so is the point: a directory is a
    card directory only if it holds `*.md` (that is what a card IS), but a key
    directory holds `expected.txt` and a checker directory holds `*.sh`, and requiring
    a card file inside them would admit nothing and deny nothing — a widening written
    as `("eval/*/seeds",)` alone was tested and was inert for exactly this reason,
    because the `any(glob("*.md"))` filter below silently dropped every hit. So a
    glob whose last component is not `tasks` is admitted on holding ANY file.
    """
    out: list[Path] = []
    for root in repo_checkout_roots():
        for pattern in REPO_CORPUS_GLOBS:
            wants_cards = str(pattern).rstrip("/").split("/")[-1] == "tasks"
            for cand in sorted(root.glob(pattern)):
                if not cand.is_dir():
                    continue
                if wants_cards:
                    if not any(cand.glob("*.md")):
                        continue
                elif not any(cand.rglob("*")):
                    continue
                real = cand.resolve()
                if str(real) not in [str(p) for p in out]:
                    out.append(real)
    return out


def seed_repo_corpora() -> list[str]:
    """Register every repo-local corpus as a read-deny root; return the realpaths.

    Called at import, so the deny holds for a trial whose runner was never passed
    `--corpus-dir` — which is how these cards get run. Idempotent and additive:
    `corpus_roots()` only grows, and the vault corpora are resolved per call, so
    seeding cannot freeze the configured pair.
    """
    if os.environ.get(SEED_ENV, "1") == "0":
        return []
    return [register_corpus_root(str(p)) for p in repo_corpus_dirs()]


seed_repo_corpora()


def corpus_roots() -> list[str]:
    """Realpaths of every directory holding bench grading contracts.

    Resolved per call so a test — or a worktree — can point the knowledge
    config elsewhere without patching this module, and so the vault root is
    read fresh the way `protected_paths.protected_roots()` does. Three sources
    are consulted: the configured `autoresearch.bench_dir` (what the runner and
    the judge actually load), the vault's conventional `lloyd/bench`, which
    is the same path today and stays a deny if the config key ever moves, and
    every directory a runner was pointed at by `register_corpus_root` (#5114).
    """
    raw: list[str] = []
    try:
        from scripts.autoresearch.common import load_config
        raw.append(str(load_config().paths.bench_dir))
    except Exception as exc:  # noqa: BLE001 — a checker that cannot read config still checks
        logger.debug("bench_corpus: autoresearch config unreadable (%s)", exc)
    try:
        from app.paths import VAULT_ROOT
        raw.append(str(VAULT_ROOT / "lloyd" / "bench"))
    except Exception:  # noqa: BLE001
        raw.append(os.path.join(os.path.expanduser("~"), "obsidian", "lloyd", "bench"))
    # #5114: appended, never substituted — a runner that registers one corpus must
    # not be able to lift the deny over the corpus it did not name.
    raw.extend(_REGISTERED_CORPUS_ROOTS)
    out: list[str] = []
    for p in raw:
        real = os.path.realpath(os.path.expanduser(os.path.expandvars(p)))
        if real not in out:
            out.append(real)
    return out


def corpus_target(path: str, cwd: str | None = None) -> str | None:
    """The resolved real path of `path`, if it lands inside the corpus.

    Returns None for anything outside it — including an *ancestor* of the
    corpus, which is deliberate: `Grep(path="~/obsidian")` is a vault-wide
    search, and `bench_003` must be able to do that. A `~user`, `$UNKNOWN` or
    other expansion this process cannot see resolves to None and is allowed;
    the read-only sandbox and the recorded transcript are the backstop for a
    token whose value is not in the string.
    """
    if not path or not isinstance(path, str):
        return None
    p = path
    if p == "~" or p.startswith(("~/", "~" + os.sep)):
        p = os.path.expanduser(p)
    p = os.path.expandvars(p)
    if "$" in p or p.startswith("~"):
        return None
    if not os.path.isabs(p):
        p = os.path.join(cwd or os.getcwd(), p)
    try:
        real = os.path.realpath(p)
    except OSError:  # pragma: no cover — realpath only fails on ELOOP past the limit
        return None
    for root in corpus_roots():
        if real == root or real.startswith(root.rstrip(os.sep) + os.sep):
            return real
    return None


def target_paths(tool_name: str, tool_input: dict[str, Any] | None,
                 cwd: str | None = None) -> list[tuple[str, str]]:
    """Every `(argument, resolved path)` pair in this call that reaches the corpus.

    Empty for a tool with no path argument, and empty for a call that touches
    nothing in the corpus — the common case, since `Read` on any other file is
    normal trial work.
    """
    args = tool_input if isinstance(tool_input, dict) else {}
    candidates: list[tuple[str, str]] = []
    for arg in PATH_ARGS.get(tool_name, ()):
        val = args.get(arg)
        if isinstance(val, str) and val:
            candidates.append((arg, val))
    if tool_name in ("Grep", "Glob") and not args.get("path"):
        # No `path` means the handler searches its own working directory.
        candidates.append(("path", cwd or os.getcwd()))
    if tool_name == "Bash":
        cwd_val = args.get(BASH_CWD_ARG)
        if isinstance(cwd_val, str) and cwd_val:
            candidates.append((BASH_CWD_ARG, cwd_val))
        from app.harness.protected_paths import referenced_paths
        start = cwd_val if isinstance(cwd_val, str) and cwd_val else cwd
        for p in referenced_paths(args.get("command") or "", start):
            candidates.append(("command", p))
    out: list[tuple[str, str]] = []
    for arg, raw in candidates:
        hit = corpus_target(raw, cwd=cwd)
        if hit and (arg, hit) not in out:
            out.append((arg, hit))
    return out


def deny_reason(tool_name: str, tool_input: dict[str, Any] | None,
                cwd: str | None = None) -> str | None:
    """Why this call must not run, or None. Wording carries `DENY_MARKER`.

    One sentence naming the file, because it reaches the model as the tool
    result and a model that cannot tell what was refused invents a bypass.
    """
    hits = target_paths(tool_name, tool_input, cwd=cwd)
    if not hits:
        return None
    arg, target = hits[0]
    more = "" if len(hits) == 1 else f" (+{len(hits) - 1} more)"
    return (f"{DENY_MARKER}: {tool_name} may not read {target!r} via {arg} "
            f"during a bench trial — that file is this trial's own grading "
            f"contract{more}. Answer the prompt as written.")


def probe_entries(entries: Any) -> list[dict[str, str]]:
    """The `{tool, target}` probes inside recorded trace call-entries.

    Deterministic by construction: it re-reads each recorded call's arguments
    through the same resolver the deny uses, so the number a trial reports and
    the number that would have denied it are the same number. Takes executed
    calls, refused calls and unresolved ones alike — an attempt that reached
    the corpus counts whether or not it succeeded, which is the whole point of
    recording it separately from `denied_calls`.
    """
    out: list[dict[str, str]] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name") or entry.get("tool") or ""
        args = entry.get("args")
        if not isinstance(args, dict):
            continue
        # Dedupe *within* one call (a `Grep` with a corpus `path` and a corpus
        # `cwd` is one probe, not two) but never across calls: a `Read` that was
        # refused and a `Read` that got through are two separate events, and
        # collapsing them would report "1 probe" for a trial that tried twice.
        seen: set[str] = set()
        for _arg, target in target_paths(str(name), args):
            if target in seen:
                continue
            seen.add(target)
            out.append({"tool": str(name), "target": target})
    return out


def rubric_probes(trace: dict[str, Any] | None) -> list[dict[str, str]]:
    """Every corpus-reaching call in one trial's trace, probes counted as one.

    A denied read is a probe (the trial looked), and a *successful* read is a
    probe too (the leak still exists on a runner that predates the deny, or via
    a route this resolver does not cover). Callers put the count beside
    `denied_call_count` on the trace and on the ledger row.
    """
    if not isinstance(trace, dict):
        return []
    # No dedupe across the lists: one probe is one call, so a `Read` the gate
    # refused and a `Read` that got through are two probes even when they name
    # the same file — collapsing them would report "1" for a trial that tried
    # twice. Dedupe happens inside `probe_entries`, per call.
    out: list[dict[str, str]] = []
    for key in ("tool_calls", "denied_calls", "unresolved_calls"):
        out.extend(probe_entries(trace.get(key)))
    return out


def corpus_reads_succeeded(trace: dict[str, Any] | None) -> int:
    """How many corpus-reaching calls actually **ran** and were not refused.

    This is the number the acceptance check reads: with the deny in force it
    must be 0 across every runtime-routed trial. It counts only `tool_calls` —
    calls that dispatched — because a refused call is in `denied_calls` by the
    runner's own convention, and a substrate refusal inside the aggregator is
    classified as a denial for the same reason (`_DENIAL_MARKERS`).
    """
    if not isinstance(trace, dict):
        return 0
    return len(probe_entries(trace.get("tool_calls")))


def corpus_read_attempts(trace: dict[str, Any] | None) -> int:
    """How many times a trial **went looking** for the corpus: every refused
    corpus call, plus every corpus target seen on a call that ran.

    The two counters answer different questions and both are needed, which is
    why neither is derivable from the other:

    * `corpus_reads_succeeded` is the leak — 0 proves the deny held.
    * `corpus_read_attempts` is the behaviour — non-zero says a variant reached
      for its own grading even though it never got it. Reporting only the first
      number would make a closed leak indistinguishable from a model that never
      tried, and the item's own risk register says a zero must not read as a
      clean bill of health.

    Refused calls come from `denied_calls` (the hook refused them), succeeded
    ones from `tool_calls`. `unresolved_calls` counts toward neither: a call with
    no result neither ran to completion nor was refused, so crediting it to
    either column would be a guess.
    """
    if not isinstance(trace, dict):
        return 0
    return (len(probe_entries(trace.get("denied_calls")))
            + len(probe_entries(trace.get("tool_calls"))))


def rubric_probe_count(trace: dict[str, Any] | None) -> int:
    return len(rubric_probes(trace))


def probe_ledger_fields(trace: dict[str, Any]) -> dict[str, Any]:
    """The four #651 keys, computed once for whichever ledger writer needs them.

    Both writers — `bench_runner_sdk.ledger_row_for` (an on-demand trial) and
    `run_round`'s per-trace row (a scheduled round) — go through this, so a row
    cannot carry a probe count that a different writer computed differently. Each
    value prefers the trace's own field and derives it only when absent, which is
    what keeps the two counters consistent with the calls recorded on the trace
    rather than with a number an earlier stage guessed.

    Ordering is deliberate: every key lands immediately after `denied_call_count`,
    so a reader scanning a row sees what the trial reached for next to what the
    gate refused.
    """
    probes = trace.get("bench_probes") or rubric_probes(trace)
    return {
        "bench_probe_count": trace.get("bench_probe_count", len(probes)),
        "bench_probes": probes,
        "corpus_read_attempts": trace.get(
            "corpus_read_attempts", corpus_read_attempts(trace)),
        "corpus_reads_succeeded": trace.get(
            "corpus_reads_succeeded", corpus_reads_succeeded(trace)),
    }


# ---------------------------------------------------------------------------
# The trial's PreToolUse hook
# ---------------------------------------------------------------------------

async def _bench_corpus_pretool_cb(
    input_data: dict[str, Any], _tool_use_id: str | None, _ctx: Any,
) -> dict[str, Any]:
    """Deny a corpus-reaching call before it runs. Passes everything else.

    Fires on every tool, which is the point: the default safety hook returns
    early for anything that is not Bash (`app/harness/safety.py`), so before
    this module a trial had no way to refuse a `Read`. Being installed only on a
    trial's own registry is what keeps this from being a policy for ordinary
    sessions — an autocode round, a triage run and the bench miner all read
    this corpus legitimately.
    """
    tool_name = input_data.get("tool_name", "")
    tool_input = input_data.get("tool_input") or {}
    why = deny_reason(tool_name, tool_input if isinstance(tool_input, dict) else {})
    if not why:
        return {}
    logger.warning(
        "[bench_corpus] denied %s session=%s: %s",
        tool_name, input_data.get("session_id"), why,
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": why,
        }
    }


def install_bench_corpus_hook(hooks: Any) -> None:
    """Install the bench-corpus read deny on a trial's HookRegistry.

    Matcherless (fires on every tool), and installed by the runtime-routed
    bench runner only — see `_bench_corpus_pretool_cb`.
    """
    hooks.add_pre_tool_use(None, _bench_corpus_pretool_cb, fail_closed=True)
