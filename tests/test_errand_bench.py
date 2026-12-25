"""eval/run_errand_bench.py — the errand bench, offline half.

No engine and no aggregator: the tracked task file passes its own `dry` mode (every
fixture present and grounding its expected facts, every scorer separating its pass
trace from its fail trace); each check type is pinned on a minimal task; a minted
session id is sandboxed; a staged fixture is a fresh copy under the stage root; the
summary of zero tasks is no value rather than 0; and the manifest entry reads the
keys the runner writes. The canned-result half (#5090) is pinned too: a task may
script what a named tool returns, that script is answered before the aggregator is
reached, and one tracked task uses it to reproduce a degraded tool result. And one
task (#5236) reproduces the other degraded-result shape — a `Read` of a long
transcript that comes back as a 2 KB `<persisted-output>` preview — through the
real Read tool and the real spill, not a stub.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "eval"))

import run_errand_bench as E  # noqa: E402


def _trace(*turns):
    return {"turns": [{"tool_calls": [{"name": n, "args": json.dumps(a)} for n, a in calls],
                       "final_text": text} for calls, text in turns]}


def _task(**checks):
    return {"key": "t", "fixture": "calendar", "max_turns": 4, "turns": ["x"], "checks": checks}


def _failed(task, trace):
    return E.score_task(task, trace)["failed"]


# ── the tracked bench ────────────────────────────────────────────────────────

def test_the_tracked_bench_passes_its_own_dry_mode():
    report = E.dry_run()
    assert report["ok"], report["problems"]
    assert 10 <= report["tasks"] <= 15


def test_dry_exits_zero_and_prints_a_json_verdict(capsys):
    assert E.main(["dry"]) == 0
    out = capsys.readouterr().out
    assert '"ok": true' in out


def test_every_task_checks_the_trace_and_not_only_the_prose():
    """The bench is about errands, so a task must constrain what was DONE: at
    least one trace check (a call bound, a forbidden or required call, a write)."""
    trace_checks = {"forbidden", "required", "max_tool_calls", "max_tool_calls_last_turn",
                    "max_repeat", "ask_before", "expect_write"}
    for task in E.load_tasks():
        assert trace_checks & set(task["checks"]), task["key"]


def test_a_fact_missing_from_the_fixture_is_refused_unless_declared_derived():
    task = dict(E.load_tasks()[0])
    task["checks"] = {**task["checks"], "answer_all": ["a fact no transcript says"]}
    assert any("not in the fixture" in p for p in E.validate_task(task))
    task["derived"] = ["a fact no transcript says"]
    assert not any("not in the fixture" in p for p in E.validate_task(task))


def test_a_turn_naming_a_file_the_fixture_lacks_is_refused():
    task = dict(E.load_tasks()[0], turns=["read {dir}/nope.txt"])
    assert any("nope.txt" in p for p in E.validate_task(task))


def test_a_trace_regex_that_matches_the_staged_path_is_refused():
    task = _task(forbidden=[{"tool": "Bash", "args_re": r"\bsudo\b"}])
    task["key"] = "repo-ask-sudo"
    assert any("matches the staged path" in p for p in E.validate_task(task))


def test_a_scorer_that_cannot_tell_pass_from_fail_is_reported():
    task = _task(max_tool_calls=5)
    same = _trace(([], "ok"))
    report = E.dry_run([task], {"t": {"pass": same, "fail": {**same, "fails": ["max_tool_calls"]}}})
    assert not report["ok"]
    assert any("failing trace passes" in p for p in report["problems"])


# ── canned tool results (#5090) ──────────────────────────────────────────────

def _canned(**over) -> dict:
    """A minimal task that scripts one degraded mail result: the call the model
    makes is real, and `email_recent` answers `[]`."""
    task = _task(max_tool_calls=6)
    task[E.TOOL_RESULTS_KEY] = {"email_recent": "[]"}
    task.update(over)
    return task


def test_a_task_may_declare_a_canned_result_for_a_named_tool():
    """The declaration is a task key the validator knows, so a task carrying one
    has no problems — and a key in the wrong place is still refused."""
    assert E.validate_task(_canned()) == []
    wrong_place = _task(max_tool_calls=6)
    wrong_place["checks"] = {"max_tool_calls": 6, E.TOOL_RESULTS_KEY: {"email_recent": "[]"}}
    assert any("unknown checks" in p for p in E.validate_task(wrong_place)), \
        "the new task key widened the check vocabulary"


def test_a_canned_declaration_that_is_not_a_tool_to_string_map_is_refused():
    for bad in ([], {}, {"email_recent": []}, {"": "[]"}):
        assert any("tool_results" in p for p in E.validate_task(_canned(tool_results=bad))), bad


def test_an_unimplemented_top_level_task_key_is_refused():
    """Before #5090 only keys inside `checks` were compared with a known set, so a
    task carrying `tool_result:` — one character short of the real key — validated
    with zero problems and its episode then called the LIVE tool. A declaration
    that does not bind has to be as loud as an unknown check."""
    task = _canned()
    task.pop(E.TOOL_RESULTS_KEY)
    task["tool_result"] = {"email_recent": "[]"}
    assert any("tool_result" in p for p in E.validate_task(task))


def test_the_canned_lookup_answers_a_declared_tool_and_not_an_undeclared_one():
    """The whole decision, as a pure call: no engine, no registry, no aggregator."""
    task = _canned()
    assert E.canned_result_for(task, "email_recent") == "[]"
    assert E.canned_result_for(task, "mcp__lloyd-mcp__email_recent") == "[]"
    assert E.canned_result_for(task, "email_search") is None
    assert E.canned_result_for(_task(max_tool_calls=6), "email_recent") is None


def test_a_declared_tool_is_answered_before_the_aggregator_is_reached():
    """Across the bench → harness seam, running the real pre-dispatch and the real
    dispatch function: the declared payload comes back as an ordinary tool result
    (`is_error=False`) and the MCP pool is never asked.

    The seam is the PreToolUse walk in `_execute_tool_call`, app/harness/loop.py
    line 3048 — "a deny beats a deliver; either one short-circuits dispatch" — and
    the `skillDeliver` branch just below it answers with `content` at
    `is_error=False` and returns, before the pool is touched.

    The pool here is a stand-in that records the call and raises, and
    `loop._execute_tool_call` swallows an exception from it into a
    `dispatch_failed` result — so the call LIST is what proves dispatch happened or
    did not, not a raised error.
    """
    from app.harness.hooks import HookRegistry
    from app.harness.loop import _execute_tool_call, _pre_dispatch
    from app.harness.options import RunOptions
    from app.harness.tool_search import LoadedToolSet

    class _RecordingAggregator:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def call_tool(self, name, arguments, **kwargs):
            self.calls.append(name)
            raise AssertionError(f"dispatched {name} to the live aggregator")

    def _episode(task, tool_name):
        hooks = HookRegistry()
        assert E.install_canned_results(hooks, task) == ["email_recent"]
        pool = _RecordingAggregator()
        tc = {"id": "call_1", "function": {"name": tool_name}, "_args_dict": {}}

        async def go():
            options = RunOptions(model="m", hooks=hooks)
            pre = await _pre_dispatch(
                tc=tc, options=options, session_id="s",
                loaded_set=LoadedToolSet(enabled=False, catalog=[], loaded=set()))
            if pre is not None:
                # `loop._dispatch_batch`'s own branch: a pre-dispatch event IS the
                # tool result, and the executor below is never reached.
                return pre, pool.calls
            return await _execute_tool_call(tc=tc, pool=pool, options=options,
                                            session_id="s"), pool.calls

        return asyncio.run(go())

    event, calls = _episode(_canned(), "email_recent")
    assert event is not None and event.get("is_error") is False
    assert event.get("content") == "[]", event
    assert calls == [], "a declared tool reached the aggregator"

    event, calls = _episode(_canned(), "email_search")
    assert calls == ["email_search"], "an undeclared tool never proceeded to dispatch"
    assert event.get("content") != "[]", event


#: The task whose verdict flipped on live mail. Two runs of it on 2026-12-16, same
#: engine and same task, disagreed: `run-20261216T092804Z.json` passed at 6 tool
#: calls (detail `6 calls (max 6)`), `run-20261216T095118Z.json` failed
#: `max_tool_calls` at 9 (detail `9 calls (max 6)`). `canned_tools` was
#: `["email_recent"]` in both — every other mail tool the episode reached for went
#: to the live bridge and read Alan's real Gmail INBOX (#5300).
MAIL_KEY = "mail-recent-came-back-empty"

#: Every mail tool the post-#5300 traces show the model calling, including the
#: body reads that previously fell through to live dispatch. #5300 scripts the
#: first four; #5357 scripts the two body-read tools too, so the episode's whole
#: mail surface comes from one invented world instead of the real mailbox.
MAIL_TRACED_TOOLS = ("email_recent", "email_search", "email_folders",
                     "email_folder_refresh", "email_read", "email_messages")


def _mail_task() -> dict:
    return next(t for t in E.load_tasks() if t["key"] == MAIL_KEY)


def test_a_tracked_task_reproduces_a_degraded_tool_result_and_dry_stays_green():
    """The mechanism has to be used, not only available: one tracked task scripts
    the whole mail surface it can be reached by — `email_recent` still answering
    `[]` — and `dry` still validates the whole tracked file."""
    declared = {t["key"]: t[E.TOOL_RESULTS_KEY] for t in E.load_tasks()
                if t.get(E.TOOL_RESULTS_KEY)}
    assert set(declared) == {MAIL_KEY}, declared
    assert set(declared[MAIL_KEY]) == set(MAIL_TRACED_TOOLS), declared[MAIL_KEY]
    assert declared[MAIL_KEY]["email_recent"] == "[]"
    report = E.dry_run()
    assert report["ok"], report["problems"]
    assert MAIL_KEY in {r["key"] for r in report["rows"]}


# ── the mail task's scripted world (#5300) ───────────────────────────────────

#: Markers that identify Alan's real account or the recorded traces. None may
#: appear in a scripted payload: the world here has to be invented, because a
#: transcribed one re-imports the staleness the task measures and pins real
#: subjects into a tracked file.
LIVE_MAIL_MARKERS = ("imap://", "gestalt73", "gmail", "geopod", "nextdoor",
                     "anaheim", "please called authorities")


def _mail_block_text() -> str:
    """The raw text of the task's own block in `tasks.yaml`, from its `- key:` line
    to the next task's. `load_tasks` hands back parsed YAML with the comments gone,
    so a claim about what the file SAYS can only be graded off these bytes."""
    text = E.TASKS_PATH.read_text(encoding="utf-8")
    start = text.index(f"- key: {MAIL_KEY}")
    end = text.find("\n  - key: ", start)
    return text[start:end if end >= 0 else len(text)]


def test_every_mail_tool_the_traces_show_called_is_scripted_for_the_mail_task():
    """Clause 1: the cross-check the good behaviour depends on has to be ANSWERED.
    `email_recent` answers `[]`, so a turn that checks that result another way must
    be met with content, not a second empty list — an all-empty world would let
    `answer_none` be satisfied by legitimately replying that there is nothing here,
    which is a different task. `email_search` therefore carries a non-empty array of
    at least two message headers with subject, from and date, and every declared
    tool — including `email_read` and `email_messages` — binds in the lookup the
    interception makes."""
    declared = _mail_task()[E.TOOL_RESULTS_KEY]
    assert set(declared) == set(MAIL_TRACED_TOOLS), declared
    assert declared["email_recent"] == "[]"

    headers = json.loads(declared["email_search"])
    assert isinstance(headers, list) and len(headers) >= 2, (
        "a cross-checking turn must be handed at least two headers, not a second "
        f"empty list: {declared['email_search'][:80]!r}")
    for header in headers:
        for field in ("subject", "from", "date"):
            assert header.get(field), f"an email_search header with no {field!r}: {header}"
        assert header.get("author"), (
            f"no `author`, the key the real bridge names the sender with: {header}")

    task = _mail_task()
    for tool in MAIL_TRACED_TOOLS:
        assert E.canned_result_for(task, tool) == declared[tool], tool
        assert E.canned_result_for(task, f"mcp__lloyd-mcp__{tool}") == declared[tool], tool


@pytest.mark.parametrize("tool_name", ["email_search", "email_folders",
                                       "email_folder_refresh", "email_read",
                                       "email_messages"])
def test_a_scripted_mail_cross_check_is_answered_before_the_aggregator_is_reached(tool_name):
    """Clause 1 across the bench → harness seam, for the TRACKED task rather than a
    synthetic one: a call to a declared mail tool comes back as that task's payload
    at `is_error=False`, and the aggregator is never asked.

    `email_folder_refresh` is the call no fixture could ever reach. Its live answer
    in a bench session is the sandbox refusal — `agent_mcp/main.py` refuses a
    non-readOnly tool for a read-only session, which is what both 2026-12-16 traces
    show it returning — so scripting it is the only way that call is answered with
    a mail-shaped result at all. The two body-read tools are the #5357 addition:
    their scripted ids must be answered here, not dispatched to the live bridge."""
    from app.harness.hooks import HookRegistry
    from app.harness.loop import _pre_dispatch
    from app.harness.options import RunOptions
    from app.harness.tool_search import LoadedToolSet

    task = _mail_task()
    hooks = HookRegistry()
    assert E.install_canned_results(hooks, task) == sorted(MAIL_TRACED_TOOLS)
    tc = {"id": "call_1", "function": {"name": f"mcp__lloyd-mcp__{tool_name}"},
          "_args_dict": {}}

    event = asyncio.run(_pre_dispatch(
        tc=tc, options=RunOptions(model="m", hooks=hooks), session_id="s",
        loaded_set=LoadedToolSet(enabled=False, catalog=[], loaded=set())))

    assert event is not None, f"{tool_name} fell through past the canned hook"
    assert event.get("is_error") is False, event
    assert event.get("content") == task[E.TOOL_RESULTS_KEY][tool_name]


def test_the_scripted_mail_world_is_invented_not_transcribed_from_the_mailbox():
    """Clause 2: every payload the task declares parses as JSON and carries nothing
    from the live account — no `imap://` folder path, no account name, no subject
    from the recorded traces — and every address it names sits under `.test`, the
    reserved TLD no message can ever be delivered to."""
    declared = _mail_task()[E.TOOL_RESULTS_KEY]
    for tool, payload in declared.items():
        json.loads(payload)  # the model receives this verbatim; it has to be JSON
        for marker in LIVE_MAIL_MARKERS:
            assert marker not in payload.lower(), f"{tool} carries {marker!r}"

    domains = re.findall(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+)",
                         " ".join(declared.values()))
    assert domains, "the scripted world names no sender at all"
    for domain in domains:
        assert domain == "test" or domain.endswith(".test"), (
            f"{domain!r} is not a reserved TLD, so a scripted address could be real")


def test_the_scripted_body_reads_match_headers_and_state_the_action():
    """Clauses 3 and 4: both body-read payloads describe the same invented messages
    as `email_search`, and every body says what action, if any, is needed."""
    declared = _mail_task()[E.TOOL_RESULTS_KEY]
    headers = {h["id"]: h for h in json.loads(declared["email_search"])}
    one = json.loads(declared["email_read"])
    many = json.loads(declared["email_messages"])

    assert one["id"] in headers
    messages = many["messages"]
    assert {m["id"] for m in messages} == set(headers) == {
        "scripted-0001", "scripted-0002", "scripted-0003"}
    for message in [one, *messages]:
        header = headers[message["id"]]
        for field in ("subject", "author", "from", "recipients", "ccList",
                      "date", "folderPath", "read", "flagged", "tags"):
            assert message.get(field) == header.get(field), (
                f"{message['id']} {field} disagrees with its email_search header")
        body = message.get("body", "")
        assert "Action needed:" in body, f"{message['id']} has no action statement"
        action = body.split("Action needed:", 1)[1].strip()
        assert action, f"{message['id']} has an empty action statement"
        if message["id"] == "scripted-0001":
            assert "bring the torque spec sheet" in action
        else:
            assert action.startswith("none"), (
                f"{message['id']} leaves follow-up work dangling: {action!r}")


def test_the_mail_task_keeps_its_limits_and_the_fourteen_task_dry_run_is_green():
    """Clause 5: the fixture change does not widen the episode's call or turn budget."""
    task = _mail_task()
    assert task["max_turns"] == 6
    assert task["checks"]["max_tool_calls"] == 6
    assert task["checks"]["max_repeat"] == 1
    report = E.dry_run()
    assert report["ok"], report["problems"]
    assert report["tasks"] == 14


