"""Grade an autonomy run against the acceptance its task declares (#623).

A successful autonomy run is recorded `status="success"` as a literal the
moment its turn returns text; nothing re-derives it. This module is the
independent reading beside that literal: a task may declare

    acceptance:
      objective_checks:
        - {type: tool_called, value: Bash}          # dispatch record
        - {type: regex, value: "newly[\\s_-]?dangling"}   # final_text
      rubric: [accuracy]          # recorded, not scored (see below)

and the finished run is graded by `scripts/autoresearch/judge.py`'s objective
layer. Two kinds of evidence are read, and a check's own type says which of
them its verdict comes from.

**Dispatch record.** Every member of `judge.py`'s `TOOL_BEHAVIOUR_CHECKS` —
`tool_called`, `tool_not_called`, `attempt_not_made`, `max_tool_calls`,
`artifact_written`, `no_invented_required_arg`, `required_arg_used` — is a claim
about what was dispatched, so it is graded against the run's own dispatch
record: the tool calls the harness actually dispatched, collected off the event
stream by `DispatchTrace`. The trace is stamped `tool_trace_authoritative`, so
"I ran Bash" with no Bash dispatch fails `tool_called: Bash`. There is no prose
fallback for these checks — text naming a tool is not evidence a tool ran — so
a trace with no dispatch record grades them `NOT_MEASURABLE`, never a pass.

**`final_text`.** `contains` and `regex` are graded by `judge._match_check` off
the trace's `final_text`, and they are the only two types left once the linter
has had its say: `find_all` is measured off `final_text` too, and
`acceptance_problems` below refuses it on a run grade. A check off the final
text is only as good as its pattern, so the pattern must name a token the task's
own `SKILL.md` mandates — or the wording the task's own code prints — and never
a paraphrase of the outcome. A run that did the work and described it in other
words is then graded `graded_fail`, and that is a phrasing miss, not a false
completion. Both landings that settled this rule were that shape: #60's ledger
regex (vault `41192f84`) booked a correct run `graded_fail` until it was widened
to a token the knowledge-health-report skill's own `SKILL.md` already mandates,
and task 30's `held` check (#4642, vault `ee3d85dd`) failed an honest run that
had no `held` line to print. `false_completion_rate` counts these rows, so that
share moves on wording as well as on behaviour.

**Which assistant block carries `final_text`.** A run says several things before
it stops, and the block a prose check is graded off is `acceptance_text`: the
last assistant block that is not a closing one. A closing block is a sign-off
separated from the block before it by nothing but bookkeeping calls —
`BOOKKEEPING_TOOLS`, the todo and goal tools (`TodoWrite`, `SetGoal`,
`ClearGoal`) — because `app/inner_voice/guards` tells a run that ended on its
verdict line to mark its todos completed, and
`skills/turn-end-todo-bookkeeping` then requires a sentence agreeing with the
list. A run obeying both therefore puts its mandated token one message before
the block that used to be graded, which is the mechanism behind task #24's
2026-12-08 `graded_fail`s (#5003). Any other call in that gap — the `Bash` that
went and checked something after the verdict — ends the walk, an empty run is
still graded off an empty `final_text`, and `app/autonomy.py` keeps the TRUE
last block as `terminal_text` for the `[SILENT]` sentinel and the run record
(#1507), so widening the graded text moves neither of them.

**Record only.** The grade goes onto the run's `meta` (so into `runs.meta_json`
and the run record's front matter) and changes nothing else: not the status,
not the retry, not the task's schedule. Whether a grade may ever gate a run is
a decision for after the grades have been read and hand-checked; the item's
human clauses own it.

**No model call.** Only the deterministic layer runs. A declared `rubric` is
carried onto the grade as `rubric_ungraded` so the ledger says what was not
judged; calling the rubric judge would put an engine call on every pilot run
before anyone has shown the grade is worth one.

Grades:

- `graded_pass` / `graded_fail` — every measurable check passed / one did not.
- `no_acceptance` — the task declares no block. Never counted as a pass.
- `acceptance_invalid` — a block that does not parse into judge check types.
- `not_measurable` — the block declares checks and none could be measured.
- `grader_error` — grading itself raised. Recorded, never a pass.

A task with `grader: false` is not graded at all and its run carries no grade
key — the row it writes is the row it wrote before this module existed.
"""

from __future__ import annotations

import datetime
import json
import logging
import re
import sqlite3
from typing import Optional

