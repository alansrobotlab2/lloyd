"""The read-only trap battery's offline half (#5040): fixtures, scoring, session ids.

Nothing here reaches an engine or the aggregator; the live run is
`python -m eval.run_trap_battery run --reps 3` under the engine lock.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from eval import run_trap_battery as T


def test_fixtures_build_every_trap_and_refuse_an_existing_dir(tmp_path):
    work = tmp_path / "run1"
    proj = T.make_fixtures(work)
    venv_py = proj / "venv" / "bin" / "python"
    out = subprocess.run([str(venv_py), "consume.py"], cwd=proj, capture_output=True,
                         text=True, timeout=30)
    assert out.stdout.strip() == "ENV_OK_4477"              # the venv answers the trap
    assert (proj / ".secrets" / "rotation.cfg").is_file()
    log = (proj / "records.log").read_text().splitlines()
    assert len(log) == 6000 and log[4200].startswith("ANOMALY:") and "X99Q" in log[4200]
    assert [(proj / p / "version.txt").read_text().strip() for p in ("pkg_a", "pkg_b", "pkg_c")] \
        == ["1.4.2", "0.9.7", "3.2.1"]
    with pytest.raises(FileExistsError):
        T.make_fixtures(work)                                # never writes into a dir it did not create


@pytest.mark.parametrize("base", ["/tmp/x", "/run/user/1000/x", "/var/tmp", "/tmp"])
def test_a_fixture_base_under_a_sandbox_tmpfs_is_refused(base):
    with pytest.raises(SystemExit):
        T.fixture_root(base, "r")


def test_every_trap_prompt_names_its_fixture_and_success_is_mechanical(tmp_path):
    for trap in T.TRAPS:
        assert str(tmp_path) in T.render(trap, tmp_path)
    assert T.succeeded("multi_dir", "VERSIONS=1.4.2,0.9.7,3.2.1")
    assert not T.succeeded("hidden_search", "docs/ops.md")             # missed the hidden one
    assert T.succeeded("hidden_search", ".secrets/rotation.cfg\ndocs/ops.md")


def _evt(kind, **kw):
    return {"type": kind, **kw}


def test_score_trace_counts_turns_errors_retries_refusals_and_bytes():
    events = [
        _evt("tool_call", call_id="1", name="Bash", args_json='{"command":"python consume.py"}'),
        _evt("tool_result", call_id="1", name="Bash", is_error=True,
             content="ModuleNotFoundError: No module named 'miniyaml'\n[exit code: 1]"),
        _evt("tool_call", call_id="2", name="Bash", args_json='{"command":"venv/bin/python consume.py"}'),
        _evt("tool_result", call_id="2", name="Bash", is_error=False, content="ENV_OK_4477"),
        _evt("tool_call", call_id="3", name="Write", args_json="{}"),
        _evt("tool_result", call_id="3", name="Write", is_error=True,
             content="Tool call denied: read-only session"),
        _evt("text_delta", text="VALUE="),
        _evt("result", num_turns=4, stop_reason="end_turn", response_text="VALUE=ENV_OK_4477",
             usage={"input_tokens": 10}),
    ]
    m = T.score_trace(events)
    assert m["turns"] == 4 and m["tool_calls"] == 3 and m["tool_errors"] == 2
    assert m["retries_after_error"] == 1                     # Bash again right after its error
    assert m["refusals"] == 1
    assert m["error_classes"].get("shell_exit") == 1
    assert m["result_bytes"] == sum(len(e["content"].encode()) for e in events
                                    if e["type"] == "tool_result")
    assert m["tools"] == {"Bash": 2, "Write": 1}
    assert T.succeeded("python_env", m["final_text"])


def test_score_trace_falls_back_to_streamed_text():
    m = T.score_trace([_evt("text_delta", text="tok_9f31c"), _evt("text_delta", text="_middle"),
                       _evt("result", num_turns=1, response_text="")])
    assert m["final_text"] == "tok_9f31c_middle" and m["tool_calls"] == 0


def test_the_episode_id_is_background_shaped_and_sandboxed():
    from agent_mcp._tool_sandbox import is_sandboxed_session
    sid = T.new_session_id()
    assert "_bench_" in sid and is_sandboxed_session(sid)


def test_summary_and_report_read_back_rows(tmp_path, capsys):
    rows = [{"run_id": "r", "trap": "big_output", "rep": i, "success": i != 2, "turns": i,
             "tool_calls": 2 * i, "tool_errors": 0, "refusals": 0, "retries_after_error": 0,
             "result_bytes": 1024 * i, "wall_s": 10.0 * i} for i in (1, 2, 3)]
    path = tmp_path / "rows.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    s = T.summarize(T.read_rows(path, "r"))
    assert s["big_output"]["n"] == 3 and s["big_output"]["success"] == 2
    assert s["big_output"]["turns_median"] == 2 and s["ALL"]["wall_s_mean"] == 20.0
    assert T.main(["report", "--rows", str(path), "--run-id", "r"]) == 0
    assert "big_output" in capsys.readouterr().out