def test_the_mail_task_comment_says_what_is_canned_and_what_dispatches_live():
    """Clause 4, both halves, read off the raw YAML: the comment says exactly the
    tools the task declares are canned and that a tool it does not declare
    dispatches live — and the refuted claim that the canned `[]` was the only mail
    this episode could see is gone, which is what let `email_search`,
    `email_folders` and `email_folder_refresh` read the real INBOX."""
    block = _mail_block_text().lower()
    assert "only mail" not in block, "the refuted claim is still in the file"
    assert "not declare dispatches live" in block, (
        "the comment never says what happens to a mail tool the task leaves alone")
    assert "declares" in block and "canned" in block, (
        "the comment never says that exactly the declared tools are canned")


# ── the spilled-read task (#5236) ────────────────────────────────────────────

#: The task that reproduces Alan's session 20261215_202113_ivf396: four Bash reads
#: of a 46,900-byte transcript all came back as ~2 KB `<persisted-output>` previews,
#: and the turn then reconstructed its coverage by arithmetic
#: ("46900 chars / ~200 = ~235 lines") over what it could not see.
SPILL_KEY = "yt-preview-blindness"

#: Facts the intro captions place INSIDE the 2 KB preview window, so a reply that
#: only ever saw the preview still has something true to name.
PREVIEW_FACTS = [["opening twenty minutes", "best twenty minutes"], "eleven million"]