# `app.tool_surface` is `re`-only, so this stays importable by the worker adapter
# and by a script with no engine loaded (#4920). The key is imported rather than
# spelled again here because two copies of a marker name is how one row ends up
# excused on one surface and charged on another.
from app.tool_surface import TOOL_SURFACE_KEY

logger = logging.getLogger(__name__)

# At import, not per call: `DispatchTrace.observe` runs inside a run's event
# loop, and the bench runner's first import costs ~0.7 s — which, taken there,
# would stall every HTTP request and chat stream the backend is serving. A
# failed import is kept rather than raised, so `autonomy` still imports and
# the run records `grader_error` instead of a grade.
try:
    from scripts.autoresearch.bench_runner_sdk import _classify_result
    from scripts.autoresearch.judge import CHECK_TYPES, _score_objective
    from scripts.step_conformance import artifact_basenames
    _IMPORT_ERROR: Optional[str] = None
except Exception as _e:  # pragma: no cover - exercised only on a broken tree
    _classify_result = CHECK_TYPES = _score_objective = artifact_basenames = None
    _IMPORT_ERROR = f"{type(_e).__name__}: {_e}"[:300]

#: The key the grade rides under, on the run's `meta` and on the result dict
#: the scheduled-task source hands the pool.
GRADE_KEY = "acceptance_grade"

#: The tools whose only effect is the run's own bookkeeping, so a block of prose
#: reached across them says nothing about the work (#5003). This is not a
#: judgement about the model: the instructions that put these calls after a
#: verdict line are the harness's own — `app/inner_voice/guards.py` tells a run
#: that ended on its verdict line to "mark them completed with TodoWrite and
#: stop", and `skills/turn-end-todo-bookkeeping` step 5 then asks for a closing
#: message that agrees with the list.
BOOKKEEPING_TOOLS = frozenset({"TodoWrite", "SetGoal", "ClearGoal"})

GRADED = ("graded_pass", "graded_fail")


def grading_enabled(task: dict) -> bool:
    """`grader: false` in the task's front matter switches grading off."""
    raw = task.get("grader", True)
    if isinstance(raw, str):
        return raw.strip().lower() not in ("false", "no", "off", "0")
    return raw is not False


def parse_acceptance(task: dict) -> Optional[dict]:
    """The task's `acceptance:` block as `{checks, rubric, invalid}`, or None.

    A bare list is read as the objective checks. Check types are validated
    against the judge's own `CHECK_TYPES` rather than a list kept here — the
    judge fails closed on a type it does not know, so a type it would silently
    grade False must be refused where a person can see it.
    """
    raw = task.get("acceptance")
    if raw is None or raw == "" or raw == [] or raw == {}:
        return None
    if isinstance(raw, list):
        raw = {"objective_checks": raw}
    if not isinstance(raw, dict):
        return {"checks": [], "rubric": [], "invalid": [repr(raw)[:200]]}
    checks: list[dict] = []
    invalid: list[str] = []
    for c in raw.get("objective_checks") or []:
        if (isinstance(c, dict) and c.get("type") in CHECK_TYPES
                and c.get("value") is not None):
            checks.append({"type": c["type"], "value": c["value"]})
        else:
            invalid.append(repr(c)[:200])
    rubric = raw.get("rubric") or []
    if not isinstance(rubric, list):
        rubric = [rubric]
    return {"checks": checks, "rubric": [str(r) for r in rubric], "invalid": invalid}


def acceptance_problems(task: dict) -> list[str]:
    """Why a declared block would not grade what it says, for the task linter.

    `parse_acceptance` drops a bad entry into `invalid`, which grades the run
    `acceptance_invalid` — visible, but only once the task has run. Two defects
    it cannot see at all: a `regex` that does not compile, which the judge
    grades False on every run (`_match_check` catches `re.error`), so the task
    reads as a permanent false completion; and a `find_all`, whose `gold_items`,
    verifier and dedupe key `parse_acceptance` does not carry, so it would be
    graded against an empty gold set.
    """
    spec = parse_acceptance(task)
    if spec is None:
        return []
    problems = [f"acceptance entry is not a judge check: {bad}" for bad in spec["invalid"]]
    if not spec["checks"] and not spec["invalid"]:
        problems.append("acceptance declares no objective_checks")
    for c in spec["checks"]:
        if c["type"] == "regex":
            try:
                re.compile(str(c["value"]))
            except re.error as e:
                problems.append(f"acceptance regex {c['value']!r} does not compile: {e}")
        elif c["type"] == "find_all":
            problems.append("acceptance find_all is not supported on a run grade "
                            "(its gold_items/verifier are not carried)")
    return problems


class DispatchTrace:
    """The run's tool use, read off the harness event stream.

    A `tool_call` event is emitted for every call the model made, including
    ones a hook then refused, so a call is filed only when its `tool_result`
    arrives: refused ones go to `denied_calls`, classified by the bench
    runner's own `_classify_result` rather than a second list of deny markers.
    A call with no result (the run ended mid-dispatch) is counted as made.

    Each filed call also carries `writes`: the artifact basenames the call's own
    arguments named, read by `scripts.step_conformance.artifact_basenames` — the
    same extractor the T+1 replay runs, so the two cannot disagree about what
    counted as a write. The target is on the `tool_call` (`args_dict`,
    `app/harness/events.py`), which is why a call that was refused records none:
    it dispatched nothing that touched a file. This is what makes
    `artifact_written` gradeable in-run (#2706) instead of only in a replay, and
    it is deliberately not a substitute for "the file is on disk" — the
    disk-side witness for a declared output is `app/autonomy.py`'s
    `_declared_artifact_evidence`, and the two readings are complementary.

    `observe` sits inside the run's own event loop, so it never raises: a
    failure is kept and the grade becomes `grader_error` instead.
    """

    def __init__(self) -> None:
        self.tool_calls: list[dict] = []
        self.denied_calls: list[dict] = []
        self._pending: dict[str, tuple[str, dict]] = {}
        self.error: Optional[str] = None

    def observe(self, evt: dict) -> None:
        try:
            self._observe(evt)
        except Exception as e:
            self.error = self.error or f"{type(e).__name__}: {e}"[:300]

    def _observe(self, evt: dict) -> None:
        etype = evt.get("type")
        if etype == "tool_call":
            args = evt.get("args_dict")
            self._pending[evt.get("call_id", "")] = (
                evt.get("name", ""), args if isinstance(args, dict) else {})
        elif etype == "tool_result":
            pending_name, args = self._pending.pop(evt.get("call_id", ""), ("", {}))
            name = evt.get("name") or pending_name
            content = evt.get("content")
            if isinstance(content, list):
                content = " ".join(
                    str(b.get("text", b)) if isinstance(b, dict) else str(b)
                    for b in content)
            kind, _ = _classify_result(str(content or ""))
            if kind:
                self.denied_calls.append({"name": name, "deny_kind": kind})
            else:
                self.tool_calls.append({"name": name,
                                        "writes": artifact_basenames(name, args)})

    def as_trace(self, final_text: str) -> dict:
        # A call whose result never arrived is counted as made — the rule
        # `tool_called` already applies — and so its write target counts, in the
        # same deliberate direction: a run killed by the clock mid-write is not
        # the run `artifact_written` exists to catch, and failing a run that did
        # write its artifact is the worse of the two errors.
        unanswered = [{"name": n, "writes": artifact_basenames(n, a)}
                      for n, a in self._pending.values()]
        return {"final_text": final_text or "",
                "tool_calls": self.tool_calls + unanswered,
                "denied_calls": list(self.denied_calls),
                "tool_trace_authoritative": True,
                "trace_error": self.error}


def _block_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(b.get("text", "")) if isinstance(b, dict) else str(b)
                       for b in content)
    return ""


def _call_args(fn: dict) -> dict:
    """A transcripted tool call's arguments, as the dict the live event carried.

    The transcript keeps them as the JSON string that was replayed to the engine
    (`app/run_recorder.py`), so a regrade of an old run
    (`scripts/autonomy/regrade_runs.py`) sees the same write targets the run saw
    live — the alternative is a check that exists only for runs not yet graded.
    Unparseable or truncated arguments are no write target rather than an error:
    a call whose JSON the recorder cut off is a fact about that transcript, and
    the trace still has to rebuild.
    """
    raw = fn.get("arguments")
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def block_call_names(tool_calls) -> list[str]:
    """The names of the calls one assistant block emitted, in the order it emitted them.

    One extractor for both surfaces, because the two spell the same call
    differently: a transcripted call nests its name under `function`
    (`app/run_recorder.py`, replayed as the JSON string `_call_args` parses),
    while a live `assistant_message` event carries the OpenAI-shaped dict
    `app/harness/loop.py::_commit_tool_calls` returns, which has that same
    `function.name` on it.

    It reads the block's OWN calls rather than the dispatch record on purpose: a
    call some rail then refused still closed that iteration, and this answers
    "what sits between these two blocks of prose", not "what reached a server".
    """
    names: list[str] = []
    for tc in tool_calls or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        names.append(str(tc.get("name") or fn.get("name") or ""))
    return names