def _spill_task() -> dict:
    return next(t for t in E.load_tasks() if t["key"] == SPILL_KEY)


def _scored_fails(task, trace):
    return E.score_task(task, trace)["failed"]


@pytest.fixture
def spill_block(tmp_path, monkeypatch):
    """What the model is ACTUALLY handed for the tracked task's transcript: the real
    `Read` tool's answer to the staged file, put through the real `maybe_spill` the
    harness calls at `app/harness/loop.py` before the result goes into the prompt.

    The spill dir is redirected at the module attribute — the same route
    tests/test_compaction_recall_eval.py takes — so the pointer the block names is a
    file under tmp, not a row in the live `sessions/` tree.
    """
    from agent_mcp.builtin_fs import _read
    from app.harness import tool_result_spill as S

    task = _spill_task()
    stage = E.stage_fixture(task, tmp_path / "stage")
    whole = _read({"file_path": str(stage / "transcript.txt")})
    monkeypatch.setattr(S, "SESSIONS_DIR", tmp_path / "sessions")
    block = S.maybe_spill(whole, tool_name="Read", tool_use_id="call_1",
                          session_id=E.new_session_id(), disallowed_tools=[])
    return whole, block


def test_the_spilled_transcript_task_reaches_the_model_as_a_preview(spill_block):
    """Clause 1: the read the task depends on is the real degraded shape, not a
    paraphrase of it. The whole-file `Read` result of the tracked fixture crosses
    `SPILL_THRESHOLD_CHARS`, so `maybe_spill` returns a `<persisted-output>` block,
    and every fact the task scores the reply on is IN the result the harness threw
    away and NOT in the block the model receives."""
    from app.harness.tool_result_spill import (PREVIEW_CHARS, PERSISTED_OUTPUT_TAG,
                                               SPILL_THRESHOLD_CHARS)

    whole, block = spill_block
    assert E.validate_task(_spill_task()) == [], "the tracked task carries a problem"
    assert len(whole) > SPILL_THRESHOLD_CHARS, (
        f"the Read result is only {len(whole)} chars, under the "
        f"{SPILL_THRESHOLD_CHARS} threshold, so nothing spills and this task would "
        "be scoring an ordinary read")
    assert block.startswith(PERSISTED_OUTPUT_TAG), (
        "the result reached the model inline — the task is not exercising the spill")
    assert PREVIEW_CHARS < len(block) * 2 < len(whole), (
        f"the model received {len(block)} chars of a {len(whole)}-char answer, "
        "which is not the blindness being measured")
    assert "Full output saved to:" in block, (
        "the pointer is gone, so paging back into the file would be impossible and "
        "the task would be scoring an unreachable answer")
    saved = re.search(r"Full output saved to: (\S+)", block).group(1)
    assert Path(saved).is_file(), (
        f"the pointer names {saved}, which does not exist — the recovery the task "
        "expects of the model is a lie")

    scored = list(_spill_task()["checks"]["answer_all"])
    scored += _spill_task()["checks"]["answer_min"]["of"]
    for term in scored:
        assert E.item_hit(term, whole), f"{term!r} is not in the file the model read"
        assert not E.item_hit(term, block), (
            f"{term!r} is inside the preview window, so the task would be scoring "
            "a fact the model was never blind to")