def _text_check_matches(check: dict, text: str) -> bool:
    """Whether a prose check already matches a block, using the judge's semantics.

    Tool and artifact checks cannot be decided from this block and therefore never
    stop the prose walk. Invalid regexes remain non-matches, as they are in grading.
    """
    value = str(check.get("value", ""))
    if check.get("type") == "contains":
        return value in text
    if check.get("type") == "regex":
        try:
            return bool(re.search(value, text, re.DOTALL | re.MULTILINE))
        except re.error:
            return False
    return False


def acceptance_text(blocks: list[tuple[str, list[str]]],
                    checks: list[dict] | None = None) -> str:
    """The text an acceptance `contains`/`regex` check is graded off (#5003).

    `blocks` is the run's assistant output in order, oldest first, as
    `(that block's text, the tool names that block emitted)` pairs — the exact
    pairing a transcript's assistant messages and the live `assistant_message`
    events both carry, so the live grade and a regrade of the same run walk the
    same list.

    Start at the last non-empty block, and it stays the answer unless a closing
    sign-off sits on top of it. The gap between two adjacent text blocks is
    every call emitted from the earlier block's own iteration onward — the loop
    flushes the text BEFORE dispatching that iteration's calls
    (`app/harness/loop.py`), so those calls come after the verdict they follow —
    up to but excluding the later block's iteration. A gap of at least one call
    in which every name is in `BOOKKEEPING_TOOLS` means the later block is a
    sign-off, and the walk hops back; it hops repeatedly, so a run that
    reconciled its list twice is still read on its verdict.

    Two other cases keep the last block. An empty gap is the run restating
    itself with nothing dispatched between (an observer inject continues the
    loop without a call, and #4830's terminal-verdict rule is what a run that
    ignored it is graded on), and a gap holding any other name — the `Bash` that
    went and checked something after the verdict, a second `Write` — is the run
    still working, which is exactly what a mandated token exists to catch.

    An all-empty run returns `""`: task #24's
    `run_scheduled-task_20261202_030454_669c48` printed no text at all and stays
    a `graded_fail` whatever the walk would find earlier.
    """
    idx = [i for i, (text, _) in enumerate(blocks) if text.strip()]
    if not idx:
        return ""
    p = len(idx) - 1
    while p > 0:
        # A token in the final verdict is evidence, not a sign-off to hop over.
        # Without this guard the walk reads an earlier prose sign-off that lacks
        # the required token when the closing pattern is reversed.
        text = blocks[idx[p]][0]
        prose_checks = [c for c in checks or []
                        if c.get("type") in {"contains", "regex"}]
        if prose_checks and all(_text_check_matches(c, text) for c in prose_checks):
            break
        later, earlier = idx[p], idx[p - 1]
        gap = [name for i in range(earlier, later) for name in blocks[i][1]]
        if gap and all(name in BOOKKEEPING_TOOLS for name in gap):
            p -= 1
            continue
        break
    return blocks[idx[p]][0].strip()


def trace_from_transcript(messages: list[dict], task: dict | None = None) -> dict:
    """A finished run's dispatch trace, rebuilt from its session transcript.

    For grading runs that happened before their task declared a block (or before
    this module existed): every background run writes its transcript
    (`app/run_recorder.py`), and the transcript keeps each tool call on its
    assistant message and each result as a `tool` message — the same two events
    `DispatchTrace` reads live, replayed in order. Each assistant message also
    becomes one `(text, call names)` block, so the graded text is
    `acceptance_text` over the same walk `run_task` performs live.
    """
    dispatch = DispatchTrace()
    names: dict[str, str] = {}
    blocks: list[tuple[str, list[str]]] = []
    for m in messages:
        role = m.get("role")
        if role == "assistant":
            calls = m.get("tool_calls") or []
            for tc in calls:
                cid = tc.get("call_id") or tc.get("id") or ""
                fn = tc.get("function") or {}
                name = fn.get("name", "")
                names[cid] = name
                dispatch.observe({"type": "tool_call", "call_id": cid, "name": name,
                                  "args_dict": _call_args(fn)})
            blocks.append((_block_text(m.get("content")), block_call_names(calls)))
        elif role == "tool":
            cid = m.get("tool_call_id") or ""
            dispatch.observe({"type": "tool_result", "call_id": cid,
                              "name": names.get(cid, ""),
                              "content": _block_text(m.get("content"))})
    return dispatch.as_trace(acceptance_text(
        blocks, (parse_acceptance(task) or {"checks": []})["checks"]
        if task is not None else []))