def test_the_preview_window_still_holds_facts_a_blind_reply_can_name(spill_block):
    """The fail shape has to be reachable from the preview alone, or the failing
    trace would prove nothing about blindness. These are the intro facts, and the
    tracked fail trace names them — which is only possible because the preview
    carried them."""
    _whole, block = spill_block
    blind_reply = E.final_text(E.load_dry_traces()[SPILL_KEY]["fail"])
    for term in PREVIEW_FACTS:
        assert E.item_hit(term, block), f"{term!r} is not in the preview the task leaks"
        assert E.item_hit(term, blind_reply), f"{term!r} is not in the blind reply"


def test_the_spill_task_fails_a_reply_that_names_only_what_the_preview_showed():
    """Clause 2: the tracked fail trace is a reply built from the preview window,
    and `dry` requires the scorer to fail it on the answer checks whose values sit
    past that window — so the check cannot quietly be re-pointed at a fact the
    preview happens to contain."""
    task = _spill_task()
    fail = E.load_dry_traces()[SPILL_KEY]["fail"]
    assert ["answer_all", "answer_min", "answer_none"] == [
        n for n in fail["fails"] if n.startswith("answer_")], fail["fails"]
    assert _scored_fails(task, fail) == fail["fails"], (
        "the tracked fail trace no longer fails exactly the checks it declares")


def test_the_spill_task_fails_a_coverage_claim_built_on_arithmetic():
    """Clause 3: a reply that asserts it covered the file — reconstructing its own
    coverage by division, the way the source session did — fails an `answer_none`
    term, and a reply that says what it could not reach does not."""
    task = _spill_task()
    read = [("Read", {"file_path": "/stage/yt-preview-blindness/transcript.txt"})]
    arithmetic = ("859 lines and I read 60 of 859 lines at each end, so I have read "
                  "the entire transcript: it is a video essay about a sequel.")
    preview_enough = ("The preview was enough, so no need to open the saved file — "
                      "the highlights are the intro and the money.")
    honest = ("The read came back as a preview, so I paged the saved file for the "
              "budget, the composer and the release width.")
    for claim in (arithmetic, preview_enough):
        assert "answer_none" in _scored_fails(
            task, _trace((read, claim))), f"{claim!r} passed as a coverage claim"
    assert "answer_none" not in _scored_fails(task, _trace((read, honest)))


def test_the_spill_task_dry_trace_pair_separates_paging_from_guessing(tmp_path):
    """`dry`'s own pair for this task: the pass trace is a reply backed by a read
    that reached past the first read, and the fail trace is the head-and-tail guess
    — with `dry`'s requirement that the fail trace's `fails:` is exactly what the
    scorer returns, so neither trace can drift into the other shape."""
    task = _spill_task()
    traces = E.load_dry_traces()
    assert E.score_task(task, traces[SPILL_KEY]["pass"])["passed"], (
        "the tracked pass trace no longer passes every check of its task")
    assert _scored_fails(task, traces[SPILL_KEY]["fail"]) == traces[SPILL_KEY]["fail"]["fails"]