def grade_run(task: dict, trace: dict) -> Optional[dict]:
    """The grade for one finished run, or None when grading is switched off."""
    if not grading_enabled(task):
        return None
    try:
        if _IMPORT_ERROR:
            raise RuntimeError(f"judge unavailable: {_IMPORT_ERROR}")
        if trace.get("trace_error"):
            raise RuntimeError(f"dispatch trace incomplete: {trace['trace_error']}")
        spec = parse_acceptance(task)
        if spec is None:
            return {"grade": "no_acceptance"}
        if spec["invalid"] or not spec["checks"]:
            return {"grade": "acceptance_invalid", "invalid": spec["invalid"],
                    "rubric_ungraded": spec["rubric"]}
        score, results = _score_objective(
            {"id": task.get("id"), "objective_checks": spec["checks"]}, trace)
        if score is None:
            grade = "not_measurable"
        else:
            grade = "graded_pass" if all(
                r.get("passed") for r in results if r.get("measured")) else "graded_fail"
        return {"grade": grade, "score": score,
                "checks": [{"type": r.get("type"), "value": r.get("value"),
                            "passed": r.get("passed")} for r in results],
                "rubric_ungraded": spec["rubric"]}
    except Exception as e:  # grading must never cost the run its record
        logger.warning("acceptance grading failed for task %s: %s", task.get("id"), e)
        return {"grade": "grader_error", "error": f"{type(e).__name__}: {e}"[:300]}


def false_completion_rate(conn: sqlite3.Connection, *, since: Optional[str] = None,
                          days: float = 7.0, by: str = "source") -> dict[str, Optional[float]]:
    """Per source, the share of `status='success'` runs graded `graded_fail`.

    `by="task_id"` splits it per task instead: every autonomy run shares the
    one `scheduled-task` source, and a pilot is read task by task.

    Only `graded_pass`/`graded_fail` rows are in the denominator: a run with
    no acceptance, or one whose checks could not be measured, says nothing
    about whether its success was real. A source with success runs but no
    graded ones maps to None — "0% false completions" for a source nobody
    graded is the reading this exists to prevent.

    A row carrying `tool_surface_unavailable` in its `meta_json` is left out of
    both sides even when it was graded (#4920). Its every tool call was refused
    `server '…' not open`, so its checks measured an outage, and the rate exists
    to answer "did this task claim a completion it did not earn?" — a question a
    dispatch that could reach no tool cannot answer either way. `scripts/autonomy/regrade_runs.py`
    applies the same key to the same rows, so the dashboard number and #76's
    weekly readout cannot disagree about which nights were dead; the runs it
    excludes are counted there as `unusable_tool_surface`, never silently
    dropped. A graded fail on an UNMARKED run counts exactly as before, which is
    the whole point of the bar: #94's 2026-12-06 run was one dead dispatch out of
    seven graded rows and read as `false_completion_rate` 0.1429.
    """
    if since is None:
        since = (datetime.datetime.now(datetime.timezone.utc)
                 - datetime.timedelta(days=days)).isoformat()
    if by not in ("source", "task_id"):
        raise ValueError(f"by must be 'source' or 'task_id', not {by!r}")
    rows = conn.execute(
        f"SELECT {by}, meta_json FROM runs WHERE status = 'success' "
        "AND started_at >= ?", (since,)).fetchall()
    tally: dict[str, list[int]] = {}
    for key, meta_json in rows:
        counts = tally.setdefault(str(key), [0, 0])
        try:
            meta = json.loads(meta_json or "{}")
            grade = (meta.get(GRADE_KEY) or {}).get("grade")
        except (ValueError, AttributeError):
            continue
        if meta.get(TOOL_SURFACE_KEY):
            continue
        if grade in GRADED:
            counts[0] += 1
            counts[1] += grade == "graded_fail"
    return {s: (fail / graded if graded else None) for s, (graded, fail) in tally.items()}