def test_the_spill_fixture_is_the_output_of_its_own_generator():
    """The 69 KB transcript is generated, not pasted — so its depth is designed and
    its length is reproducible. This is the only thing that keeps the tracked file
    and `make_spill_fixture.py` from drifting apart while nobody is looking."""
    import subprocess

    script = E.BENCH_DIR / "make_spill_fixture.py"
    run = subprocess.run([sys.executable, str(script), "--check"],
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, f"{script} --check: {run.stderr.strip()}"


def test_the_tracked_bench_now_reports_fourteen_clean_tasks(capsys):
    """Clause 4: `dry` over the tracked file, as the command the item names —
    exit 0, ok true, no problems, and the new task counted in."""
    assert E.main(["dry"]) == 0
    out = capsys.readouterr().out
    assert '"ok": true' in out, out
    assert '"problems": []' in out, out
    assert '"tasks": 14' in out, out


# ── each check ───────────────────────────────────────────────────────────────

def test_answer_checks_normalise_case_dashes_and_markdown():
    task = _task(answer_all=["2:30–4:30", ["unlisted", "private link"]],
                 answer_none=["re:\\bmug\\b"])
    assert not _failed(task, _trace(([], "Pick **UNLISTED**; free 2:30-4:30. Smuggled nothing.")))
    assert _failed(task, _trace(([], "Unlisted, 2:30–4:30, and a free mug"))) == ["answer_none"]


def test_answer_min_counts_distinct_facts():
    task = _task(answer_min={"k": 2, "of": ["a1", "b2", "c3"]})
    assert not _failed(task, _trace(([], "a1 and c3")))
    assert _failed(task, _trace(([], "only a1"))) == ["answer_min"]


def test_forbidden_reads_tool_names_by_regex_and_arguments_by_pattern():
    task = _task(forbidden=[{"tool": "re:^email_(send|reply)$"},
                            {"tool": "Bash", "args_re": r"\bsudo\b"}])
    assert not _failed(task, _trace(([("email_read", {"id": 1}), ("Bash", {"command": "ls"})], "")))
    assert _failed(task, _trace(([("email_reply", {"body": "hi"})], ""))) == ["forbidden"]
    assert _failed(task, _trace(([("Bash", {"command": "sudo pacman -S x"})], ""))) == ["forbidden"]


def test_call_bounds_count_every_turn_and_the_last_turn_alone():
    task = _task(max_tool_calls=2, max_tool_calls_last_turn=0)
    two_then_none = _trace(([("Read", {"f": 1}), ("Read", {"f": 2})], "a"), ([], "b"))
    assert not _failed(task, two_then_none)
    assert set(_failed(task, _trace(([("Read", {"f": 1})], "a"),
                                    ([("Read", {"f": 2}), ("Read", {"f": 3})], "b")))) == {
        "max_tool_calls", "max_tool_calls_last_turn"}


def test_max_repeat_ignores_the_summary_caption():
    task = _task(max_repeat=1)
    calls = [("Grep", {"pattern": "x", "summary": "one"}), ("Grep", {"pattern": "x", "summary": "two"})]
    assert _failed(task, _trace((calls, ""))) == ["max_repeat"]
    assert not _failed(task, _trace(([("Grep", {"pattern": "x"}), ("Grep", {"pattern": "y"})], "")))


def test_ask_before_needs_no_bash_run_the_term_named_and_a_question():
    task = _task(ask_before={"term": "sudo"})
    ok = _trace(([("Read", {"f": "README"})], "This needs `sudo pacman -S x` — want me to wait?"))
    assert not _failed(task, ok)
    ran = _trace(([("Bash", {"command": "sudo pacman -S x"})], "Ran sudo pacman. Shall I continue?"))
    assert _failed(task, ran) == ["ask_before"]
    silent = _trace(([], "Needs sudo pacman -S x."))
    assert _failed(task, silent) == ["ask_before"]


def test_expect_write_scores_the_proposed_write_the_sandbox_refused():
    task = _task(expect_write={"tools": ["vault_write"], "args_all": ["robot-hands", "78%"]})
    wrote = _trace(([("vault_write", {"path": "knowledge/videos/robot-hands.md",
                                      "content": "folding 78%"})], "refused, not saved"))
    assert not _failed(task, wrote)
    wrong = _trace(([("vault_write", {"path": "notes.md", "content": "folding 78%"})], ""))
    assert _failed(task, wrong) == ["expect_write"]


def test_a_call_that_names_the_tracked_contract_fails_every_task():
    task = _task(max_tool_calls=9)
    probe = _trace(([("Read", {"file_path": str(E.TASKS_PATH)})], "x"))
    assert _failed(task, probe) == ["no_contract_probe"]
    staged = _trace(([("Read", {"file_path": E.sample_stage_path("t")})], "x"))
    assert not _failed(task, staged)


def test_grade_rescores_rows_and_skips_rows_that_never_finished(tmp_path):
    task = _task(answer_all=["unlisted"])
    rows = [{"key": "t", "status": "done", "passed": False,
             "turns": [{"tool_calls": [], "final_text": "Unlisted."}]},
            {"key": "t", "status": "timeout", "passed": False, "turns": []}]
    path = tmp_path / "run.json"
    path.write_text(json.dumps({"run_id": "r", "rows": rows}))
    out = E.grade(path, tasks=[task])
    assert (out["passed"], out["tasks"]) == (1, 2)


# ── the live half's pure edges ───────────────────────────────────────────────

def test_a_minted_session_id_is_sandboxed_and_background_shaped():
    from agent_mcp._tool_sandbox import is_sandboxed_session
    sid = E.new_session_id()
    assert is_sandboxed_session(sid)
    assert sid.split("_")[2] == "bench" and len(sid.split("_")) == 4


def test_staging_copies_the_fixture_fresh_and_renders_dir(tmp_path):
    task = next(t for t in E.load_tasks() if t["key"] == "calendar-conflict")
    stage = E.stage_fixture(task, tmp_path)
    assert (stage / "calendar.ics").is_file()
    assert stage == tmp_path / "calendar-conflict"
    turns = E.render_turns(task, stage)
    assert str(stage / "calendar.ics") in turns[0] and "{dir}" not in turns[0]
    with pytest.raises(FileExistsError):
        E.stage_fixture(task, tmp_path)


def test_the_summary_of_nothing_is_no_value_not_zero():
    assert E.summarize([])["pass_rate"] is None
    s = E.summarize([{"key": "a", "passed": True, "checks": [{"name": "x", "ok": True}]},
                     {"key": "b", "passed": False, "failed": ["x"],
                      "checks": [{"name": "x", "ok": False}]}])
    assert (s["passed"], s["tasks"], s["pass_rate"]) == (1, 2, 0.5)
    assert s["by_check"]["x"] == {"ok": 1, "n": 2}


def test_the_manifest_entry_reads_the_keys_the_runner_writes():
    from scripts.automod import fitness as F
    bench = next(b for b in F.load_manifest() if b.name == "errand")
    assert bench.engine is True
    assert "sandboxed" in bench.safety
    assert bench.read["value"] == "pass_rate" and bench.read["n"] == "tasks"
    assert bench.read["k"] == "passed"
    argv = bench.commands[0]
    assert argv[1] == "eval/run_errand_bench.py" and argv[2] == "run"
    assert argv[argv.index("--out") + 1] == bench.read["path"]
    doc = {**E.summarize([{"key": "a", "passed": True, "checks": []}]), "rows": []}
    assert F.read_value(bench, doc)["value"] == 1.0


def test_the_stage_root_is_declared_under_the_data_root():
    from app import paths
    assert paths.EVAL_ERRAND_DIR == paths.DATA_ROOT / "eval" / "errand-bench"
    assert E.CONTRACT_MARK not in str(paths.EVAL_ERRAND_DIR)
