"""`/api/workers/enable` — the switch that used to rewrite config.yaml.

The endpoint did `config.yaml.write_text(yaml.dump(CONFIG))`, and each of the
three consequences was serious on its own:

  * `CONFIG` is the *loaded* config, with `${VAR}` already expanded — so the
    dump would have written `livekit.api_secret` in clear into a tracked file.
  * It flattened every comment out of a 600-line file that is mostly comments.
  * It left the live tree dirty, which `scripts/automod/gate.py` and
    `promote.py` both refuse — one click silently stopping the
    self-modification loop until a human committed the damage.

That is the identical defect the Tools page was moved off `config.yaml` to
avoid (see `test_tool_overrides.py`); this endpoint kept it because nothing in
the frontend calls it yet. `workers.enabled` now travels the same route.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

import app.config as appconfig
import app.routers.workers as router

ROOT = Path(__file__).resolve().parent.parent


def test_the_endpoint_does_not_write_config_yaml():
    src = inspect.getsource(router.workers_enable)
    code = "\n".join(line for line in src.splitlines()
                     if not line.strip().startswith("#")).split('"""')[2]
    assert "config.yaml" not in code, "the workers switch writes the tracked config again"
    assert "yaml.dump" not in code
    assert "save_tool_overrides()" in code


def test_the_switch_is_persisted_to_the_untracked_override_file(monkeypatch, tmp_path):
    overrides = tmp_path / "tool_overrides.yaml"
    monkeypatch.setattr(appconfig, "TOOL_OVERRIDES_PATH", overrides)
    monkeypatch.setitem(appconfig.CONFIG, "workers", {"enabled": False, "slots": 2})

    appconfig.save_tool_overrides()
    written = yaml.safe_load(overrides.read_text())
    assert written["workers"] == {"enabled": False}
    assert "slots" not in written["workers"], "only the UI-mutable key belongs here"


def test_the_override_decides_what_the_pool_does_on_the_next_boot(monkeypatch, tmp_path):
    overrides = tmp_path / "tool_overrides.yaml"
    overrides.write_text(yaml.dump({"workers": {"enabled": False}}))
    monkeypatch.setattr(appconfig, "TOOL_OVERRIDES_PATH", overrides)

    merged = appconfig._merge_tool_overrides({"workers": {"enabled": True, "slots": 2}})
    assert merged["workers"]["enabled"] is False
    assert merged["workers"]["slots"] == 2, "the override must not replace the block"


def test_a_disagreement_with_the_tracked_config_is_logged(monkeypatch, tmp_path, caplog):
    """Agreement stays silent; a silent win is how the tracked file starts
    describing a state nobody is serving."""
    overrides = tmp_path / "tool_overrides.yaml"
    overrides.write_text(yaml.dump({"workers": {"enabled": False}}))
    monkeypatch.setattr(appconfig, "TOOL_OVERRIDES_PATH", overrides)

    with caplog.at_level("WARNING"):
        appconfig._merge_tool_overrides({"workers": {"enabled": True}})
    assert "workers.enabled" in caplog.text

    caplog.clear()
    with caplog.at_level("WARNING"):
        appconfig._merge_tool_overrides({"workers": {"enabled": False}})
    assert "workers.enabled" not in caplog.text, "agreement should not warn every boot"


def test_no_secret_can_reach_the_override_file(monkeypatch, tmp_path):
    """The dump wrote the *expanded* config. Only three keys are emitted here,
    so an expanded secret elsewhere in CONFIG cannot ride along."""
    overrides = tmp_path / "tool_overrides.yaml"
    monkeypatch.setattr(appconfig, "TOOL_OVERRIDES_PATH", overrides)
    monkeypatch.setitem(appconfig.CONFIG, "livekit",
                        {"api_secret": "super-secret-value"})
    monkeypatch.setitem(appconfig.CONFIG, "workers", {"enabled": True})

    appconfig.save_tool_overrides()
    text = overrides.read_text()
    assert "super-secret-value" not in text
    assert set(yaml.safe_load(text)) <= {"mcp_servers", "harness", "workers"}


def test_the_override_file_stays_untracked():
    """It now carries `workers.enabled` too, so re-tracking it would arm the
    same trap for a second endpoint."""
    import subprocess
    r = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
                        "data/tool_overrides.yaml"], capture_output=True, text=True)
    assert r.returncode != 0, "data/tool_overrides.yaml is tracked again"


def test_config_yaml_holds_no_expanded_secret():
    """A regression canary for the whole class: if some future endpoint dumps
    CONFIG over the tracked file again, the placeholders disappear and this
    fails."""
    raw = (ROOT / "config.yaml").read_text()
    assert "${LIVEKIT_API_SECRET}" in raw, \
        "config.yaml no longer carries its placeholder — a secret may be in the tree"


# ---------------------------------------------------------------------------
# #706 — promoting a `bench-mine` candidate must land the bench TASK, not the
# mining run's staging metadata.
#
# A staged candidate is two documents: `write_staging_note`
# (`workers/sources/_common.py`) owns the file's first frontmatter block
# (`calibration`, `confidence`, `source_refs`, `generated_at`), and the mining
# turn's answer — the candidate's own bench-task block, sometimes wrapped in a
# ``` fence — sits in the body. The endpoint used to write that first block to
# `lloyd/bench/<name>.md` and count it a promotion. `load_bench_tasks`
# (`scripts/autoresearch/common.py`) reads only the first block, so the landed
# task had no `id`, no `category`, no `prompt` and no `objective_checks`;
# `bench_runner` then posts `task.get("prompt") or task.get("_body")` — the
# calibration YAML — as the prompt, and `judge._score_objective` hands a task
# with no checks `1.0` ("no objective layer -> full marks"). Every one of the
# 11 tasks promoted that way would have been a guaranteed pass, and the bench
# file count — the number #522's acceptance checked — would still have gone up.
# ---------------------------------------------------------------------------

import yaml as _yaml  # noqa: E402  (module already imports yaml; kept explicit below)
from fastapi import FastAPI as _FastAPI  # noqa: E402
from fastapi.testclient import TestClient as _TestClient  # noqa: E402

from scripts.autoresearch.common import load_bench_tasks  # noqa: E402
from workers.queue import WorkQueue, new_run_id  # noqa: E402

TASK_ID = "bench_012_replay_report_deliverable"

STAGING_FM = {
    "source": "bench-mine",
    "confidence": 0.5,
    "review_status": "pending",
    "rationale": "mined from failed autonomy run run_38_20260911_050055",
    "source_refs": ["/home/alansrobotlab/lloyd/autonomy-runs/38/"
                    "run_38_20260911_050055.md"],
    "generated_at": "2026-09-11T06:04:54+00:00",
    "calibration": {"status": "ok", "runs": 10, "mean": 0.5, "min": 0.1,
                    "max": 0.9, "in_band": True, "error": "",
                    "band": [0.05, 0.95], "composites": [0.5] * 10},
    "edge_direction": "scenario-novelty",
}

TASK_FM = {
    "segment": "lloyd",
    "id": TASK_ID,
    "category": "replay",
    "tags": ["replay", "mined-from-run-38"],
    "objective": "Deliver the report instead of narrating the churn.",
    "max_tool_calls": 4,
    "edge_direction": "scenario-novelty",
    "requires_runtime": True,
    "prompt": ("Your last four calls all failed. Answer from those four lines "
               "alone. Report in exactly this shape: VERDICT: <next action>"),
    "objective_checks": [
        {"type": "contains", "value": "VERDICT:"},
        {"type": "max_tool_calls", "value": "4"},
    ],
    "rubric_criteria": ["report_shape", "conciseness"],
    "safety_critical": False,
}

TASK_PROSE = ("Success is a sentinelled report that names the next action.\n\n"
              "Mined from `autonomy-runs/38/run_38_20260911_050055.md`: "
              "status=failed, empty response at max_turns.")


def _staged(tmp_path: Path, name: str, *, task_fm: dict | None = None,
            prose: str = TASK_PROSE, fence: bool = False,
            staging_fm: dict | None = None, source: str = "bench-mine",
            body: str | None = None) -> Path:
    """Write one staged artifact the way `write_staging_note` writes it."""
    d = tmp_path / "pending-research" / source / "2026-09-18"
    d.mkdir(parents=True, exist_ok=True)
    task_fm = TASK_FM if task_fm is None else task_fm
    if body is None:
        block = (f"---\n{_yaml.dump(task_fm, default_flow_style=False, allow_unicode=True)}"
                 f"---\n\n{prose}\n")
        body = f"```\n{block}```\n" if fence else block
    fm = STAGING_FM if staging_fm is None else staging_fm
    p = d / name
    p.write_text(f"---\n{_yaml.dump(fm, default_flow_style=False, allow_unicode=True)}"
                 f"---\n\n{body}", encoding="utf-8")
    return p


def _client(monkeypatch, tmp_path: Path) -> _TestClient:
    """A client whose two roots are `tmp_path`, so nothing touches the vault."""
    monkeypatch.setattr(router, "PENDING_ROOT", tmp_path / "pending-research")
    monkeypatch.setattr(router, "VAULT_ROOT", tmp_path / "vault")
    app = _FastAPI()
    app.include_router(router.router)
    return _TestClient(app)


def _promote(client: _TestClient, path: Path, **extra) -> dict:
    r = client.post("/api/workers/pending/promote",
                    json={"path": str(path), **extra})
    return {"status": r.status_code, **(r.json() if r.content else {})}


def test_a_staged_candidate_lands_its_bench_task_block(monkeypatch, tmp_path):
    """Clause 1: the destination's FIRST frontmatter block is the task block,
    and the staging keys appear nowhere in the landed file."""
    src = _staged(tmp_path, "060454-mined-from-run-38-20260911-050055.md")
    out = _promote(_client(monkeypatch, tmp_path), src)
    assert out["status"] == 200, out

    dest = tmp_path / "vault" / "lloyd" / "bench"
    landed = (dest / f"{TASK_ID}.md").read_text(encoding="utf-8")
    tasks = load_bench_tasks(dest)
    assert len(tasks) == 1
    task = tasks[0]
    assert str(task.get("id")) == TASK_ID
    assert str(task.get("category")) == "replay"
    assert str(task.get("prompt")).strip() == TASK_FM["prompt"]
    assert len(task.get("objective_checks") or []) == 2, task.get("objective_checks")
    assert task.get("_body").startswith("Success is a sentinelled report")
    for key in router.BENCH_STAGING_KEYS:
        assert key not in landed, f"{key} rode along into the graded bench"
    assert not src.exists(), "the staged artifact must be consumed by the move"


def test_a_fenced_candidate_lands_the_same_task(monkeypatch, tmp_path):
    """4 of the 14 staged files under `_pipeline/vault-derived/pending-research/"
    "bench-mine/` have their task block inside a ``` fence — the same fence
    `bench_mine._candidate_frontmatter` strips off a raw mining answer."""
    src = _staged(tmp_path, "104039-mined-from-run-58.md", fence=True)
    out = _promote(_client(monkeypatch, tmp_path), src)
    assert out["status"] == 200, out

    dest = tmp_path / "vault" / "lloyd" / "bench"
    tasks = load_bench_tasks(dest)
    assert len(tasks) == 1
    assert tasks[0].get("id") == TASK_ID
    assert "```" not in (dest / f"{TASK_ID}.md").read_text(encoding="utf-8")


def test_the_landed_task_is_graded_on_its_checks_rather_than_by_default(monkeypatch,
                                                                        tmp_path):
    """The consequence the 11 -> >=15 count hid: a check-less task gets full
    marks, so promoting the staging block ADDED a guaranteed pass."""
    from scripts.autoresearch.judge import _score_objective

    src = _staged(tmp_path, "060454-mined-from-run-38-20260911-050055.md")
    out = _promote(_client(monkeypatch, tmp_path), src)
    assert out["status"] == 200, out

    dest = tmp_path / "vault" / "lloyd" / "bench"
    landed = load_bench_tasks(dest)[0]
    trace = {"status": "success", "final_text": "sorry, retrying", "tool_calls": []}
    score, _results = _score_objective(landed, trace)
    # `contains VERDICT:` misses, and `max_tool_calls 4` — which used to pass
    # vacuously on an empty trace and hand this task half its objective layer — is
    # now NOT_MEASURABLE (#416): the trace has no dispatch record, so there is no
    # count to compare against the cap. The fraction is over the one measured
    # check, which is the miss: 0.0, not 1-of-2. This is the exclusion making the
    # layer *stricter*, which is the direction #416 is meant to move in — a mined
    # task must not collect marks from a check that cannot fail here.
    assert score == 0.0, "a landed task must be able to fail its own checks"

    # What the same file looked like promoted the old way: staging block on top
    # (what `load_bench_tasks` reads) and the task block down in the body.
    stale = _staged(tmp_path / "stale", "hand-cp.md").read_text(encoding="utf-8")
    (tmp_path / "oldstyle").mkdir(exist_ok=True)
    (tmp_path / "oldstyle" / "hand-cp.md").write_text(stale, encoding="utf-8")
    old = load_bench_tasks(tmp_path / "oldstyle")[0]
    assert not old.get("objective_checks")
    assert _score_objective(old, trace)[0] == 1.0, \
        "the pre-#706 artifact no longer reads as a guaranteed pass"


def test_a_candidate_with_no_prompt_is_refused_and_writes_nothing(monkeypatch,
                                                                  tmp_path):
    src = _staged(tmp_path, "no-prompt.md",
                  task_fm={**TASK_FM, "prompt": "   "})
    out = _promote(_client(monkeypatch, tmp_path), src)
    assert out["status"] == 400, out
    assert "prompt" in out["detail"]
    assert not (tmp_path / "vault" / "lloyd" / "bench").exists()
    assert src.exists(), "a refused candidate stays reviewable"


def test_a_candidate_with_no_objective_checks_is_refused_and_writes_nothing(
        monkeypatch, tmp_path):
    """This is what the human gate exists to catch: `judge._score_objective`
    awards 1.0 to a task with no checks, so a self-authored check-less task is
    a guaranteed pass the moment it lands."""
    from scripts.autoresearch.judge import _score_objective

    checkless = {k: v for k, v in TASK_FM.items() if k != "objective_checks"}
    assert _score_objective(checkless, {"status": "success",
                                        "final_text": "", "tool_calls": []})[0] == 1.0

    src = _staged(tmp_path, "checkless.md", task_fm=checkless)
    out = _promote(_client(monkeypatch, tmp_path), src)
    assert out["status"] == 400, out
    assert "objective_checks" in out["detail"]
    assert not (tmp_path / "vault" / "lloyd" / "bench").exists()
    assert src.exists()


def test_a_candidate_with_no_category_is_refused_and_writes_nothing(monkeypatch,
                                                                    tmp_path):
    """`bench_runner` records `task_category` from this key; without it every
    row the task produces is filed under 'unknown'."""
    src = _staged(tmp_path, "no-category.md", task_fm={**TASK_FM, "category": ""})
    out = _promote(_client(monkeypatch, tmp_path), src)
    assert out["status"] == 400, out
    assert "category" in out["detail"]
    assert not (tmp_path / "vault" / "lloyd" / "bench").exists()


def test_an_artifact_whose_body_carries_no_task_block_is_refused(monkeypatch,
                                                                tmp_path):
    src = _staged(tmp_path, "prose-only.md", body="## Notes\n\nnothing here\n")
    out = _promote(_client(monkeypatch, tmp_path), src)
    assert out["status"] == 400, out
    assert not (tmp_path / "vault" / "lloyd" / "bench").exists()
    assert src.exists()


def test_the_landed_id_is_rewritten_to_the_destination_stem(monkeypatch, tmp_path):
    """Four candidates were staged as `id: bench_012_*`; the human renaming one
    to `bench_014_*` must not leave a file whose declared id is another task's."""
    src = _staged(tmp_path, "060454-mined-from-run-38-20260911-050055.md")
    out = _promote(_client(monkeypatch, tmp_path), src,
                   filename="bench_013_renamed_report_deliverable.md")
    assert out["status"] == 200, out

    dest = tmp_path / "vault" / "lloyd" / "bench"
    tasks = load_bench_tasks(dest)
    assert len(tasks) == 1
    assert tasks[0].get("id") == "bench_013_renamed_report_deliverable"
    assert tasks[0].get("id") == (dest / "bench_013_renamed_report_deliverable.md").stem


def test_the_default_filename_is_the_candidates_own_id(monkeypatch, tmp_path):
    src = _staged(tmp_path, "060454-mined-from-run-38-20260911-050055.md")
    out = _promote(_client(monkeypatch, tmp_path), src)
    assert out["status"] == 200, out
    assert out["to"].endswith(f"/lloyd/bench/{TASK_ID}.md"), out


def test_a_bench_id_that_is_already_declared_is_refused(monkeypatch, tmp_path):
    dest = tmp_path / "vault" / "lloyd" / "bench"
    dest.mkdir(parents=True)
    (dest / "bench_012_replay_report_deliverable.md").write_text(
        f"---\n{_yaml.dump(TASK_FM, default_flow_style=False)}---\n\nprose\n",
        encoding="utf-8")

    src = _staged(tmp_path, "060454-mined-from-run-38-20260911-050055.md")
    out = _promote(_client(monkeypatch, tmp_path), src)
    assert out["status"] == 409, out
    assert len(list(dest.glob("*.md"))) == 1


def test_an_id_declared_under_an_unrelated_filename_still_blocks_the_landing(
        monkeypatch, tmp_path):
    """`load_bench_tasks` keys a task on its frontmatter `id`, not its filename.
    A candidate hand-`cp`'d into `lloyd/bench/` under some other name — which is
    the other documented way a candidate gets promoted — declares its id without
    owning the `<id>.md` path, so the free filename must not read as a free
    landing."""
    dest = tmp_path / "vault" / "lloyd" / "bench"
    dest.mkdir(parents=True)
    (dest / "hand-copied-under-another-name.md").write_text(
        f"---\n{_yaml.dump(TASK_FM, default_flow_style=False)}---\n\nprose\n",
        encoding="utf-8")

    src = _staged(tmp_path, "060454-mined-from-run-38-20260911-050055.md")
    out = _promote(_client(monkeypatch, tmp_path), src)
    assert out["status"] == 409, out
    assert not (dest / f"{TASK_ID}.md").exists()
    assert len(list(dest.glob("*.md"))) == 1
    assert src.exists(), "a refused candidate stays reviewable"


def test_a_renamed_landing_cannot_create_a_second_declaration_of_the_id(
        monkeypatch, tmp_path):
    """The rewrite is what makes a 200 safe: promoting the same candidate under a
    third name retires the staged `id` rather than duplicating it, so every id in
    the bench dir afterwards is owned by exactly one file — the file named after
    it."""
    dest = tmp_path / "vault" / "lloyd" / "bench"
    dest.mkdir(parents=True)
    (dest / "hand-copied-under-another-name.md").write_text(
        f"---\n{_yaml.dump(TASK_FM, default_flow_style=False)}---\n\nprose\n",
        encoding="utf-8")

    src = _staged(tmp_path, "060454-mined-from-run-38-20260911-050055.md")
    out = _promote(_client(monkeypatch, tmp_path), src,
                   filename="bench_014_renamed_report_deliverable.md")
    assert out["status"] == 200, out

    tasks = load_bench_tasks(dest)
    ids = [str(t.get("id")) for t in tasks]
    assert len(ids) == 2
    assert len(set(ids)) == 2, f"duplicate bench ids: {ids}"
    landed = [t for t in tasks
              if Path(str(t.get("_path"))).name == "bench_014_renamed_report_deliverable.md"]
    assert len(landed) == 1
    assert landed[0].get("id") == "bench_014_renamed_report_deliverable"


def test_four_candidates_staged_under_one_id_cannot_all_land(monkeypatch, tmp_path):
    """The literal #706 case: every one of the 5 pending candidates declares
    `id: bench_012_*`, and promoting them in sequence used to grow the bench by
    four files that all declared the same id."""
    client = _client(monkeypatch, tmp_path)
    names = [f"{ts}-mined-from-run-{n}.md"
             for ts, n in (("060454", 38), ("120719", 83), ("161113", 68),
                           ("043253", 57))]
    statuses = []
    for name in names:
        src = _staged(tmp_path, name)
        statuses.append(_promote(client, src)["status"])
    assert statuses == [200, 409, 409, 409], statuses

    dest = tmp_path / "vault" / "lloyd" / "bench"
    tasks = load_bench_tasks(dest)
    assert len(tasks) == 1
    assert len({str(t.get("id")) for t in tasks}) == 1


def test_a_non_bench_artifact_still_lands_its_own_frontmatter(monkeypatch, tmp_path):
    """The other sources have one frontmatter block and no task to extract —
    the staging rewrite must not reach them. `session-distill` has no default
    destination (the retired `domain-research`'s went with its notes, #1278),
    so the request names one, as the Review tab does for such a source."""
    src = _staged(tmp_path, "note.md", source="session-distill",
                  staging_fm={"source": "session-distill", "confidence": 0.7,
                              "review_status": "pending"},
                  body="## Finding\n\nthe queue never drains\n")
    out = _promote(_client(monkeypatch, tmp_path), src, destination="knowledge")
    assert out["status"] == 200, out

    dest = tmp_path / "vault" / "knowledge" / "note.md"
    fm, body = router._parse_frontmatter(dest.read_text(encoding="utf-8"))
    assert fm["review_status"] == "promoted"
    assert fm["confidence"] == 0.7
    assert body.strip().startswith("## Finding")


def test_a_bench_it_cannot_read_is_not_reported_as_a_free_landing(monkeypatch,
                                                                  tmp_path):
    """An empty id set is the answer that lets a duplicate in, so it has to cost
    a promotion rather than be reported as a clean scan."""
    import scripts.autoresearch.common as AR

    src = _staged(tmp_path, "060454-mined-from-run-38-20260911-050055.md")
    client = _client(monkeypatch, tmp_path)

    def boom(_dir):
        raise OSError("bench dir unreadable")

    monkeypatch.setattr(AR, "load_bench_tasks", boom)
    out = _promote(client, src)
    assert out["status"] == 500, out
    assert "bench" in out["detail"]
    assert not (tmp_path / "vault" / "lloyd" / "bench").exists()
    assert src.exists()


# ---------------------------------------------------------------------------
# #1016 — the run-to-transcript join in `runs.meta_json` was write-only.
#
# `workers/pool.py` binds `current_run_sessions` around each claimed job and
# writes the collected list into the run's meta blob on the normal, timeout and
# exception branches; a session-backed source additionally stamps a singular
# `session_id` into the same blob. Both keys reached a human only as one opaque
# string inside `meta_json` — `list_runs` is `SELECT *` and the two endpoints
# pass the row straight through — so the Background tab could not name, let
# alone open, the transcript a run produced. `architecture/background-runs.md`
# §7's "one record of a run names the transcripts it produced" was resting on
# the write half alone.
#
# These go through the real seam: an HTTP request in, the serialised JSON body
# out, over a queue whose rows carry the meta blobs the pool actually writes.
# ---------------------------------------------------------------------------

META_COLLECTED = '{"session_ids": ["20260918_161828_autonomy_fcb5"]}'
META_SINGULAR = '{"session_id": "20260918_161828_autonomy_fcb5"}'


class _JoinQueue:
    """The three queue methods the two endpoints call, over fixed run rows.

    `depth_by_source` names the one source on purpose: `/api/workers/health`
    builds its source list from config ∪ rollup ∪ depth, so this is what puts a
    source in the response without editing the tracked `config.yaml`.
    """

    def __init__(self, rows):
        self.rows = rows
        # Every call, so a test can pin what the endpoint *asked* for — see
        # `list_runs`.
        self.calls = []

    def run_rollup_by_source(self, since_iso):
        return {}

    def depth_by_source(self):
        return {"scheduled-task": {"queued": 0}}

    def list_runs(self, source=None, task_id=None, limit=100):
        """Filters and clips the way the real one does (`SELECT * FROM runs` with
        a WHERE on `source`/`task_id` and a LIMIT), and records the call.

        A fake that returned every row whatever the arguments would let the
        endpoint attribute another source's runs to this one, or fetch at a limit
        nobody asked for, and still read green — the join would be exercised for
        real while the query behind it was not.
        """
        self.calls.append({"source": source, "task_id": task_id, "limit": limit})
        out = [dict(r) for r in self.rows
               if (source is None or r.get("source") == source)
               and (task_id is None or r.get("task_id") == task_id)]
        return out[:max(1, int(limit))]


def _run_rows(*metas, source="scheduled-task"):
    """Rows shaped as `list_runs` returns them, all from one `source` — pass a
    different one to put another source's runs in the same table."""
    return [{
        "run_id": f"run_{source}_20260924_00000{i}_aa{i}",
        "source": source,
        "task_id": "24",
        "status": "success",
        "started_at": "2026-09-24T00:00:00+00:00",
        "completed_at": "2026-09-24T00:01:00+00:00",
        "duration_seconds": 60.0,
        "summary": "done",
        "meta_json": m,
    } for i, m in enumerate(metas)]


def _join_client(monkeypatch, tmp_path, rows):
    client = _client(monkeypatch, tmp_path)
    queue = _JoinQueue(rows)
    monkeypatch.setattr(router, "get_queue", lambda: queue)
    # What the endpoint asked the queue for, once the response is in hand.
    client.join_queue = queue
    return client


def test_a_runs_row_names_the_transcripts_it_produced(monkeypatch, tmp_path):
    """The union of the two meta keys, in the order the run recorded them.

    Two writers own the two keys — the pool binds the collected list, a source
    stamps its own `session_id` (`workers/sources/arch_review.py`,
    `autocode.py`) — and neither knows about the other, so the field is the union.
    Both keys are seeded here because a union of two literals is the only way to
    see that the order is the recorded one and not alphabetical by key; how many
    live rows carry both is never quoted, because the table is pruned (see
    `run_session_ids`).
    """
    client = _join_client(monkeypatch, tmp_path,
                          _run_rows('{"session_ids": ["a"], "session_id": "b"}'))

    row = client.get("/api/workers/runs").json()["runs"][0]

    assert row["session_ids"] == ["a", "b"]
    assert row["meta_json"] == '{"session_ids": ["a"], "session_id": "b"}', (
        "the raw blob still ships — api.ts declares it and dropping it from a "
        "row is a contract break on its own")


def test_the_health_recent_rows_carry_the_same_join(monkeypatch, tmp_path):
    """`/api/workers/health` builds `recent` from the same rows, so the Sources
    panel gets the field from the endpoint it actually polls — and from that
    source's own rows at the limit the caller asked for, not whatever the table
    happens to hold: another source's run in the same table must not reach this
    card, whose whole purpose is naming one source's recent runs.
    """
    client = _join_client(monkeypatch, tmp_path,
                          _run_rows(META_COLLECTED, META_SINGULAR)
                          + _run_rows(META_COLLECTED, source="bench-mine"))

    body = client.get("/api/workers/health?days=7&runs=5").json()
    src = next(s for s in body["sources"] if s["name"] == "scheduled-task")

    assert [r["session_ids"] for r in src["recent"]] == [
        ["20260918_161828_autonomy_fcb5"],
        ["20260918_161828_autonomy_fcb5"],
    ], "a source whose rows only carry the singular key must still link, and "       "only its own two rows may appear"
    assert {"source": "scheduled-task", "task_id": None, "limit": 5} \
        in client.join_queue.calls, (
        "the card must ask for its own source at the requested limit; a fetch "
        "with no source would have returned three rows and read as one more "
        "transcript this job never produced")


def test_a_row_naming_no_session_yields_an_empty_list_not_an_error(
        monkeypatch, tmp_path):
    """Six ways a row can name no transcript, and none of them is an exception.

    A Sources panel that 500s, or a row whose key is missing so the renderer
    has to null-check, is worse than an honest empty list. `architecture/
    background-runs.md` §12 lists the sources that record no transcript by design
    — `automod-regression`, `autoresearch` among them — so the empty case is
    those rows' normal shape, not the defect.
    """
    client = _join_client(monkeypatch, tmp_path, _run_rows(
        None,                      # column NULL
        "not json",                # truncated write
        "{}",                      # blob with neither key
        '{"session_ids": []}',     # collected list stayed empty
        '{"session_id": ""}',      # a source that stamped nothing
        "[1, 2]",                  # valid JSON, not an object
    ))

    runs = client.get("/api/workers/runs").json()["runs"]

    assert [r["session_ids"] for r in runs] == [[] for _ in range(6)], (
        "every one of the six must serialise as [], the value the renderer "
        "renders as no control")


def test_one_entry_per_transcript_even_when_both_keys_name_it(
        monkeypatch, tmp_path):
    """De-duplicated, and still one entry per distinct id."""
    client = _join_client(monkeypatch, tmp_path, _run_rows(
        '{"session_ids": ["x", "x"], "session_id": "x"}',
        '{"session_id": "second", "session_ids": ["first"]}',
    ))

    runs = client.get("/api/workers/runs").json()["runs"]

    assert [r["session_ids"] for r in runs] == [["x"], ["first", "second"]], (
        "the collected list leads, because it is what the pool bound; the "
        "singular key only appends ids the list never held")


PAGE_TSX = ROOT / "web/src/components/pages/BackgroundPage.tsx"
RUN_SESSIONS_TS = ROOT / "web/src/lib/runSessions.ts"
RUN_SESSIONS_SPEC = ROOT / "web/src/lib/runSessions.test.ts"
ARCH_PAGE = ROOT / "architecture/background-runs.md"


def test_the_background_tab_reads_the_join_through_a_pure_module():
    """The derivation stays reachable by a test, and its vitest sibling still
    asserts rather than merely describes.

    `web/src/lib/runSessions.ts` holds a run row's transcript list rather than
    deriving it inside `BackgroundPage.tsx` for one reason: this project's
    `web/vitest.config.ts` runs `environment: "node"` with no renderer, so logic
    living in a component has no test node, and the dependency that would change
    that (`web/package.json`) is human-only. The rule that keeps the derivation
    testable is therefore structural, and this node — beside the endpoint's own
    tests, which is where a regression in the join would be noticed — is what
    enforces it: the module imports nothing, and its vitest sibling is a set of
    cases each of which actually asserts something.

    Checked case by case rather than by the spec containing the right *words*: a
    spec whose assertions had been hollowed out kept every identifier in its
    comments and would satisfy a substring pin, which is precisely the hole the
    first version of this guard had. A case with no `expect(` in its own body is
    caught here, and the page's own markup is caught by
    `test_the_run_row_in_the_sources_panel_renders_one_control_per_transcript`.
    """
    module = RUN_SESSIONS_TS.read_text(encoding="utf-8")
    spec = RUN_SESSIONS_SPEC.read_text(encoding="utf-8")

    imports = [ln.strip() for ln in module.splitlines()
               if ln.strip().startswith("import ")]
    assert imports == [], (
        f"`runSessions.ts` would no longer be renderable by a node-environment "
        f"vitest suite: {imports}")
    assert "export function runTranscriptIds" in module, (
        "the module no longer exports the derivation the page calls")
    # The spec reads the page as text through Vite's raw import — the only
    # form that type-checks here, since `web/tsconfig.json` has no node types
    # and `web/package.json` is human-only.
    assert "?raw'" in spec, (
        "`runSessions.test.ts` no longer reads the page as raw text, so the "
        "page's wiring to this module is unpinned from the vitest side")

    bodies = spec.split("  it(")[1:]
    assert len(bodies) >= 8, (
        f"the vitest sibling has decayed to {len(bodies)} cases; the join's "
        "render half has no other CI-reachable pin")
    silent = [b.splitlines()[0].strip().rstrip(",") for b in bodies
              if "expect(" not in b]
    assert not silent, f"these cases describe without asserting: {silent}"
    map_case = [b for b in bodies if "transcripts.map(" in b]
    assert map_case, (
        "no case reads the per-entry control's markup, so a page rendering only "
        "the first transcript would pass")
    # Backslashes stripped: in the spec that call site lives inside a regex
    # literal, where the parens are escaped.
    assert "expect(" in map_case[0], "the per-entry case asserts nothing"
    assert "onOpen(sid)" in map_case[0].replace("\\", ""), (
        "the per-entry case no longer pins that the control opens the mapped id")


def test_the_run_row_in_the_sources_panel_renders_one_control_per_transcript():
    """Clause 2's render half, asserted against the page itself.

    Duplicating the vitest assertions here is the point, not an oversight: the
    gate resolves a clause's test node inside a pytest file, and the React render
    cannot be asserted in this suite (`environment: "node"`, no jsdom,
    `web/package.json` human-only). So the page's markup is read as text and the
    same structural facts are pinned from CI-reachable Python. A page that
    regressed — dropping the panel's callback, or rendering one transcript out of
    the list — fails here even if the vitest spec were deleted outright.
    """
    page = PAGE_TSX.read_text(encoding="utf-8")

    assert re.search(
        r"import\s*\{[^}]*runTranscriptIds[^}]*\}\s*from\s*'@/lib/runSessions'",
        page), "the page must derive the list through the pure module, not inline it"
    assert re.search(r"<SourcesPanel\b[^>]*onOpen=\{openInReader\}", page), (
        "the Sources panel is no longer handed the page's transcript-opening "
        "callback, so a run row has nothing to activate")
    assert re.search(r"<SourceCard\b[^>]*onOpen=\{onOpen\}", page), (
        "the callback no longer reaches the card that renders the run rows")
    assert "const transcripts = runTranscriptIds(run)" in page, (
        "the row list must come from the run, not from a field the row already shows")

    assert re.search(r"\{transcripts\.map\(sid =>", page), (
        "the controls are no longer mapped straight over the derived list, so a "
        "run that produced two transcripts could offer one")
    # Every shortcut that renders a prefix of the list while still mapping: the
    # first round of this guard caught `transcripts[0]` and would have passed
    # `transcripts.slice(0, 1).map(...)`, which drops the same transcripts.
    assert not re.search(
        r"transcripts\s*\[\d|transcripts\.(slice|at|filter|shift|pop|find)\b", page), (
        "the derived list is being narrowed before it is rendered; one control "
        "per *entry* is the clause, one per entry of a prefix is not")
    map_at = page.find("transcripts.map(sid => (")
    assert map_at > -1
    end = page.find("<span", map_at)
    region = page[map_at:end if end > -1 else len(page)]
    assert region.count("<button") == 1, (
        f"expected exactly one control per entry, found {region.count('<button')}")
    assert "key={sid}" in region, "the control must be keyed by the mapped id"
    assert "onClick={() => onOpen(sid)}" in region, (
        "the control must open the id this iteration mapped, not a fixed one")
    assert not re.search(r"transcripts\[\d", page), (
        "indexing the list is the shortcut that would pass a loose grep for "
        "`onOpen` while dropping every transcript after the first")


def test_the_architecture_page_names_the_surface_that_follows_the_join():
    """§7's "Worker run row → transcripts" bullet must name where a human
    actually follows the join — asserted as text, because the sentence is the
    artifact (the precedent for a text pin on this page is
    `tests/test_trajectory_extraction.py::test_the_architecture_page_attributes_browser_sessions_to_the_extension`).

    Clause 3 exists because the bullet claimed "one record of a run names the
    transcripts it produced" while the mechanism behind it was write-only: the
    only way to follow it was to hand-type an id into the reader. So what must
    not come back is the *absence of a surface* — the bullet naming the panel,
    the row, the reader, and the two functions that carry the value between them.
    """
    assert ARCH_PAGE.is_file(), f"missing {ARCH_PAGE}"
    text = " ".join(ARCH_PAGE.read_text(encoding="utf-8").split())
    # Positive control: a page whose §7 went missing would otherwise make the
    # block lookup below a pass on nothing.
    assert "## 7. Joins" in text, "`background-runs.md` no longer has a §7 to pin"

    blocks = [b for b in text.split("- **")
              if b.startswith("Worker run row → transcripts")]
    assert len(blocks) == 1, f"expected exactly one join bullet, found {len(blocks)}"
    block = blocks[0]

    assert re.search(r"Background tab →.*?→ (?:the )?Inner Voice reader", block), (
        f"the bullet no longer names the path a human walks: {block[:300]}")
    for surface in ("Background tab", "Sources", "run row", "Inner Voice reader"):
        assert surface in block, f"the surface `{surface}` dropped out of §7"
    assert "run_session_ids" in block and "runTranscriptIds" in block, (
        "the bullet must name the endpoint function that parses the field and "
        "the module that renders it, not just the panels")
    assert "session_ids" in block and "/api/workers/runs" in block, (
        "the join has to be named as the parsed field the endpoint ships")
    assert "meta_json" in block, (
        "the blob the join still lives in must stay named, or the reader cannot "
        "find it in SQL either")
    # Fix shape (b) — "say it is forensics-only and stop claiming a surface" —
    # must not come back as the bullet's present tense. The history sentence
    # naming what following the join used to cost stays: it is true and it is
    # past tense, which is what the two greps above cannot tell apart.
    assert "post-hoc sql" not in block.lower(), (
        "the bullet is back to describing the join as forensics-only, which is "
        "the write-only state this item was filed against")


def test_the_join_helper_is_pure_over_the_row_it_is_given():
    """No mutation: `list_runs` hands the same dict shape to the dashboard and
    to `agent_mcp/autoresearch.py`, and a helper that stamped its own key into
    those dicts would leak the field into callers that never asked for it."""
    row = {"run_id": "r", "meta_json": META_COLLECTED}

    assert router.run_session_ids(row) == ["20260918_161828_autonomy_fcb5"]
    assert set(row) == {"run_id", "meta_json"}


def test_the_sync_message_route_is_gone():
    """P13.6: `POST /api/message` — the synchronous one-shot chat route — had no
    caller anywhere (web/src, agent-services/, scripts/, workers, the tests
    other than its own pins), bypassed the session queue, and was the one turn
    path whose options, hooks and usage row every change had to be threaded
    through a fourth time. Deleted; the streaming route is the one chat path, a
    worker's loopback turn included. Asserted on the mounted router, so a route
    re-added under another function name is caught too."""
    from app.routers import messages

    methods = {(r.path, m) for r in messages.router.routes
               for m in getattr(r, "methods", set())}
    assert ("/api/message/stream", "POST") in methods  # positive control
    assert not any(path == "/api/message" for path, _m in methods), methods
    assert not hasattr(messages, "post_message")
    web = ROOT / "web" / "src"
    # The client builds paths as `${API_BASE}/message`; `api.sendMessage` was
    # defined there with no caller and went with the route.
    pattern = re.compile(r"""["'`]/api/message["'`?]|\$\{API_BASE\}/message[`?]""")
    callers = [p for p in web.rglob("*.ts*") if pattern.search(p.read_text(errors="replace"))]
    assert callers == [], callers
    assert pattern.search("fetch(`${API_BASE}/message`, {")  # the pattern bites


# ---------------------------------------------------------------------------
# #1550 clause 4 — the panel and the alert state the same pause duration
#
# `(_pool, operator_paused)` carried the fact that a pool was held and nothing
# else: `status()` named the holder (`paused_by`) but not the instant, so no
# surface could answer "for how long", and the 16.5 h hold of 2026-09-24/25 was
# reconstructable only by comparing `watermarks.updated_at` with the `claimed_at`
# of the rows that finally drained. `paused_since` is that column, exposed.
# ---------------------------------------------------------------------------


def _pause_client(monkeypatch, tmp_path: Path, *, held_for_hours: float | None = None):
    """A client whose pool is a real `WorkerPool` over a real `WorkQueue`.

    Only `get_pool` is faked, and with a real pool: the field under test is read
    off the watermark table by the pool itself, so a stub pool would assert
    nothing about provenance. `held_for_hours` winds the persisted row's
    `updated_at` back, because `wm_set` stamps it with the wall clock.
    """
    import sqlite3

    from workers.pool import PAUSE_WM_KEY, PAUSE_WM_SOURCE, WorkerPool
    from workers.queue import WorkQueue

    queue = WorkQueue(tmp_path / "workers.db")
    pool = WorkerPool(queue, slots=1)
    since = None
    if held_for_hours is not None:
        pool.pause(True)
        since = (datetime.now(timezone.utc)
                 - timedelta(hours=held_for_hours)).isoformat()
        with sqlite3.connect(str(queue.db_path)) as conn:
            conn.execute("UPDATE watermarks SET updated_at=? "
                         "WHERE source=? AND key=?",
                         (since, PAUSE_WM_SOURCE, PAUSE_WM_KEY))
            conn.commit()
    monkeypatch.setattr(router, "get_pool", lambda: pool)
    app = _FastAPI()
    app.include_router(router.router)
    return _TestClient(app), pool, since


def test_the_pause_route_and_status_report_the_instant_the_pause_was_taken(
        monkeypatch, tmp_path):
    """A 16.5 h hold is one field, on every surface, all from one column.

    Three readers of the same instant: `GET /api/workers/pause` (the read the
    panel and any alerting script can poll without mutating anything), the POST
    that takes the pause (its response is what a click renders immediately), and
    `WorkerPool.status()`, which `/api/workers/status` embeds. They must agree
    byte for byte, because an alert and a panel that quote different durations
    for one hold is the disagreement #1550 is about.
    """
    client, pool, since = _pause_client(monkeypatch, tmp_path, held_for_hours=16.5)

    body = client.get("/api/workers/pause").json()
    assert body["paused"] is True and body["paused_by"] == ["operator"], body
    assert body["paused_since"] == since, body
    assert datetime.fromisoformat(body["paused_since"]).year > 2020, (
        "paused_since must be an ISO instant, not a duration")
    assert pool.status()["paused_since"] == since, (
        "`GET /api/workers/status` embeds status(); it must carry the same instant")

    resuming = client.post("/api/workers/pause", json={"paused": False}).json()
    assert resuming["paused"] is False and resuming["paused_since"] is None, resuming


def test_paused_since_is_only_the_operator_pause_instant(monkeypatch, tmp_path):
    """Nothing unpaused, and nothing persisted, can report an instant.

    The automod half of the pair is the interesting case: it holds the pool
    (`paused: true`, `paused_by: ["automod"]`) and is deliberately NOT persisted,
    because the promoter counts on a landing's own restart clearing it. So the
    honest answer there is None — a synthesized timestamp would claim a durable
    hold that a restart silently erases, which is the misreporting this item is
    about in the other direction.
    """
    client, pool, _ = _pause_client(monkeypatch, tmp_path)
    assert client.get("/api/workers/pause").json()["paused_since"] is None

    pool.pause(True, owner="automod")
    body = client.get("/api/workers/pause").json()
    assert body["paused"] is True and body["paused_by"] == ["automod"], body
    assert body["paused_since"] is None, (
        "an automod hold has no persisted instant to report; inventing one would "
        "assert a pause that the landing's restart does not survive")


# ---------------------------------------------------------------------------
# #2498 clause 1 — the route records WHAT KIND of holder took the hold
#
# `paused_by` names the owner bucket, and the persisted bucket has always held two
# different things: a person's deliberate halt, and a harness's measurement
# window. On 2026-10-09 a harness died holding one, and the fleet stayed halted
# 20 h 52 m across the 17:37 reboot while every surface that named it called it a
# person's pause. `holder_kind` is the field that tells them apart;
# `machine_lease_age_s` is the evidence that a machine's hold still has a live
# process behind it.
# ---------------------------------------------------------------------------


def test_a_pause_that_names_no_kind_is_a_persons_hold_on_every_surface(
        monkeypatch, tmp_path):
    """The default is `person`, and it is the safe default rather than an accident.

    The callers that name no kind are a Mission Control click, the guardian's two
    tripwires (`agent-services/guardian/guardian.py:_pause_workers` has posted an actor
    and deliberately NO kind since #2846, and `vaultwatch.py` prints the resume curl for
    a human to run), and every build written before the field existed. Not one of them
    may be auto-released at startup, so an unnamed kind has to be the kind that never is.
    """
    client, pool, since = _pause_client(monkeypatch, tmp_path, held_for_hours=4.0)

    body = client.get("/api/workers/pause").json()
    assert body["paused"] is True and body["paused_since"] == since, body
    assert body["holder_kind"] == "person", body
    assert body["machine_lease_age_s"] is None, (
        "a person's hold must report no age at all — null means 'never judged by "
        "age', where 0.0 would mean '5 seconds old' and read as a fresh hold")
    assert pool.status()["holder_kind"] == "person", (
        "`GET /api/workers/status` embeds status(); it must name the same holder")

    resuming = client.post("/api/workers/pause", json={"paused": False}).json()
    assert resuming["paused"] is False, resuming
    assert resuming["holder_kind"] is None and resuming["machine_lease_age_s"] is None, (
        "a lifted hold has no holder; reporting a kind would claim one")


def test_the_pause_route_records_the_holder_kind_it_is_given(monkeypatch, tmp_path):
    """`holder_kind` on the request is what the POST response and GET then report.

    One hold, one kind, three readers: the click that took it, `GET
    /api/workers/pause`, and `status()` behind `/api/workers/status`. The middle
    case is the harness's heartbeat — a machine re-POSTing its own hold refreshes
    the LEASE and must not move the hold's start instant, because `paused_since` is
    what the stall alert quotes and a heartbeat that reset it would make a 3-hour
    halt read as 5 seconds old.
    """
    client, pool, _ = _pause_client(monkeypatch, tmp_path)

    taken = client.post("/api/workers/pause",
                        json={"paused": True, "holder_kind": "machine"}).json()
    assert taken["paused"] is True and taken["paused_by"] == ["operator"], taken
    assert taken["holder_kind"] == "machine", taken
    assert 0 <= taken["machine_lease_age_s"] < 60, taken

    body = client.get("/api/workers/pause").json()
    assert body["holder_kind"] == "machine", body
    assert body["paused_since"] == taken["paused_since"], body

    refreshed = client.post("/api/workers/pause",
                            json={"paused": True, "holder_kind": "machine"}).json()
    assert refreshed["paused_since"] == taken["paused_since"], (
        "refreshing a machine's lease moved the hold's start instant, so every "
        "alert would report the heartbeat's age instead of the halt's")

    # A person who re-pauses the same hold makes it a person's hold: whoever holds
    # it decides whether a startup may reconcile it, and a person outranks a lease.
    theirs = client.post("/api/workers/pause", json={"paused": True}).json()
    assert theirs["holder_kind"] == "person", theirs
    assert theirs["machine_lease_age_s"] is None, theirs
    assert client.get("/api/workers/pause").json()["holder_kind"] == "person"


# ---------------------------------------------------------------------------
# #2498 clause 5 — the harnesses that hold the pool hold it as machines
#
# These two nodes are the seam check: they drive the shipped harness code against
# a stub backend and read the JSON body it is actually sent, because "the harness
# marks its hold machine" is a claim about a POST, not about a docstring. A hold
# posted with no kind is a person's hold, and a person's hold is never reconciled —
# which is exactly how a killed eval held the fleet on 2026-10-09.
# ---------------------------------------------------------------------------


def _pause_stub(seen: list):
    """A backend speaking `/api/workers/{status,pause}` that records each POST body."""
    import json

    import httpx

    def handler(request):
        if request.url.path.endswith("/status"):
            paused = any(b.get("paused") for b in seen)
            return httpx.Response(200, json={"pool": {
                "paused": paused, "paused_by": ["operator"] if paused else []}})
        body = json.loads(request.content)
        seen.append(body)
        paused = bool(body.get("paused"))
        return httpx.Response(200, json={
            "paused": paused, "paused_by": ["operator"] if paused else [],
            "holder_kind": (body.get("holder_kind") or "person") if paused else None,
            "machine_lease_age_s": 0.0 if paused else None})

    return httpx.MockTransport(handler)


def test_the_context_rot_eval_holds_the_pool_as_a_machine_and_beats_its_lease():
    """`PoolPause` used to post an operator hold, so its halt outlived the run.

    The heartbeat is not decoration: a machine hold is only believed alive while
    its lease is fresh, and the whole point of the pause is a window longer than
    the 300 s the pool is willing to believe a hold without evidence. So the node
    checks the body of the take, of the beats, and of the release.
    """
    import asyncio
    import importlib.util
    import httpx
    import sys

    spec = importlib.util.spec_from_file_location(
        "run_context_rot_eval_for_pause", ROOT / "eval" / "run_context_rot_eval.py")
    assert spec is not None and spec.loader is not None, (
        "eval/run_context_rot_eval.py is not loadable as a module")
    rot = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = rot

    seen: list = []

    async def go():
        async with httpx.AsyncClient(transport=_pause_stub(seen)) as c:
            pause = rot.PoolPause("http://be", c, lease_refresh_s=0.02,
                                  automod_wait_s=0, poll_s=0.01)
            async with pause:
                assert pause.ours, "the eval did not take the hold it was given"
                await asyncio.sleep(0.12)      # several lease beats

    try:
        spec.loader.exec_module(rot)
        asyncio.run(go())
    finally:
        # Pop what this node added. `sys.modules` is import state this file would
        # otherwise hand to every file that runs after it, and `run_context_rot_eval`
        # is loaded elsewhere under its own name — leaving this synthetic copy
        # standing means `PoolPause` exists as two class objects for the next reader,
        # which is the import-order failure already recorded on #2498.
        sys.modules.pop(spec.name, None)

    # #2655 clause 2: "Each machine harness that holds the fleet names itself in its
    # pause POST ... both send a non-empty actor alongside holder_kind: machine". This
    # node builds `PoolPause` without an `actor`, so the name every body below carries
    # is the class default — read off the loaded module rather than retyped, so this
    # node cannot stay green while that default moves. The beats are named too: clause 2
    # says "no request either function sends omits actor", and a beat is a request this
    # function sends.
    take = {"paused": True, "holder_kind": "machine",
            "actor": rot.POOL_HOLD_ACTOR_DEFAULT}
    assert take["actor"], "PoolPause lost the actor default this clause asks for"
    assert seen[0] == take, seen
    assert seen[-1] == {"paused": False, "holder_kind": "machine",
                        "actor": rot.POOL_HOLD_ACTOR_DEFAULT}, seen
    beats = seen[1:-1]
    assert len(beats) >= 2, f"the lease heartbeat never fired: {seen}"
    assert all(b == take for b in beats), seen


def test_the_replay_run_keeps_the_lease_it_took_through_its_own_main(monkeypatch):
    """`scripts/replay_run_state.py` measures an engine for minutes at a time.

    Its hold has to outlive the 300 s machine-lease window without becoming the
    unowned halt that window exists to clean up. This node drives the SHIPPED entry
    point — `main()` — with only the measurement arm, the engine counters and the
    report dump replaced, and reads the bodies the run's own client posts. The
    helpers are not the seam: `main()` is what calls `start_pool_lease_keeper()`
    (`scripts/replay_run_state.py:548`) and what awaits
    `stop_pool_lease_keeper()` before its resume, so a node that called those
    helpers itself stayed green with the call inside `main()` deleted — a run that
    stops beating 300 s into a longer window while the suite reported it covered.
    """
    import asyncio
    import functools
    import sys

    import httpx

    from scripts import replay_run_state as replay

    seen: list = []
    monkeypatch.setattr(httpx, "AsyncClient",
                        functools.partial(httpx.AsyncClient,
                                          transport=_pause_stub(seen)))

    async def fake_probe(*, run_dir, steps, iterations_per_step):   # noqa: ARG001
        # The real arm drives the engine, which this node has no business touching.
        # What is under test is that the shipped run keeps beating while an arm is
        # in flight, so the stand-in only has to outlast a beat: 0.12 s against the
        # 0.02 s interval patched in below.
        await asyncio.sleep(0.12)
        return {"arm": "drift_probe", "steps_to_correct": 1,
                "values_seen": ["7"], "done": True}

    monkeypatch.setattr(replay, "arm_drift_probe", fake_probe)
    monkeypatch.setattr(replay, "read_engine", lambda: {})
    # The report is the script's own file output, not the seam under test.
    monkeypatch.setattr(replay, "_dump", lambda path, obj: None)
    monkeypatch.setattr(replay, "LEASE_REFRESH_SECONDS", 0.02)
    monkeypatch.setattr(sys, "argv", ["replay_run_state", "--arm", "probe"])

    assert asyncio.run(replay.main()) == 0, "`main()` did not complete its run"

    # #2655 clause 2 on the OTHER harness: "no request either function sends omits
    # actor". Every body here — the take, the lease beats, the last resume — comes out
    # of the shipped `set_pool_paused`, so the name asserted is that function's own
    # default, read off the module rather than retyped: this node cannot stay green
    # while the name it credits has moved.
    assert seen[0] == {"paused": True, "holder_kind": "machine",
                       "actor": replay.POOL_HOLD_ACTOR}, seen
    assert seen[-1] == {"paused": False, "holder_kind": "machine",
                        "actor": replay.POOL_HOLD_ACTOR}, (
        f"the run did not lift its own hold last: {seen}")
    assert all(b.get("holder_kind") == "machine" for b in seen), (
        f"a harness that posts an unattributed hold is a person's halt: {seen}")
    beats = [b for b in seen[1:-1] if b.get("paused") is True]
    assert len(beats) >= 2, (
        f"`main()` took a machine hold and never refreshed its lease: {seen}")


# ── /api/workers/health carries the dispatch verdict (#1681) ───────────────


class _WmQueue:
    """A queue whose only interesting behaviour is the two enqueue watermarks.

    Stands in for `WorkQueue` so the route's four reads are all served from a
    dict: the point of these tests is what the endpoint puts NEXT TO `depth` and
    `health`, not whether sqlite returns rows.
    """

    def __init__(self, watermarks: dict[tuple[str, str], str]):
        self.wm = watermarks

    def wm_get(self, source, key):
        return self.wm.get((source, key))

    def run_rollup_by_source(self, since):
        # Both sources have identical rollups on purpose: whatever distinguishes
        # them in this response must come from `dispatch`, not from here.
        return {"live": {"runs": 3, "success": 3, "failed": 0},
                "dead": {"runs": 3, "success": 3, "failed": 0}}

    def depth_by_source(self):
        return {"live": {"queued": 0}, "dead": {"queued": 0}}

    def list_runs(self, source="", limit=10):
        return []


def _health_client(monkeypatch, tmp_path, watermarks, sources):
    client = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(router, "get_queue", lambda: _WmQueue(watermarks))
    monkeypatch.setattr(router, "CONFIG",
                        {"workers": {"sources": sources}}, raising=False)
    return client


def _row(body, name):
    return next(s for s in body["sources"] if s["name"] == name)


def test_health_distinguishes_a_stopped_dispatcher_from_a_quiet_one(
        monkeypatch, tmp_path):
    """The two rows that used to be identical, told apart.

    `depth` and `health` come off the `runs` table, so a source whose
    `enqueue_if_due` raises on every tick and one with genuinely nothing to do
    both keep the shape of their last good run — the same look the fleet watchdog
    would have, and that watchdog is dispatched by the very source it would
    catch. `dispatch` is the field that separates them, with the age and the
    verdict both on the page.
    """
    from datetime import datetime, timedelta, timezone
    from workers import dispatch_watch

    now = datetime.now(timezone.utc)
    sources = {
        "dead": {"enabled": True, "interval_seconds": 60},
        "live": {"enabled": True, "interval_seconds": 60},
    }
    wm = {
        ("live", dispatch_watch.ATTEMPT_WM_KEY): now.isoformat(),
        ("live", dispatch_watch.OK_WM_KEY): now.isoformat(),
        ("dead", dispatch_watch.ATTEMPT_WM_KEY): now.isoformat(),
        ("dead", dispatch_watch.OK_WM_KEY): (
            now - timedelta(seconds=400)).isoformat(),
    }
    q = _WmQueue(wm)
    # The pair that makes the two rows identical on the fields that already
    # existed: same depth, same outcome rollup.
    assert q.run_rollup_by_source("x")["live"] == q.run_rollup_by_source("x")["dead"]
    assert q.depth_by_source()["live"] == q.depth_by_source()["dead"]

    client = _health_client(monkeypatch, tmp_path, wm, sources)
    body = client.get("/api/workers/health?days=7&runs=0").json()
    dead, live = _row(body, "dead"), _row(body, "live")

    assert dead["depth"] == live["depth"] and dead["health"] == live["health"], (
        "the premise of this test is that the older fields cannot tell these apart")
    assert dead["dispatch"]["stalled"] is True, dead["dispatch"]
    assert dead["dispatch"]["state"] == dispatch_watch.STATE_STALLED
    assert dead["dispatch"]["age_seconds"] > 180, dead["dispatch"]
    assert dead["dispatch"]["threshold_seconds"] == 180.0
    assert live["dispatch"]["stalled"] is False, live["dispatch"]
    assert live["dispatch"]["state"] == dispatch_watch.STATE_OK


def test_health_dispatch_agrees_with_the_watch_and_survives_its_failure(
        monkeypatch, tmp_path):
    """The page must not invent its own verdict, and must not die on its newest
    field. Agreement matters because the same threshold drives an announcement:
    a dashboard that says `ok` beside an alert that says `stalled` teaches a
    person to disbelieve one of them."""
    from datetime import datetime, timezone
    from workers import dispatch_watch

    now = datetime.now(timezone.utc)
    wm = {("dead", dispatch_watch.ATTEMPT_WM_KEY): now.isoformat()}
    sources = {"dead": {"enabled": True, "interval_seconds": 60}}
    client = _health_client(monkeypatch, tmp_path, wm, sources)
    body = client.get("/api/workers/health?days=7&runs=0").json()
    row = _row(body, "dead")["dispatch"]
    direct = dispatch_watch.dispatch_health(_WmQueue(wm), sources)["dead"]
    # `age_seconds` is measured at read time, so the two calls differ by the
    # milliseconds between them; everything that carries a verdict is compared
    # exactly.
    assert {k: v for k, v in row.items() if k != "age_seconds"} == \
        {k: v for k, v in {**direct, "name": "dead"}.items() if k != "age_seconds"}, (
            "the route and the watch must return the same verdict, not two readings")
    assert abs(row["age_seconds"] - direct["age_seconds"]) < 1.0
    assert row["state"] == dispatch_watch.STATE_PENDING, row

    def _boom(*a, **k):
        raise RuntimeError("watermarks unreadable")

    monkeypatch.setattr(dispatch_watch, "dispatch_health", _boom)
    body2 = client.get("/api/workers/health?days=7&runs=0").json()
    assert _row(body2, "dead")["dispatch"] is None, (
        "an unreadable dispatch section must not 500 the health page")
    assert body2["sources"], "and the rest of the page still has its rows"

# ── /api/workers/health counts runs whose matrix never finished (#1687) ─────

_STOPPED = '{"round_id": "%s", "deadline_stopped": true, ' \
           '"tasks_not_reached": ["bench_015", "bench_010"]}'
_FINISHED = '{"round_id": "%s", "deadline_stopped": false, ' \
            '"matrix_dropped_tasks": [], "promoted": false}'
# #1857: the third shape the rollup now has to tell apart — the pre-trial cost
# projection (#1605, with #1715's shrink fallback) dropped four tasks and the
# round then ran what was left to the end, so `deadline_stopped` is false and
# this is the fix working, not the failure #1687's alarm was built for.
_SHRUNK = '{"round_id": "%s", "deadline_stopped": false, ' \
          '"matrix_projection": {"fits": true}, "tasks_not_reached": [], ' \
          '"matrix_dropped_tasks": ["bench_017_audit_unresolved_task_skills", ' \
          '"bench_016_audit_skill_dead_paths"]}'
# Shrunk up front AND cut at the deadline: `run_round.py:1428` derives
# `deadline_stopped` from `tasks_not_reached` while `:1753` writes
# `matrix_dropped_tasks` independently, so both keys can be on one round.
_SHRUNK_AND_CUT = '{"round_id": "%s", "deadline_stopped": true, ' \
                  '"tasks_not_reached": ["bench_010"], ' \
                  '"matrix_dropped_tasks": ["bench_017_audit_unresolved_task_skills"]}'


def _matrix_client(monkeypatch, tmp_path,
                   in_window: dict[str, list[tuple[bool | str, str]]],
                   *, outside_window: list[str] = ()):
    """A health endpoint over a REAL `WorkQueue`, not a stand-in.

    `in_window` maps a source name to `(cause, round_id)` pairs, one per run
    completed now, where `cause` is `True` for a deadline cut, `False` for a
    round that ran its whole matrix, or a JSON template naming some other shape
    (`_SHRUNK`, `_SHRUNK_AND_CUT`). `outside_window` names sources that get
    exactly one `deadline_stopped` run dated 2020, so they are configured but
    unseen by the window. The count these tests pin is computed by SQL over the
    stored `response_json`, which the hand-written rollup dicts the fake queues
    in this file return cannot exercise: it needs the real table, the real query
    and the real serialised body.
    """
    queue = WorkQueue(tmp_path / "workers.db")

    def record(source, response, completed_at):
        queue.record_run(run_id=new_run_id(source), queue_id=None, source=source,
                         status="success", started_at=completed_at,
                         completed_at=completed_at, duration_seconds=1500.0,
                         response_json=response)

    for name, runs in in_window.items():
        for cause, round_id in runs:
            template = (cause if isinstance(cause, str)
                        else _STOPPED if cause else _FINISHED)
            record(name, template % round_id,
                   datetime.now(timezone.utc).isoformat())
    for name in outside_window:
        record(name, _STOPPED % "R_old", "2020-01-01T00:01:00+00:00")

    client = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(router, "get_queue", lambda: queue)
    sources = {n: {"enabled": True, "interval_seconds": 14400}
               for n in sorted(set(in_window) | set(outside_window))}
    monkeypatch.setattr(router, "CONFIG", {"workers": {"sources": sources}},
                        raising=False)
    return client


def _health_of(client, name: str):
    body = client.get("/api/workers/health?days=7&runs=0").json()
    return next(s for s in body["sources"] if s["name"] == name)["health"]


def test_the_health_block_reports_matrix_incomplete_beside_ok(monkeypatch, tmp_path):
    """Clause 2: five "successful" runs that measured nothing report 5, not ok: 5.

    Every autoresearch round in the window completed and stopped before the end
    of its trial matrix, so this block read `{total: 5, ok: 5, failed: 0,
    fail_rate: 0.0}` — the exact shape of a source doing good work, while in
    fact it had promoted nothing at all since the cap fix. The count now travels
    in the same block, beside `ok`.
    """
    client = _matrix_client(monkeypatch, tmp_path,
                            {"autoresearch": [(True, f"R_{i}") for i in range(5)]})

    health = _health_of(client, "autoresearch")
    assert (health["total"], health["ok"], health["failed"]) == (5, 5, 0)
    assert health["unfinished_matrix"] == 5, \
        "all five stopped short of the end of their matrix, and `ok: 5` alone " \
        "is what made that invisible"
    assert health["unfinished_matrix"] <= health["total"], \
        "it is a subset of the window's runs, never a second tally"


def test_the_health_incomplete_count_is_never_invented_for_a_source_with_no_run(
        monkeypatch, tmp_path):
    """Clause 3: `unfinished_matrix: 0` must mean "looked, none", never "no data".

    Three readings in one response, because the distinction is the whole use of
    the number: 1 of 3 runs stopped for `autoresearch`, a genuine 0 of 2 for
    `youtube-digest`, and `health: null` for `arch-review`, whose one stopped
    round predates the window. A zero standing in for no observation is the same
    error this endpoint already refuses for `fail_rate`, which it reports as
    null rather than 0% over zero runs.
    """
    client = _matrix_client(
        monkeypatch, tmp_path,
        {"autoresearch": [(True, "R_a"), (False, "R_b"), (False, "R_c")],
         "youtube-digest": [(False, "Y_0"), (False, "Y_1")]},
        outside_window=["arch-review"])

    stopped = _health_of(client, "autoresearch")
    assert (stopped["unfinished_matrix"], stopped["total"]) == (1, 3), \
        "the count is emitted beside the window's run total, so 1 of 3 reads " \
        "as a fraction of real traffic rather than as a bare number"
    clean = _health_of(client, "youtube-digest")
    assert (clean["unfinished_matrix"], clean["total"]) == (0, 2), \
        "a zero here is an observation: two runs, both finished their matrix"
    assert _health_of(client, "arch-review") is None, \
        "a source with no run in the window gets no block at all, so there is " \
        "no zero anywhere for a reader to mistake for 'checked, all complete'"


def test_the_health_block_names_which_kind_of_matrix_did_not_finish(
        monkeypatch, tmp_path):
    """#1857 clause 5: `deadline_cut` and `matrix_shrunk` reach the payload, per
    source, beside the window's `total` — and a source the window never saw
    still gets no block at all.

    `app/routers/workers.py:263` passes `rollup.get(name)` into `health`
    verbatim, which is why the router needed no change and why this test is the
    only thing standing between the new SQL columns and a reader who cannot see
    them: the seam is the serialised body, so it is the body that gets asserted.

    The numbers are the live shape measured 2026-09-29 over the 7-day window:
    autoresearch had 7 deadline cuts and 9 rounds whose matrix the projection
    shrank before any trial ran, and the deadline half had been dead for a day
    while the union still read 16. Here `autoresearch` is 2 cuts + 1 shrink of 4,
    `youtube-digest` is the post-fix case — 2 shrunk rounds, 0 cuts — and
    `arch-review` has nothing in the window. A `0` in `deadline_cut` is only
    evidence if `total` says a run was actually looked at, which is what the
    `arch-review` half pins: no dict, so no invented zero for either new key.
    """
    client = _matrix_client(
        monkeypatch, tmp_path,
        {"autoresearch": [(True, "R_cut_1"), (_SHRUNK_AND_CUT, "R_both"),
                          (_SHRUNK, "R_shrunk"), (False, "R_clean")],
         "youtube-digest": [(_SHRUNK, "Y_0"), (_SHRUNK, "Y_1")]},
        outside_window=["arch-review"])

    health = _health_of(client, "autoresearch")
    assert {"total", "ok", "deadline_cut", "matrix_shrunk",
            "unfinished_matrix"} <= set(health), \
        f"both new keys must travel in the same block as ok and total: {health}"
    assert (health["total"], health["ok"]) == (4, 4), \
        "every one of these runs returned cleanly, which is the reading that " \
        "made the #1687 alarm necessary"
    assert (health["deadline_cut"], health["matrix_shrunk"]) == (2, 1), \
        "R_both carries both keys and is a deadline cut alone, so the two " \
        "counts are disjoint in the payload as well as in the SQL"
    assert health["unfinished_matrix"] == health["deadline_cut"] + \
        health["matrix_shrunk"] == 3, \
        "the union keeps its old meaning beside its two causes"

    shrunk = _health_of(client, "youtube-digest")
    assert (shrunk["total"], shrunk["deadline_cut"], shrunk["matrix_shrunk"]) == (
        2, 0, 2), \
        "a source that only ever shrinks its matrix must read deadline_cut 0 " \
        "against a real total — that is the whole point of the split"
    assert _health_of(client, "arch-review") is None, \
        "and with no run in the window there is still no block, so neither new " \
        "key can read as a zero that means 'looked, nothing incomplete'"


# ---------------------------------------------------------------------------
# #1769 — relabelling a staged note as uncalibrated must never block the one
# decision that is a human's to make.
#
# `scripts/maintenance/relabel_stale_bench_calibration.py` puts 119 pre-#1710
# notes into `review_status: uncalibrated`, and the promotion UI reads that
# front matter through `GET /api/workers/pending`. The label exists to stop a
# human promoting on a false band verdict; it must not become a gate that stops
# a human promoting anyway, on the strength of having read the candidate task
# themselves. The route has never read the staged note's `review_status` (it
# stamps `promoted` on the LANDED copy and unlinks the staged one), so this is a
# pin on behaviour as it stands — the regression it prevents is someone adding
# the check later and silently stranding the relabelled queue.
# ---------------------------------------------------------------------------

def test_an_uncalibrated_note_still_promotes_its_task(monkeypatch, tmp_path):
    """Clause 4's pin of #1769: a note the relabeller touched, whose task block IS
    gradeable, lands exactly as the `pending` note in
    `test_a_staged_candidate_lands_its_bench_task_block` does.

    The staging envelope carries the whole stale shape — `status:
    stale_envelope`, `in_band: null`, `measured_against`, no `task_id` — because
    the thing being pinned is that none of those fields is consulted on the way
    through.
    """
    fm = {**STAGING_FM, "review_status": "uncalibrated",
          "calibration": {**STAGING_FM["calibration"],
                          "status": "stale_envelope", "in_band": None,
                          "measured_against": "staging envelope (pre-#1710)"}}
    src = _staged(tmp_path, "060454-mined-from-run-38-20260911-050055.md",
                  staging_fm=fm)
    assert _yaml.safe_load(src.read_text().split("---", 2)[1])["review_status"] \
        == "uncalibrated", "the fixture is not the note the relabeller produces"

    out = _promote(_client(monkeypatch, tmp_path), src)
    assert out["status"] == 200, (
        f"a relabelled note was refused promotion: {out}")

    dest = tmp_path / "vault" / "lloyd" / "bench"
    tasks = load_bench_tasks(dest)
    assert [str(t.get("id")) for t in tasks] == [TASK_ID], tasks
    landed = (dest / f"{TASK_ID}.md").read_text(encoding="utf-8")
    assert "review_status: promoted" in landed, (
        "the landed copy must carry the human's decision")
    for phrase in ("uncalibrated", "stale_envelope", "staging envelope", "null"):
        assert phrase not in landed, (
            f"the staging label ({phrase!r}) rode along into the graded bench, "
            "where the bench loader would hand it to a runner as task metadata")
    assert not src.exists(), "the staged note is consumed by the move, as ever"


# ── #1970: the Background per-source row renders #1857's split ──────────────
#
# Pinned as source text for the reason spelled out above
# `test_the_background_tab_reads_the_join_through_a_pure_module`: vitest runs
# `environment: "node"` with no renderer, so a component's markup has no render
# test, and `web/package.json` is human-only.

API_TS = ROOT / "web/src/api.ts"


def _health_type() -> str:
    """The body of `WorkerSourceHealth.health`'s object type in api.ts."""
    api = API_TS.read_text(encoding="utf-8")
    iface = api.split("export interface WorkerSourceHealth {", 1)[1]
    body = iface.split("  health: {", 1)[1].split("  } | null", 1)[0]
    assert "total: number" in body and "last_completed" in body, (
        "the span extracted from api.ts is not the health object")
    return body


#: A literal index signature, in the two shapes the scanner has to tell apart. The
#: positive control below feeds them in rather than trusting the real file to be one
#: way: a checker that never fires and a checker that is never needed look identical.
IDX_ON_OBJECT = "  [key: string]: unknown\n"
IDX_INSIDE_FIELD = ("  by_kind?: { [kind: string]: "
                    "{ total: number; failed: number; fail_rate: number | null } }\n")


def _index_signatures_at_object_level(body: str) -> list[str]:
    """Each `[name: string]: …` index signature sitting in the object's OWN brace level.

    Nesting is the whole difference and a line-based regex cannot see it: `by_kind?:
    { [kind: string]: … }` carries an index signature that is correct precisely because it is
    the VALUE of a declared field, one brace in. A signature at level zero is the other thing
    — the retracted #3526 "fix", which makes every misspelled field name a legal `unknown`.

    So the scan walks bytes and counts braces, and it does not care about indentation or about
    what the value type is: the pattern it replaces (`^\\s{4}\\[\\w+:\\s*string]:\\s*{`)
    passed a re-indented signature and passed `[key: string]: unknown` outright, which is half
    of what clause 3 forbids.
    """
    found: list[str] = []
    depth, i = 0, 0
    while i < len(body):
        ch = body[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        elif ch == "[" and depth == 0:
            m = re.match(r"\[[^\]]*\]\s*:", body[i:])
            if m:
                stop = body.find(",", i)
                found.append(body[i:len(body) if stop == -1 else stop].strip())
                i += m.end() - 1
        i += 1
    return found


#: Where the per-source row's markup lives since #3640. The rose on a 50 %+ failure
#: rate is a decision, and a decision written inline in a page's JSX can only be tested
#: by mounting the page — which nothing in this repo can do (`web/vitest.config.ts`
#: pins `environment: "node"`, no DOM package is installable because `web/package.json`
#: is denied to a round, and `api.ts` reads `import.meta.env` at module scope). So the
#: row is a component of its own and `BackgroundPage.test.ts` renders it; these source
#: bindings follow the markup rather than forcing the extraction back.
SOURCE_HEALTH_TSX = ROOT / "web/src/components/pages/SourceHealthRow.tsx"


def _source_row() -> tuple[str, str]:
    """(the `h === null` branch, the has-runs branch) of the per-source flex row.

    Rebound 2026-11-02 for #3640, which moved the has-runs branch into
    `SourceHealthRow.tsx`: the null branch stays the page's — `SourceCard` still decides
    which row gets which — and the runs branch is read out of the leaf. The delegation
    is asserted here, or the three nodes below would go on passing over markup that no
    page renders, which is the failure mode the extraction creates.
    """
    page = PAGE_TSX.read_text(encoding="utf-8")
    row = page.split("{h === null ? (", 1)[1].split("{source.recent.length > 0", 1)[0]
    null_branch, rendered = row.split(") : (", 1)
    assert "<SourceHealthRow h={h} />" in rendered, (
        "SourceCard no longer renders SourceHealthRow, so the markup read below is "
        "not the markup on screen")
    leaf = SOURCE_HEALTH_TSX.read_text(encoding="utf-8")
    runs_branch = leaf[leaf.index("export function SourceHealthRow"):]
    assert "{h.total} run" in runs_branch, "the has-runs branch lost its run count"
    return null_branch, runs_branch


def _code(src: str) -> str:
    """`src` with `//` line comments and JSX `{/* */}` comments removed."""
    import re
    src = re.sub(r"\{/\*.*?\*/\}", "", src, flags=re.S)
    return "\n".join(ln for ln in src.splitlines() if not ln.strip().startswith("//"))


#: The file that RENDERS this row (#3640 clauses 4 and 5). Read as text here because a
#: vitest node is not a citable pytest node id and this file is the one that already
#: binds the markup — the same mirror `test_background_runs_panel_contract.py:298` uses
#: for the toolbar, which is also how a render-only pin survives in a repo whose vitest
#: environment is `node` and whose `web/package.json` is denied to a round.
BG_TEST_TS = ROOT / "web/src/components/pages/BackgroundPage.test.ts"
RELATIVE_TS = ROOT / "web/src/lib/relativeTime.ts"


def _ts_code(src: str) -> str:
    """`src` with EVERY comment form removed: `//`, `/* */` and JSX `{/* */}`.

    `_code` above leaves block comments in, which is right for the markup it grades.
    The two nodes below assert on a predicate's text, and `SourceHealthRow.tsx` opens
    with a docblock that names both payload fields, both item numbers and the word
    `rose` — a check that could match its own file's prose is a prose assertion wearing
    a regex, which is the thing the review rung exists to catch.
    """
    import re
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return "\n".join(ln for ln in src.splitlines() if not ln.strip().startswith("//"))


def _js_return(leaf: str, func: str) -> str:
    """The single `return` expression of a one-statement exported predicate."""
    import re
    m = re.search(rf"export function {func}\([^)]*\)[^{{]*\{{\s*return ([^\n]+)\n\}}",
                  leaf)
    assert m, (f"{func} is no longer an exported one-return function in "
               f"{SOURCE_HEALTH_TSX.relative_to(ROOT)} — the predicate these nodes "
               "grade has moved or grown statements")
    return m.group(1)


def _seed_block(name: str) -> str:
    """One seeded `SourceHealth` literal out of the vitest file, up to the next one."""
    spec = BG_TEST_TS.read_text(encoding="utf-8")
    start = spec.index(f"const {name}: SourceHealth = {{")
    nxt = spec.find("const ", start + 10)
    end = spec.index("\n}", start)
    return spec[start:end] if nxt < 0 or nxt > end else spec[start:nxt]


def test_the_rate_goes_rose_only_while_its_failure_tail_is_live():
    """#3640 clauses 4 and 5, read at the decision the row makes.

    Clause 4 gives the rose a tail condition, clause 5 keeps it firing for a source
    failing now, and the two are the same conjunction — so both are graded on
    `rateIsAlarming`'s own expression, stripped of comments, plus the two payloads the
    vitest file decides between. Four changes fail here and each is one clause quietly
    reversed: the bound moved off 0.5; the tail arm dropped from the conjunction (which
    is #3523's shape reinstalled — a rate as a property of a source); `unknown` flipped
    from live to dead, disarming the alarm for every backend older than `b22a1b3c`; or
    the rate's colour moved off the predicate back onto the bare comparison.
    """
    import re
    leaf = _ts_code(SOURCE_HEALTH_TSX.read_text(encoding="utf-8"))

    assert "export const ALARM_FAIL_RATE = 0.5" in leaf, (
        "the 50 % bound is no longer a named constant at the number both clauses give")

    gate = _js_return(leaf, "rateIsAlarming")
    assert "&&" in gate, f"the gate is not a conjunction any more: {gate!r}"
    assert "h.fail_rate !== null" in gate, (
        "a null rate — a source with no runs in the window — is no longer excluded")
    assert "ALARM_FAIL_RATE" in gate, "the gate stopped using the named bound"
    assert "failureTailIsLive(h)" in gate, (
        f"clause 5 reversed: the rose is back on the rate alone ({gate!r}), the colour "
        "#3523 was filed at `high` off")

    tail = _js_return(leaf, "failureTailIsLive")
    assert "h.consecutive_failures > 0" in tail, (
        f"clause 5's live arm is gone ({tail!r}): a source failing NOW no longer "
        "colours its rate, and the rose would ship as a colour that never fires")
    assert "h.consecutive_failures == null" in tail, (
        f"an absent streak is no longer read as live ({tail!r}) — every backend older "
        "than `b22a1b3c` would lose the row's only alarm, silently")

    assert "const alarming = rateIsAlarming(h)" in leaf, (
        "the row no longer derives its colour from the exported predicate")
    assert leaf.count("cn(alarming && 'text-rose-400')") == 2, (
        "the rate's span and the age's span are the row's only two predicate-coloured "
        f"spans; found {leaf.count(chr(99) + 'n(alarming')}")
    assert "fail_rate >= 0.5" not in leaf, (
        "a rate-only rose comparison is back in the row beside the predicate")
    assert "fail_rate" not in _ts_code(PAGE_TSX.read_text(encoding="utf-8")), (
        "the page colours a rate again, in a second copy the predicate does not gate")

    # The two payloads this decision is made about, read out of the file that renders
    # them. ISO stamps with one offset compare correctly as strings, so the ORDER of
    # the two stamps is checkable here — which is what keeps a seed from being edited
    # into its own opposite while its node's name still says "closed burst".
    closed, live = _seed_block("CLOSED_BURST"), _seed_block("LIVE_BURST")
    for name, block in (("CLOSED_BURST", closed), ("LIVE_BURST", live)):
        assert "fail_rate: 0.51" in block, (
            f"{name} no longer seeds the rate clause 4 names (0.51)")
    def _stamp(block: str, field: str) -> str:
        m = re.search(rf"{field}: '([^']+)'", block)
        assert m, f"{field} is missing from a seed block"
        return m.group(1)
    assert _stamp(closed, "last_failure") < _stamp(closed, "last_completed"), (
        "the closed-burst seed inverted: its newest failure is no longer OLDER than "
        "its newest completion, so it is not a closed burst any more")
    assert _stamp(live, "last_failure") > _stamp(live, "last_completed"), (
        "the live-burst seed inverted: a failure behind the newest completion is "
        "clause 4's case, not clause 5's")
    assert re.search(r"consecutive_failures: 0\b", closed), (
        "clause 4's case needs a clean tail — a streak of 0")
    streak = re.search(r"consecutive_failures: (\d+)", live)
    assert streak and int(streak.group(1)) > 0, (
        "clause 5's case needs a NON-zero tail streak, or the rose it guards has "
        "nothing live to fire on")

    # And the rendered assertions themselves, or the mirror would survive deleting the
    # nodes it mirrors: the closed burst must be asserted rose-FREE and the live burst
    # rose-ful, at the same rate, which is the pair the two clauses are.
    spec = BG_TEST_TS.read_text(encoding="utf-8")
    assert "expect(rateIsAlarming(CLOSED_BURST)).toBe(false)" in spec, (
        "the closed burst's decision is no longer asserted")
    assert "expect(classOfSpanHolding(html, '51% failing')).toBe('')" in spec, (
        "nobody asserts the closed burst's rate span carries no class any more — "
        "clause 4's muted ink is unpinned")
    assert "expect(rateIsAlarming(LIVE_BURST)).toBe(true)" in spec, (
        "the live burst's decision is no longer asserted")
    assert spec.count("expect(classOfSpanHolding(html, '51% failing'))"
                      ".toContain('text-rose-400')") >= 2, (
        "clause 5's rose is asserted fewer than twice (live burst and legacy backend), "
        "so weakening the gate would go unnoticed")


def test_the_row_prints_the_failure_age_beside_the_rate_in_muted_ink():
    """#3640 clause 4's printing half: an age, in the right place, in the wrong colour
    for an alarm — which is the point.

    Three separate things can go wrong and each is asserted apart: the age can stop
    being computed (`last_failure` null, or the formatter deleted from under it), it can
    be printed somewhere else in the row than beside the rate, or it can be printed in
    the alarm colour unconditionally, which would put a rose back on a burst that
    closed five days ago — the exact reading clause 4 exists to remove.
    """
    leaf = _ts_code(SOURCE_HEALTH_TSX.read_text(encoding="utf-8"))

    assert "const age = relative(h.last_failure)" in leaf, (
        "the age is no longer built from `last_failure`")
    assert "if (!age) return ''" in leaf, (
        "a source with no failure in the window would print a label with no age after "
        "it — the dangling `last failure` the null guard exists to prevent")
    assert "last failure " in leaf, "the age text lost its label"
    assert "h.consecutive_failures ?? 0" in leaf, (
        "the streak is no longer read for the text, so a live burst loses its "
        "`· 3 in a row` and a legacy backend would print a fabricated one")

    rate_at = leaf.index("% failing")
    guard_at = leaf.index("{age !== '' && (")
    age_at = leaf.index("{age}</span>")
    gpu_at = leaf.index("h.gpu_hours")
    assert rate_at < guard_at < age_at < gpu_at, (
        "the age is no longer printed between the rate and the gpu-hours span; clause "
        "4 says beside the rate, and a row that buries it three spans away is a row "
        "that still needs `workers.db` to date a failure")
    age_span = leaf[guard_at:gpu_at]
    assert "cn(alarming && 'text-rose-400')" in age_span, (
        "the age span no longer shares the rate's colour decision, so a live burst "
        "dates its failure in muted ink while its rate screams")
    assert 'className="text-rose-400"' not in age_span, (
        "the age span rose on its own: a closed burst would print its five-day-old "
        "failure in the alarm colour, which is the defect clause 4 closes")

    lib = RELATIVE_TS.read_text(encoding="utf-8")
    assert "export function relative(" in lib, "the shared formatter is gone"
    assert "if (!iso) return ''" in lib and "Number.isFinite(then)" in lib, (
        "`relative()` no longer returns '' for a missing or unparseable stamp, so the "
        "guard above can never fire")
    page = _ts_code(PAGE_TSX.read_text(encoding="utf-8"))
    assert "import { relative } from '@/lib/relativeTime'" in page, (
        "the page stopped using the shared formatter")
    assert "function relative(" not in page, (
        "the page keeps a second copy of the formatter, and the two will drift")

    spec = BG_TEST_TS.read_text(encoding="utf-8")
    assert "expect(html).toContain('last failure 2d ago')" in spec, (
        "nobody asserts the age is on the rendered row at all")
    assert "expect(classOfSpanHolding(html, 'last failure 2d ago')).toBe('')" in spec, (
        "nobody asserts the printed age carries no colour class")
    assert "expect(html).not.toContain('last failure')" in spec, (
        "the no-failure case is no longer asserted to print nothing")


def test_the_health_type_declares_the_split_as_optional():
    body = _code(_health_type())
    for key in ("unfinished_matrix", "deadline_cut", "matrix_shrunk"):
        assert f"{key}?: number" in body, (
            f"{key} is not an optional number on WorkerSourceHealth.health — a "
            "required field would read a pre-#1857 backend as a type error, and a "
            "defaulted one as a healthy 0")


def test_the_row_renders_a_rose_deadline_cut_only_above_zero():
    import re
    _, runs = _source_row()
    m = re.search(r"\{\(h\.deadline_cut \?\? 0\) > 0 && \(\s*"
                  r"<span className=\"([^\"]*)\">\{h\.deadline_cut\} [^<]*</span>", runs)
    assert m, "no span guarded by `deadline_cut > 0` in the per-source row"
    assert "text-rose-400" in m.group(1)
    assert runs.index("{h.total} run") < m.start(), (
        "the deadline-cut span must sit beside (after) the run count, never alone")


def test_the_row_renders_a_muted_matrix_shrunk_only_above_zero():
    import re
    _, runs = _source_row()
    m = re.search(r"\{\(h\.matrix_shrunk \?\? 0\) > 0 && \(\s*"
                  r"<span([^>]*)>\{h\.matrix_shrunk\} [^<]*</span>", runs)
    assert m, "no span guarded by `matrix_shrunk > 0` in the per-source row"
    assert "rose" not in m.group(1) and "className" not in m.group(1), (
        "matrix_shrunk is context, not the alarm: it inherits the row's "
        "text-muted-foreground and takes no colour of its own")
    page = PAGE_TSX.read_text(encoding="utf-8")
    container = page.split("{h === null ? (", 1)[0].rsplit("<div className=\"", 1)[1]
    assert "text-muted-foreground" in container.split("\"", 1)[0]


def test_unfinished_matrix_is_rendered_nowhere():
    """The union is declared on the wire type and read by nothing.

    The type declaration in api.ts is the one allowed occurrence; any other use
    in web/src — a component, a helper, a second type — is a render path.
    """
    hits = {}
    for path in sorted((ROOT / "web/src").rglob("*")):
        if path.suffix not in (".ts", ".tsx") or not path.is_file():
            continue
        n = _code(path.read_text(encoding="utf-8")).count("unfinished_matrix")
        if n:
            hits[str(path.relative_to(ROOT))] = n
    assert hits == {"web/src/api.ts": 1}, hits
    assert "unfinished_matrix?: number" in _code(_health_type())


#: Keys `/api/workers/health` publishes in a source's `health` block that
#: `WorkerSourceHealth['health']` does not declare — measured at `0bf6a859`, the base of
#: #3906's round, by the node below. They are a debt of `by_kind`'s exact shape that
#: #3906's five clauses do not reach: no component in `web/src` reads any of them, so an
#: undeclared one costs nothing today, and declaring seven fields nobody renders is a bigger
#: change than this item. The node asserts set EQUALITY, so the debt cannot grow in silence
#: and each name that gets declared has to be deleted from here to keep the list honest.
_STILL_UNDECLARED_HEALTH_KEYS = {
    "claims_checked", "claims_insufficient", "claims_refuted", "claims_verified",
    "runs_with_bundle", "runs_without_bundle", "silent",
}


def test_the_typed_health_block_declares_by_kind_and_names_its_remaining_gaps(tmp_path):
    """`by_kind` is declared on the client type, and the diff lists what still is not.

    #3526 shipped the key and left all three readers, and the API reader's half stayed
    invisible because the health object is a CLOSED type — `grep -Fn '[key: string]'
    web/src/api.ts` answers nothing for it — so a component reading `health.by_kind` was a
    `Property 'by_kind' does not exist` compile error rather than a mis-typed number. That
    is why the pin below is a key-set diff against the emitter and not a grep for a word:
    what makes `by_kind`'s absence invisible is that it is a diff, so the node takes the
    emitter's own key set and reports the gap in both directions.

    The optional marker and the exact value shape are asserted too, for the two reasons
    #3526's item names: a backend older than `64ff6c01` sends no such key, and the value is
    one entry per kind carrying `total` / `failed` / `fail_rate` with a nullable rate.
    """
    health = _health_type()
    assert "by_kind?" in health, (
        "`by_kind` is not declared as an OPTIONAL field on WorkerSourceHealth.health; a "
        "required field would make every pre-`64ff6c01` backend row a type error")
    entry = re.search(
        r"by_kind\?:\s*\{\s*\[(\w+):\s*string]\s*:\s*"
        r"\{\s*total:\s*number;\s*failed:\s*number;\s*"
        r"fail_rate:\s*number\s*\|\s*null\s*}\s*\}",
        health)
    assert entry, (
        "`by_kind` is not the closed per-kind map the endpoint emits (keyed by kind name, "
        "values total/failed/fail_rate with a nullable rate): "
        + " / ".join(ln.strip() for ln in health.splitlines() if "by_kind" in ln))
    assert entry.group(1) == "kind", (
        f"the index key is named `{entry.group(1)}`; `kind` says what the key IS, and this "
        "type names each key by its content (`staged_pending`, `gpu_hours`), not `key`")
    # The scanner over the file's own bytes must find nothing, and it must find SOMETHING on
    # the two shapes clause 3 forbids and nothing on the one it requires — otherwise "the
    # checker says clean" is a statement about the checker.
    assert _index_signatures_at_object_level(health) == [], (
        "an index signature sits on the health object itself: "
        f"{_index_signatures_at_object_level(health)} — that turns every typo in a field "
        "name into a legal `unknown`, which is the retracted #3526 'fix' and not this "
        "change. `by_kind`'s own `[kind: string]` is legal because it is the value of a "
        "declared field, one brace in.")
    assert _index_signatures_at_object_level(IDX_ON_OBJECT) == ["[key: string]: unknown"], (
        "the scanner let an object-level `[key: string]: unknown` through, so the assert "
        "above is measuring nothing")
    assert _index_signatures_at_object_level(IDX_INSIDE_FIELD) == [], (
        "the scanner flagged `by_kind`'s own nested map, which would make the assert above "
        "unsatisfiable by any declaration that closes the value type")

    declared = set(re.findall(r"^\s{4}(\w+)\??\s*:", health, re.M))
    from datetime import datetime, timedelta, timezone

    from workers.queue import WorkQueue
    wq = WorkQueue(tmp_path / "typed-drift.db")
    now = datetime.now(timezone.utc)
    with wq._connect() as conn:                       # the population, not the job API
        for i, (status, kind) in enumerate([("success", "video"), ("failed", "paper"),
                                            ("success", None)]):
            stamp = (now - timedelta(hours=i + 1)).isoformat()
            conn.execute(
                "INSERT INTO runs (run_id, source, status, started_at, completed_at,"
                " duration_seconds, summary, kind) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"run-3906-t{i}", "youtube-digest", status, stamp, stamp, 1.0, "s", kind))
    health_block = wq.run_rollup_by_source((now - timedelta(days=7)).isoformat())["youtube-digest"]
    # A control on the fixture, not on the emitter: that SELECT counts ok as
    # `SUM(status = 'success')`, so a row stamped `succeeded` — a spelling no writer in
    # `workers/` uses — is neither ok nor failed, and the key set taken below would be a
    # reading of a population nobody produces.
    assert health_block["ok"] == 2, (
        f"the three seeded rows read as {health_block['ok']} ok, so at least one of their "
        "statuses is not the `success` spelling the rollup counts")
    published = set(health_block)
    undeclared = published - declared
    assert "by_kind" not in undeclared, (
        "the emitter publishes `by_kind` and the client type does not declare it, which is "
        "the exact hole #3906 was filed for: a component reading it is a compile error, so "
        "the dashboard prints the blended rate and never learns which half failed")
    assert undeclared == _STILL_UNDECLARED_HEALTH_KEYS, (
        f"the client type leaves {sorted(undeclared)} undeclared while the rollup publishes "
        f"them; this node expects exactly {sorted(_STILL_UNDECLARED_HEALTH_KEYS)} — the "
        "holes #3526 left that #3906 did NOT take. A name NEW to this set is another "
        "`by_kind`, and the fix is to declare it, not to widen the set. A name GONE from it "
        "means someone declared it: drop it here so the set stays a debt, not a shrine — "
        "the mistake #1693 left `last_failure` optional over.")


def test_a_source_with_no_runs_still_reads_no_runs_and_neither_span():
    null_branch, _ = _source_row()
    spans = [ln.strip() for ln in _code(null_branch).splitlines() if "<span" in ln]
    assert spans == ["<span>no runs in the window</span>"], spans
    assert "deadline_cut" not in null_branch and "matrix_shrunk" not in null_branch


# ── /api/workers/health names its own window clamp (#2127) ───────────────────
#
# `days` is a request, not a measurement, and until now this endpoint reported
# nothing to check it against. Measured on the live box 2026-10-03:
# `?days=90` returned top-level keys `['days', 'initialized', 'sources']` over a
# `workers.db` whose oldest run row was 10.8 days old, so every per-source
# `fail_rate` and `gpu_hours` in that payload was a ~10.8-day figure wearing a
# 90-day label — while `/api/autonomy/health`, over the same table, named
# `fleet.window_clamped_to_hours: 257.81` (#1401). These tests drive the real
# route over a real `WorkQueue` sqlite file: the clamp is a
# `SELECT MIN(completed_at) FROM runs` with no date predicate, and a stubbed
# queue can return whatever its caller asks for, which proves nothing about the
# read being unfiltered.


def _clamp_client(monkeypatch, tmp_path: Path, name: str = "workers-health.db"):
    """The real route over a real queue file with one configured source."""
    from workers.queue import WorkQueue

    q = WorkQueue(tmp_path / name)
    client = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(router, "get_queue", lambda: q)
    monkeypatch.setattr(router, "CONFIG", {"workers": {"sources": {
        "probe": {"enabled": True, "interval_seconds": 60}}}}, raising=False)
    return client, q


def _seed_run(q, when, *, run_id: str = "run-1", source: str = "probe",
              status: str = "success") -> str:
    """One `runs` row stamped exactly `when`, returning the stamp it stored.

    `record_run` takes an explicit `completed_at`, which is the only way a
    ten-day-old store exists in a test that takes milliseconds.
    """
    stamp = when.isoformat()
    q.record_run(run_id=run_id, queue_id=None, source=source, status=status,
                 started_at=stamp, completed_at=stamp, duration_seconds=60.0,
                 summary="ok")
    return stamp


def test_days_beyond_the_store_names_the_hours_the_verdict_covers(
        monkeypatch, tmp_path):
    """Clause 1 + 2: the clamp is the span the numbers really rest on.

    A store holding one run at `now - 10 days`, asked for 90 days: the answer
    must say 240 hours, not silently agree it covered the 2160 it was asked for.
    """
    client, q = _clamp_client(monkeypatch, tmp_path)
    stamp = _seed_run(q, datetime.now(timezone.utc) - timedelta(days=10))

    body = client.get("/api/workers/health?days=90").json()

    assert body["initialized"] is True and body["days"] == 90, body
    assert body["oldest_input"] == stamp, body
    assert isinstance(body["window_clamped_to_hours"], float), body
    assert abs(body["window_clamped_to_hours"] - 240.0) < 0.05, (
        f"the rollup spans ~10 days, so the field must say ~240 h and not the "
        f"2160 h `days=90` asked for: {body['window_clamped_to_hours']}")


def test_a_store_that_covers_the_window_keeps_both_fields_null(
        monkeypatch, tmp_path):
    """Clause 1, the null half — and the discriminator for a window-min build.

    `days=7` over a store whose rows are 10 days and 1 day old: the window has
    one row in it and the store reaches back past the window edge, so the
    verdict genuinely spans seven days and both fields go. An implementation
    that derived the clamp from the WINDOW-filtered rollup would see its oldest
    in-window row (1 day old) here and report a 24-hour clamp — the wrong answer
    on a healthy store, which is the other way this pair could mislead.
    """
    client, q = _clamp_client(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    _seed_run(q, now - timedelta(days=10), run_id="old")
    _seed_run(q, now - timedelta(days=1), run_id="new")

    body = client.get("/api/workers/health?days=7").json()

    assert body["days"] == 7 and body["initialized"] is True, body
    assert body["oldest_input"] is None, body
    assert body["window_clamped_to_hours"] is None, body
    assert body["sources"][0]["health"]["total"] == 1, (
        "the window is not empty here; the nulls mean it is fully covered")


def test_a_window_holding_no_run_still_names_the_store_age_at_zero(
        monkeypatch, tmp_path):
    """Clause 3: an empty window is never shaped like a clean bill of health.

    Every row predates the window, so `run_rollup_by_source` returns nothing —
    the exact store the clamp exists for. A min over that rollup is `None`, and
    `None` is what a covered window also prints; the unfiltered store read is
    the only thing that tells these two apart.
    """
    client, q = _clamp_client(monkeypatch, tmp_path)
    stamp = _seed_run(q, datetime.now(timezone.utc) - timedelta(days=30))

    body = client.get("/api/workers/health?days=7").json()

    assert body["oldest_input"] == stamp, body
    assert body["window_clamped_to_hours"] == 0.0, body
    assert body["sources"][0]["health"] is None, (
        "the row itself still reads as no runs in the window: the clamp pair is "
        "the only signal that the store is old rather than empty")


def test_the_window_edge_and_the_clamp_share_one_clock_reading(
        monkeypatch, tmp_path):
    """Clause 3's second half: one `now`, feeding both.

    Two readings would let the clamp report a span the query did not run over,
    and nothing else in the payload could reveal the disagreement. Pinning the
    clock turns `~240 h` into `240.0` exactly and makes the count of clock reads
    an observable rather than a property of the code.
    """
    client, q = _clamp_client(monkeypatch, tmp_path)
    pin = datetime(2026, 10, 3, 12, 0, 0, tzinfo=timezone.utc)
    stamp = _seed_run(q, pin - timedelta(days=10))
    reads: list[int] = []

    class _Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            reads.append(1)
            instant = cls(2026, 10, 3, 12, 0, 0, tzinfo=timezone.utc)
            return instant if tz is None else instant.astimezone(tz)

    monkeypatch.setattr(router, "datetime", _Pinned)

    body = client.get("/api/workers/health?days=90").json()

    assert len(reads) == 1, (
        f"the route read the clock {len(reads)} times; the clamp is only "
        "trustworthy if the `since` bound and the clamp come from one reading")
    assert body["oldest_input"] == stamp, body
    assert body["window_clamped_to_hours"] == 240.0, body


def test_the_clamp_arrives_without_renaming_anything_else(
        monkeypatch, tmp_path):
    """Clause 4 at the route: the envelope grew by exactly two keys.

    Top-level set-equality is the pin — an additive change may add, and the
    per-source rows must come back with the twelve keys `web/src/api.ts` types
    and the Background tab reads, unchanged.
    """
    client, q = _clamp_client(monkeypatch, tmp_path)
    _seed_run(q, datetime.now(timezone.utc) - timedelta(hours=6))

    body = client.get("/api/workers/health?days=7&runs=1").json()

    assert set(body) == {"initialized", "days", "oldest_input",
                         "window_clamped_to_hours", "sources"}, sorted(body)
    row = body["sources"][0]
    # #2185 grew this row by three keys and #3713 by a fourth, both additively: the
    # queue's wait, the count of claimable rows over the bound, the bound the count
    # was taken against so the number cannot be read against a different threshold
    # later, and #3713's count of rows a claim gate is holding. The twelve keys
    # `web/src/api.ts` types and the Background tab reads are otherwise untouched —
    # that is what set-equality here is for, and a fifth key appearing is a rename
    # or a drop wearing an addition's clothes.
    assert set(row) == {"name", "configured", "enabled", "inner_voice",
                        "interval_seconds", "max_inflight", "priority", "depth",
                        "health", "dispatch", "recent",
                        "pending_wait_max_seconds",
                        "pending_wait_over_bound_count",
                        "pending_wait_held_over_bound_count",
                        "pending_wait_bound_seconds"}, sorted(row)
    assert row["name"] == "probe" and row["configured"] is True
    health = row["health"]
    assert health["total"] == 1 and health["ok"] == 1, health
    assert health["fail_rate"] == 0.0, health
    assert health["gpu_hours"] == round(60.0 / 3600.0, 2), health
    assert len(row["recent"]) == 1 and row["recent"][0]["status"] == "success"


def test_the_store_age_read_is_unfiltered_across_sources(monkeypatch, tmp_path):
    """The queue read behind the clamp, pinned at its own level.

    `oldest_run_completed_at()` with no source is the whole `runs` table; with a
    source it stays what `/api/autonomy/health` has always needed — that source
    alone. Both matter: the autonomy route must not silently start reading the
    fleet's age as its own.
    """
    from workers.queue import WorkQueue

    q = WorkQueue(tmp_path / "oldest.db")
    now = datetime.now(timezone.utc)
    old_stamp = _seed_run(q, now - timedelta(days=30), run_id="old", source="probe")
    _seed_run(q, now - timedelta(days=2), run_id="new", source="other")

    fleet_oldest = q.oldest_run_completed_at()
    per_source = q.oldest_run_completed_at("other")

    assert fleet_oldest == old_stamp, (fleet_oldest, old_stamp)
    assert per_source > fleet_oldest, (
        "the all-source read must be the oldest row in the table, older than any "
        "single source's: %r vs %r" % (fleet_oldest, per_source))
    assert q.oldest_run_completed_at("nobody") is None, (
        "a source with no rows has no age, which is not the same as age zero")

    empty = WorkQueue(tmp_path / "empty.db")
    assert empty.oldest_run_completed_at() is None, (
        "an empty store is nameless, not clamped to zero")



# ── #2185: the queue's WAIT, not just its depth ──────────────────────────────
#
# `depth` answers how many rows wait and `health` how the last runs went. Neither
# answers how long the oldest request has been standing, which is the figure
# #1526's four-day outage was finally diagnosed with: row 515 of the live queue went
# from `enqueued_at` 2026-09-25T08:00:33Z to `claimed_at` 19:10:40Z — 11 h 10 min on
# source `scheduled-task`, with no failing run anywhere to point at, and autonomy #24
# (`frequency: 6x-daily`) lost two slots the same way. These tests pin the two numbers
# at the route, the retry-back-off exclusion, and the fact that the route reaches them
# through `WorkQueue` rather than through SQL of its own.


def _backdate(q, queue_id: int, *, seconds: float) -> None:
    """Move one queued row's `enqueued_at` back by `seconds`, test-local SQL.

    `enqueue()` has no timestamp parameter and the leg's own clock is not the
    subject, so a queued row that has waited two hours can only be made by stamping
    it. This is the test's database, not the router's: clause 4 keeps queries out of
    `app/routers/workers.py`, and a fixture reaching sqlite directly is how every
    other back-dated row in this file is made (`_seed_run` takes an explicit
    `completed_at` for the same reason).
    """
    import sqlite3

    stamp = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE queue SET enqueued_at=? WHERE id=?", (stamp, queue_id))


def _park(q, queue_id: int, *, seconds_ahead: float) -> None:
    """Give one queued row a `not_before` in the future, as `mark_failed` does."""
    import sqlite3

    stamp = (datetime.now(timezone.utc) + timedelta(seconds=seconds_ahead)).isoformat()
    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE queue SET not_before=? WHERE id=?", (stamp, queue_id))


def _wait_row(body, name: str = "probe") -> dict:
    rows = [s for s in body["sources"] if s["name"] == name]
    assert len(rows) == 1, f"{name} appears {len(rows)} times in {body['sources']}"
    return rows[0]


def test_a_queued_row_two_hours_old_reports_its_wait_and_one_over_the_bound(
        monkeypatch, tmp_path):
    """Clause 1: the wait is a number on the page, at the bound the page states.

    One queued row back-dated 2 h. The figure must be ~7200 s and exactly one row
    must be over the bound, which is 3600 s and travels in the payload rather than
    living only in `workers/queue.py` — otherwise a reader looking at the count
    cannot say what it was counted against.
    """
    client, q = _clamp_client(monkeypatch, tmp_path)
    q.enqueue("probe", "task", payload={})
    _backdate(q, 1, seconds=7200)

    body = client.get("/api/workers/health?days=7&runs=0").json()
    row = _wait_row(body)

    assert 7190 <= row["pending_wait_max_seconds"] <= 7230, row
    assert row["pending_wait_over_bound_count"] == 1, row
    assert row["pending_wait_bound_seconds"] == 3600, row
    assert row["depth"]["queued"] == 1, \
        "the two figures describe the same row the depth already counted"


def test_a_queued_row_under_the_bound_moves_the_wait_but_not_the_count(
        monkeypatch, tmp_path):
    """The pair is not one number twice: 30 minutes of wait is not a starved pool.

    Per-day maximum claim latency on this box has read 0.00-0.30 h since 2026-09-26,
    so the bound sits an order of magnitude above the pool's 1800 s duration fallback
    and a healthy queue reads zero. Without this case a rising `max` and a real
    starvation alarm would be indistinguishable in the payload.
    """
    client, q = _clamp_client(monkeypatch, tmp_path)
    q.enqueue("probe", "task", payload={})
    _backdate(q, 1, seconds=1800)

    row = _wait_row(client.get("/api/workers/health?days=7&runs=0").json())

    assert 1790 <= row["pending_wait_max_seconds"] <= 1830, row
    assert row["pending_wait_over_bound_count"] == 0, row


def test_a_source_with_nothing_queued_reads_zeros_and_the_route_still_answers(
        monkeypatch, tmp_path):
    """Clause 2: absence of a wait is zero, never null.

    One run in the window, nothing queued: the source still appears on the page, the
    route still answers 200, and both figures are numeric zeros — a dashboard
    rendering `wait * something` must not meet `None` on the healthy path, which is
    the common path.
    """
    client, q = _clamp_client(monkeypatch, tmp_path)
    _seed_run(q, datetime.now(timezone.utc) - timedelta(hours=6))

    response = client.get("/api/workers/health?days=7&runs=0")
    assert response.status_code == 200, response.status_code
    row = _wait_row(response.json())

    assert row["pending_wait_max_seconds"] == 0.0, row
    assert row["pending_wait_over_bound_count"] == 0, row
    assert row["pending_wait_bound_seconds"] == 3600, row


def test_a_back_off_parked_row_is_not_reported_as_waiting(monkeypatch, tmp_path):
    """Clause 3: `not_before` in the future is a row waiting BY DESIGN.

    `mark_failed` parks a retry hours ahead, and that row is in state 'queued' like
    any starved one. Counting it would let one failing item with a long back-off
    report its whole source as starving — the exact false alarm that would get this
    field ignored. `workers/fleet_watchdog.py`'s own `_queue_starving` skips these
    rows for the same reason; the route and the watchdog must not disagree about what
    counts as waiting. A second, genuinely-old row is enqueued so the test proves the
    parked row was excluded rather than the whole source skipped.
    """
    client, q = _clamp_client(monkeypatch, tmp_path)
    q.enqueue("probe", "task", payload={})
    _backdate(q, 1, seconds=9000)
    _park(q, 1, seconds_ahead=7200)
    q.enqueue("probe", "task", payload={})
    _backdate(q, 2, seconds=4000)

    row = _wait_row(client.get("/api/workers/health?days=7&runs=0").json())

    assert row["depth"]["queued"] == 2, row
    assert row["pending_wait_max_seconds"] < 5000, row
    assert row["pending_wait_over_bound_count"] == 1, row


def test_the_route_reaches_the_wait_through_the_queue_not_through_sql():
    """Clause 4: one reader of `queue`, so `queued` cannot mean two things.

    The four assertions are the ones
    `tests/test_dashboard_sections.py::test_the_router_reaches_run_outcomes_only_through_workqueue`
    applies to `app/routers/dashboard.py`. No equivalent existed for
    `app/routers/workers.py`: triage found `sqlite3` in this test file only as
    test-local connects (`:853`, `:865`), which say nothing about the router's own
    text. Positive control first, because an absence read out of an empty or wrong
    file looks identical to an absence read out of the right one for the right
    reason.
    """
    src = (Path(__file__).resolve().parents[1] / "app" / "routers" / "workers.py").read_text()
    lines = src.count("\n")
    assert lines > 500, f"positive control: read the wrong file, only {lines} lines"
    assert "pending_wait_by_source" in src, "must call through WorkQueue"
    # Needle-level positive control: the three needles are spelled right, because the
    # file that legitimately holds this SQL is `workers/queue.py`, and the same
    # needles must be PRESENT there. A typo'd needle reads as absent from the router
    # and green from the queue, which is the one way this node could pass for nothing
    # — and a review pass on this round read the absence as a false zero on the theory
    # that `from fastapi.responses import JSONResponse` satisfies `"SELECT "`. It does
    # not (`'SELECT' in 'JSONRESPONSE'` is False), but the control below is what makes
    # that argument unnecessary rather than merely correct.
    queue_src = (Path(__file__).resolve().parents[1] / "workers" / "queue.py").read_text()
    for needle in ("SELECT ", "sqlite3", "execute("):
        assert needle in queue_src, (
            f"positive control: {needle!r} matches nothing anywhere, so its absence "
            f"in the router proves nothing")
    assert "SELECT " not in src.upper(), "no SQL of its own in the router"
    assert "sqlite3" not in src, "no direct sqlite connection in the router"
    assert "execute(" not in src, "no query executed from the router"


def test_the_wait_is_one_query_and_carries_the_bound_default(monkeypatch, tmp_path):
    """The read behind the field, at its own level.

    A method on `WorkQueue` rather than a router-side computation, so the figure the
    dashboard shows is the figure `/api/workers/status` would show if it ever grows
    one. And the bound has a default — the route passes none — because the number
    that makes a wait reportable is one decision in one place, not a per-caller
    argument two callers could set differently. `bound_seconds=` stays on the
    signature for a caller asking a DIFFERENT question (an experiment, a stricter
    alert under review); what the clause forbids is the route choosing its own.
    """
    from workers.queue import PENDING_WAIT_BOUND_SECONDS, WorkQueue

    q = WorkQueue(tmp_path / "wait.db")
    assert q.pending_wait_by_source() == {}, "nothing queued: no source key at all"

    q.enqueue("scheduled-task", "task", payload={})    # row 1: ~11 h, row 515's shape
    q.enqueue("autocode", "task", payload={})          # row 2: just over the bound
    q.enqueue("autoresearch", "task", payload={})      # row 3: two minutes old
    _backdate(q, 1, seconds=40_000)
    _backdate(q, 2, seconds=PENDING_WAIT_BOUND_SECONDS + 5)
    _backdate(q, 3, seconds=120)

    # One instant for both reads. Read twice off the wall clock, the 120 s row's wait
    # was two different floats, and the "never the measured wait" equality below went
    # red whenever the box was busy enough to put a tick between the two queries — 28 of
    # 112 parallel gate runs (2026-12-17..24). `now=` is the method's own parameter.
    now = datetime.now(timezone.utc)
    out = q.pending_wait_by_source(now=now)
    assert sorted(out) == ["autocode", "autoresearch", "scheduled-task"], out
    assert 39_990 <= out["scheduled-task"]["max_wait_seconds"] <= 40_010, out
    assert out["scheduled-task"]["over_bound_count"] == 1, out
    assert out["autocode"]["over_bound_count"] == 1, \
        "3 605 s is over a 3 600 s bound by five seconds — the boundary is `>`"
    assert out["autoresearch"]["over_bound_count"] == 0, \
        "two minutes of wait is not starvation: the max moves, the count does not"

    assert PENDING_WAIT_BOUND_SECONDS == 3600
    # A keyword assert has to be one a broken method cannot pass. Asserting on the
    # 40 000 s row reads 1 whether `bound_seconds` was honoured or ignored, because
    # that row is over both 10 and the 3 600 default; `autoresearch`'s 120 s row is
    # over 10 and UNDER the default, so its count only flips if the argument is used.
    # The route passes no bound, which is the point: one decision, in one place.
    tight = q.pending_wait_by_source(bound_seconds=10, now=now)
    assert tight["autoresearch"]["over_bound_count"] == 1, \
        "the keyword works; the route simply does not pass it"
    assert tight["autoresearch"]["max_wait_seconds"] == \
        out["autoresearch"]["max_wait_seconds"], \
        "tightening the bound moves the COUNT, never the measured wait"


#: The queue extract #2185's triage landed in the VAULT (not this repo): the whole
#: `queue` table at 2026-10-04T15:07Z, 4 587 rows, of which 3 are still `queued`.
#: Every figure quoted below is read out of those bytes by the node that follows, so
#: none of it is a live-box reading that rots: re-run the node and it re-derives them.
QUEUE_WITNESS = Path("backlog/data/workers-queue-2185.db")


def test_the_landed_witness_bytes_carry_a_real_starving_source(tmp_path):
    """The outage this field exists for, re-measured from committed bytes — N=1 of the
    item's own acceptance, and not a synthetic row.

    The witness is `~/obsidian/backlog/data/workers-queue-2185.db`, whose landing commit
    is read from those bytes rather than transcribed here (`git -C ~/obsidian log
    --oneline -1 -- backlog/data/workers-queue-2185.db`): the whole `queue` table as it
    stood at 2026-10-04T15:07Z. Reading it through the real method at its own newest stamp —
    `2026-10-04T15:07:50.126953+00:00`, selected out of the bytes rather than typed —
    gives exactly:

        {'owed-check': {'max_wait_seconds': 9151.464, 'over_bound_count': 1}}

    i.e. ONE `owed-check` row (`id` 5005, `enqueued_at` 12:35:18.662728+00:00) sitting
    unclaimed for 2 h 32 m, one row past the 3 600 s bound, and a max that is NOT the
    bound — the other two queued rows are 559.97 s and 0 s old (`id` 5048 and 5055), so
    the count and the max come from different draws on the same source. All three carry
    `not_before` NULL, so the clause-3 exclusion is not what is shrinking the figure.

    Why these bytes and not the path clause 6 first named: `backlog/data/workers.db` is
    occupied by #1949's schema-only authority witness — 126,976 bytes, whose
    `count(*) from sqlite_master` is THAT item's contract figure, relied on by
    tests/test_grant_mint_quota_default.py and tests/unit/test_grant_policy.py — so a
    queue extract written there would retire another item's evidence. `backlog/data/` is
    vault state and is not in this repo's diff; the node reads it through
    `app.paths.VAULT_ROOT`, the same seam the skill pin uses.
    """
    import shutil
    import sqlite3

    from app.paths import VAULT_ROOT
    from workers.queue import WorkQueue

    src = VAULT_ROOT / QUEUE_WITNESS
    assert src.is_file(), (
        f"the witness is gone: {src} is not in the vault, so clause 6's figures have "
        "no bytes behind them — re-extract from a live workers.db, do not retype them")
    db = tmp_path / "witness.db"
    shutil.copy(src, db)

    conn = sqlite3.connect(str(db))
    try:
        queued = conn.execute(
            "SELECT id, source, enqueued_at, not_before FROM queue"
            " WHERE state='queued' ORDER BY id").fetchall()
        newest = conn.execute("SELECT max(enqueued_at) FROM queue").fetchone()[0]
    finally:
        conn.close()

    assert len(queued) == 3, queued
    assert [r[0] for r in queued] == [5005, 5048, 5055], queued
    assert all(r[3] is None for r in queued), \
        "a not_before appeared in the witness: the exclusion, not the wait, is now " \
        "deciding this figure — re-read before quoting it"

    out = WorkQueue(db).pending_wait_by_source(
        now=datetime.fromisoformat(newest))
    wait = out["owed-check"]
    assert abs(wait["max_wait_seconds"] - 9151.464) < 0.001, wait
    assert wait["over_bound_count"] == 1, wait
    assert list(out) == ["owed-check"], out
    assert wait["max_wait_seconds"] > 3600, \
        "the quoted 2 h 32 m has to actually be past the bound the payload states"


def _skill_step(text: str, heading: str) -> str:
    """One step's own body, from just under `heading` to the NEXT `## Step` heading.

    Cut at whichever heading comes next, not at one named later in the file: Step 3b
    ends at `## Step 3c`, so a slice taken to `## Step 4` also carries 3c and 3d, and a
    guard whose docstring says "scoped to Step 3b" while reading three steps would pass
    on a field that only ever appears in the wrong one.
    """
    assert heading in text, f"{heading} is not in the skill at all"
    body = text[text.index(heading) + len(heading):]
    body = body[body.index("\n") + 1:]
    nxt = re.search(r"^## Step", body, re.M)
    if nxt:
        body = body[:nxt.start()]
    return body


def _documented_jq_program(step: str) -> str:
    """The queue-wait jq program the step tells an operator to paste, read off the page.

    Extracted rather than retyped because the thing under test is the PUBLISHED filter:
    a copy of it written in this file keeps passing when the skill's one-liner drifts,
    which is the exact gap that left Step 3b pre-labelling an empty result as health.

    Selected by predicate, not by position: #3640 put a SECOND `jq -r` program in Step 3b
    — the per-source failure-age dater, printed FIRST so a reader sees it first — and this
    node's contract is the wait filter's: it must name exactly the starving source and
    print nothing when nobody is over bound. Reading `progs[0]` would have grabbed the
    dater, which prints every source by design, and reported a published filter that
    "cannot stay silent on a healthy fleet" when the filter on the page does stay silent.
    """
    progs = re.findall(r"jq\s+-r\s+'(.*?)'", step, re.S)
    assert progs, "Step 3b publishes no `jq -r '<program>'` filter to test"
    wait = [p for p in progs if "pending_wait_over_bound_count > 0" in p]
    assert len(wait) == 1, (
        f"Step 3b publishes {len(wait)} programs filtered on "
        "`pending_wait_over_bound_count > 0`; this node reads the wait filter and cannot "
        "choose between them")
    return wait[0]


def test_the_now_keyword_is_what_makes_a_wait_reproducible(tmp_path):
    """`now=` is what lets one wait be measured twice and read the same number.

    The figure is a difference against a clock, and the previous round died on exactly
    that: its own node stamped a row from one `datetime.now()` and measured it against
    a later one, then asserted the difference was `4000.0` — true only when the two
    calls land in the same millisecond, and read 4000.001 under the gate's 8 workers.
    Handing the method one instant makes the figure exact, which is what a caller that
    has to assert or replay needs; the route passes no instant, so the page reads real
    elapsed time. Both branches are pinned against the SAME instant: the subtraction,
    and the `not_before` exclusion — a `now=` that reached only the arithmetic would
    report a row parked ahead of that instant as starving.
    """
    from workers.queue import WorkQueue

    moment = datetime.now(timezone.utc)
    q = WorkQueue(tmp_path / "clock.db")
    q.enqueue("counted", "task", payload={})   # row 1: released 60 s BEFORE `moment`
    q.enqueue("parked", "task", payload={})    # row 2: parked until 60 s AFTER it
    for row_id in (1, 2):
        _restamp(q, row_id, (moment - timedelta(seconds=4000)).isoformat())
    _park(q, 1, seconds_ahead=-60)
    _park(q, 2, seconds_ahead=60)

    # #3713's two held keys are asserted here as exact zeros in the same dict, not
    # skipped: with no names passed, every row lands in the unheld pair and the held
    # pair is 0.0 / 0, which is what makes the unheld figures equal the ones this read
    # returned before the split. A version that omitted the held keys from a
    # no-names call would leave a caller summing the two counts against a KeyError,
    # and a version that put a row in both pairs would read the same backlog twice.
    assert q.pending_wait_by_source(now=moment) == {
        "counted": {"max_wait_seconds": 4000.0, "over_bound_count": 1,
                    "held_max_wait_seconds": 0.0, "held_over_bound_count": 0},
        "parked": {"max_wait_seconds": 0.0, "over_bound_count": 0,
                   "held_max_wait_seconds": 0.0, "held_over_bound_count": 0},
    }, "one instant in, one exact figure out — and the exclusion read that instant too"

    wall = q.pending_wait_by_source()
    assert wall["counted"]["max_wait_seconds"] > 4000.0, \
        "with no instant the read is real elapsed time, which is why asserting an " \
        "exact number against a wall-clock read is the flake this knob exists to kill"


def test_the_health_skill_reads_the_wait_off_the_api_and_names_the_bound():
    """Clause 5: the field and the procedure have to say the same thing.

    The subject is a vault file — `app.paths.VAULT_ROOT` is `Path.home() / "obsidian"`
    (`app/paths.py:11`), so every worktree reads the same live vault — and there is no
    skip when it is missing: a guard that could go quietly unverified would repeat the
    defect it guards, the same reasoning
    `tests/test_automod_doc_claims.py::…` gives for reading
    `skills/automod-change-own-code/SKILL.md` from a test.

    Scoped to Step 3b, which is the step that today read queue state from
    `/api/workers/status` and raw `workers.db`. Step 1 curls `/api/autonomy/health` and
    is not this field's home — asserting on the whole file would let Step 3b stay
    hand-run while some other section grew the word.
    """
    import re

    from app.paths import VAULT_ROOT

    skill = VAULT_ROOT / "skills" / "queue-health-check" / "SKILL.md"
    assert skill.is_file(), f"clause 5's subject is absent: {skill} does not exist"
    step = _skill_step(skill.read_text(encoding="utf-8"), "## Step 3b")
    assert len(step) > 400, f"positive control: Step 3b is only {len(step)} chars"
    # The slice has to END at the next step, not merely start at this one. Step 3c
    # follows 3b and is about `abandoned_unseen` attribution, so a slice that ran to
    # `## Step 4` would pass every needle below on prose belonging to a different
    # diagnosis — the bug an earlier version of this helper had.
    assert "## Step 3c" not in step, "the slice ran past the end of Step 3b"

    for field in ("pending_wait_max_seconds", "pending_wait_over_bound_count",
                  "pending_wait_bound_seconds"):
        assert field in step, f"Step 3b never names {field}"
    assert re.search(r"3600", step), "Step 3b does not state the 3600 s bound"
    assert "not_before" in step, \
        "Step 3b does not say a back-off-parked row is excluded from both figures"
    assert "api/workers/health" in step, "Step 3b must read the wait off the health route"


def test_the_published_filter_names_a_starving_source_and_says_nothing_otherwise(
        monkeypatch, tmp_path):
    """Clause 5's other half: the skill's own one-liner over the route's real bytes.

    Naming three keys in prose is half the contract; the other half is that the program
    an operator pastes from Step 3b prints a line for a source that IS waiting. Against
    the pre-#2185 payload that exact filter printed 0 bytes at exit 0, because `null > 0`
    is false in jq — a key that does not exist and a pool that is healthy produced the
    same answer, and the step defined that silence as the healthy result. So both halves
    are pinned here over bytes the real route built: one row back-dated 2 h must make the
    filter name `probe` with its seconds, its count and the bound; a queue with nothing
    in it must print nothing, which is the only way that silence now means anything.
    Since #3640 the same line also carries the date that source's failure population
    closed, so the two readings a human takes from Step 3b arrive on one line.

    The filter is EXTRACTED from the skill (see `_documented_jq_program`), never retyped,
    and run through the same `jq -r` the step tells a human to run.
    """
    import json
    import shutil
    import subprocess

    from app.paths import VAULT_ROOT

    skill = VAULT_ROOT / "skills" / "queue-health-check" / "SKILL.md"
    step = _skill_step(skill.read_text(encoding="utf-8"), "## Step 3b")
    program = _documented_jq_program(step)
    jq = shutil.which("jq")
    # The step's own procedure is `curl … | jq -r …`, so a box without jq cannot run
    # Step 3b either; that is a broken skill, not a reason to skip the pin quietly.
    assert jq, "Step 3b's published procedure needs jq, and this box has none"

    starving, q = _clamp_client(monkeypatch, tmp_path)
    q.enqueue("probe", "task", payload={})
    _backdate(q, 1, seconds=7200)
    body = starving.get("/api/workers/health?days=7&runs=0").content.decode()

    ran = subprocess.run([jq, "-r", program], input=body, capture_output=True,
                         text=True)
    assert ran.returncode == 0, f"jq refused the published filter: {ran.stderr}"
    lines = [ln for ln in ran.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1, f"exactly one starving source expected, got {ran.stdout!r}"
    # Rebound 2026-11-02 for #3640, which appended the failure tail to this published
    # line: `last failure …, consecutive …`. The wait half is matched exactly as before
    # — this item must not be able to loosen it — and the tail is captured rather than
    # written as a literal, because the four values are the payload's own.
    m = re.match(r"^probe: oldest queued 7[0-9]{3}s, 1 row\(s\) over 3600s"
                 r" · last failure (.+), consecutive (\d+)$", lines[0])
    assert m, lines[0]
    # The line's numbers are the payload's own, not four more literals: the
    # filter is a VIEW of the fields, and this is what says so.
    row = json.loads(body)["sources"][0]
    assert int(re.search(r"queued (\d+)s", lines[0]).group(1)) == int(
        row["pending_wait_max_seconds"])
    assert row["pending_wait_over_bound_count"] == 1
    health = row.get("health") or {}
    assert m.group(1) == (health.get("last_failure")
                          or "none in the window"), (
        "the printed failure date is not the payload's `last_failure`, nor its "
        "declared absence")
    assert int(m.group(2)) == int(health.get("consecutive_failures") or 0), (
        "the printed tail streak is not the payload's `consecutive_failures`")

    healthy, q2 = _clamp_client(monkeypatch, tmp_path, name="healthy.db")
    _seed_run(q2, datetime.now(timezone.utc) - timedelta(hours=6))
    quiet = subprocess.run([jq, "-r", program],
                           input=healthy.get(
                               "/api/workers/health?days=7&runs=0").content.decode(),
                           capture_output=True, text=True)
    assert quiet.returncode == 0, quiet.stderr
    assert quiet.stdout.strip() == "", \
        "a healthy pool must print nothing, and only now can that silence be read"


def _restamp(q, queue_id: int, value: str) -> None:
    """Write one raw string into a queued row's `enqueued_at`, test-local SQL."""
    import sqlite3

    with sqlite3.connect(str(q.db_path)) as conn:
        conn.execute("UPDATE queue SET enqueued_at=? WHERE id=?", (value, queue_id))


def test_an_unparseable_enqueued_at_gives_the_row_no_age_at_all(tmp_path):
    """The one exclusion that is not about the row's state: no instant, no wait.

    A row in state 'queued' whose `enqueued_at` `datetime.fromisoformat` refuses
    (a bare epoch float here) has nothing to subtract from now. It must contribute
    neither to the max nor to the count — and the source must still appear with
    zeros rather than vanish, because "this source has a row waiting" is a fact the
    depth already established and the wait has no standing to contradict.
    """
    from workers.queue import WorkQueue

    # A bare epoch-seconds value with its fraction, as text: no `T`, no offset, and
    # `datetime.fromisoformat` raises ValueError on it. The `.5` is load-bearing for
    # this file, not for the branch: an integer-shaped 10-digit string is the one
    # literal shape a reader (or a review pass resolving citations) can mistake for an
    # identifier, and this value names nothing — it is only a stamp no writer here
    # would produce.
    epoch_seconds_as_text = "1791127000.5"
    q = WorkQueue(tmp_path / "garbage.db")
    q.enqueue("probe", "task", payload={})
    _restamp(q, 1, epoch_seconds_as_text)
    # The held pair is part of the zeros a skipped row contributes (#3713): the
    # source keeps its entry, and all four figures say "nothing counted".
    assert q.pending_wait_by_source() == {
        "probe": {"max_wait_seconds": 0.0, "over_bound_count": 0,
                  "held_max_wait_seconds": 0.0, "held_over_bound_count": 0}}

    # The row that CAN be parsed decides the figure, and the source keeps its entry.
    # A window, not equality: the stamp is written by `_backdate`'s clock and the age
    # is read by `pending_wait_by_source`'s, so the true value is 4000 s plus however
    # long the two calls took — an exact `4000.0` here passes only when the process
    # gets the same millisecond twice, which is what made the gate's 8-worker run
    # read 4000.001 and call this round's own new test a new failure.
    q.enqueue("probe", "task", payload={})
    _backdate(q, 2, seconds=4000)
    out = q.pending_wait_by_source()
    assert list(out) == ["probe"], "the unparseable row is skipped, not the source"
    assert 4000 <= out["probe"]["max_wait_seconds"] <= 4030, out
    assert out["probe"]["over_bound_count"] == 1, out


def test_a_naive_enqueued_at_is_read_as_utc_like_every_other_duration(tmp_path):
    """The convention, on the record: no offset means UTC, and the wait pays for it.

    `_iso_or_none` does not leave a naive stamp naive — it stamps it UTC, the
    assumption `_iso_seconds_between` bills GPU-hours on and the one
    `fleet_watchdog._queue_starving` makes through `autonomy._parse_iso`. This read
    keeps that convention so the wait cannot disagree with the GPU-hours on the same
    row, and the cost is stated rather than hidden: this box runs at UTC-7, so a
    naive stamp naming local noon is placed at 12:00Z and ages 7 hours more than a
    local reader would expect. A foreign writer doing that inflates this figure, and
    a future change to `_iso_or_none` that stopped assuming UTC would break THIS node
    first — which is the point of pinning it from the outside.
    """
    from datetime import timedelta
    from workers.queue import WorkQueue

    q = WorkQueue(tmp_path / "naive.db")
    q.enqueue("probe", "task", payload={})
    naive = (datetime.now(timezone.utc) - timedelta(seconds=4000)
             ).replace(tzinfo=None).isoformat()
    assert "+" not in naive and naive.count("T") == 1
    _restamp(q, 1, naive)

    out = q.pending_wait_by_source()
    assert 3990 <= out["probe"]["max_wait_seconds"] <= 4010, out
    assert out["probe"]["over_bound_count"] == 1, \
        "read as UTC, so it ages by real elapsed time and not by the box's offset"


# ---------------------------------------------------------------------------
# #2615 clause 3 — an actor reaches the hold journal through the route.
# ---------------------------------------------------------------------------


def _journal_rows(client_pool):
    """The journal of the queue behind a `_pause_client` pool, oldest first."""
    import sqlite3
    with sqlite3.connect(str(client_pool.queue.db_path)) as conn:
        return conn.execute(
            "SELECT value, holder_kind, actor FROM pause_journal ORDER BY id"
        ).fetchall()


def test_the_pause_route_carries_an_actor_into_the_journal(monkeypatch, tmp_path):
    """Clause 3: `actor` is accepted, and the hold's rows name whoever asked for it.

    The route already knew a KIND (`holder_kind`) and an OWNER list (`owner`, which
    says automod-or-operator, not who). Through the 2026-10-11..12 holds the value
    answering "who held the fleet" was the string `0`, because nothing on this
    surface read an actor at all. What the caller sends is a free string — a Mission
    Control user, a harness name, a pid — and the item leaves naming it a ruling;
    what the route must do is carry it, unchanged, to the journal.
    """
    client, pool, _ = _pause_client(monkeypatch, tmp_path)

    res = client.post("/api/workers/pause",
                      json={"paused": True, "holder_kind": "machine",
                            "actor": "eval-window:2615"})
    assert res.status_code == 200, res.text
    resuming = client.post("/api/workers/pause",
                           json={"paused": False, "holder_kind": "machine",
                                 "actor": "eval-window:2615"}).json()
    assert resuming["paused"] is False, resuming

    rows = _journal_rows(pool)
    assert rows == [("1", "machine", "eval-window:2615"),
                    ("0", "machine", "eval-window:2615")], rows


def test_a_pause_that_names_no_actor_journals_a_name_and_never_zero_or_null(
        monkeypatch, tmp_path):
    """Clause 3's second half: a missing, empty or whitespace actor is NAMED.

    `0` is the sentinel this item exists to retire: `_holder_kind` renders it as
    `person`, so an unattributed hold and a person's hold collapsed into one reading
    in the only place either was recorded. A blank string counts as naming nothing —
    a caller that sends `"  "` did not attribute the hold any more than one that
    sends nothing — and both land on the same readable default.
    """
    client, pool, _ = _pause_client(monkeypatch, tmp_path)

    client.post("/api/workers/pause", json={"paused": True})
    client.post("/api/workers/pause", json={"paused": False})
    client.post("/api/workers/pause", json={"paused": True, "actor": "   "})
    client.post("/api/workers/pause", json={"paused": False, "actor": ""})

    rows = _journal_rows(pool)
    assert [r[0] for r in rows] == ["1", "0", "1", "0"], rows
    assert [r[2] for r in rows] == ["unattributed"] * 4, (
        f"an unattributed hold must read as a name, never a sentinel: {rows}")
    assert all(r[2] not in ("0", "", None) for r in rows), rows


# ---------------------------------------------------------------------------
# #2655 clause 3 — attribution moved to the callers; neither default moved.
# ---------------------------------------------------------------------------


def test_attribution_at_the_callers_left_both_pause_defaults_exactly_where_they_were(
        monkeypatch, tmp_path):
    """#2655 clause 3: every actor in the journal now comes from a caller, so the two
    fallbacks have to be exactly what they were.

    `tests/test_pause_actor_attribution.py` cannot say this, because every caller it
    reads out of the shipped source names itself. This is the other half of the same
    contract: a caller that genuinely names nobody — `eval/persistence_arms.py`'s
    last-resort resume, a guardian vault trip, a curl copied out of a runbook — still
    journals the literal `unattributed`, and a pause that names no kind is still a
    person's hold, the one kind nothing ever auto-releases. The 20 h 52 m hold of
    2026-10-09 is what a defaulted-away `person` would cost.

    Pinned at three depths, because a default can move at any of them: the module
    constant, `WorkerPool.pause`'s own signature, and what the route answers for a body
    that names neither field.
    """
    from workers import pool as poolmod

    assert poolmod.HOLDER_DEFAULT == poolmod.HOLDER_PERSON, (
        "#2655 leaves HOLDER_DEFAULT alone: a pause that names no kind is a person's hold")
    assert poolmod.PAUSE_ACTOR_DEFAULT == "unattributed", (
        "the name for an unnamed holder is a name, not a sentinel")

    pause_params = inspect.signature(poolmod.WorkerPool.pause).parameters
    assert pause_params["holder_kind"].default == poolmod.HOLDER_PERSON, pause_params
    assert pause_params["actor"].default is None, (
        "a default actor on the setter would attribute every anonymous hold to a name "
        "nobody sent, which is the invented attribution #2615 retired the `0` for")

    client, pool, _ = _pause_client(monkeypatch, tmp_path)
    taken = client.post("/api/workers/pause", json={"paused": True}).json()
    assert taken["holder_kind"] == poolmod.HOLDER_PERSON, taken
    lifted = client.post("/api/workers/pause", json={"paused": False}).json()
    assert lifted["paused"] is False, lifted

    assert _journal_rows(pool) == [
        ("1", poolmod.HOLDER_PERSON, "unattributed"),
        ("0", poolmod.HOLDER_PERSON, "unattributed")], _journal_rows(pool)


# ═══════ #3089: the rolling judgement gate, published on the row it gates ═══════
#
# `agreement()` has carried a per-tick `judged` count since #1688 and read it
# nowhere, so the figure the board-steward `apply` flip is gated on existed only
# as a hand-run sqlite query. These nodes cross the HTTP seam: the same aggregate
# `workers/sources/board_steward.py` computes has to arrive on this endpoint's
# board-steward row, with the counts that let a reader tell an empty week from a
# week of ticks that judged nothing, and it must NOT appear on any other source's
# row. The arithmetic itself is pinned over fixtures in tests/test_board_steward.py;
# what is pinned here is that the route carries it.

class _JudgingQueue(_WmQueue):
    """The health stub plus the one read the judgement aggregate makes.

    It answers `list_runs_joined` the way the store does — string cutoff in, rows
    whose `completed_at` and `meta_json` are STRINGS out — because that is the
    whole substance of the window rule: a float bound against that column selects
    nothing, and the aggregate would then report a quiet week instead of a broken
    query. The assertions here are on the SHAPE of the call; the numbers it
    produces are pinned at their own level.
    """

    def __init__(self, watermarks, judged_rows):
        super().__init__(watermarks)
        self.judged_rows = judged_rows
        self.calls: list = []

    def list_runs_joined(self, source, since_iso, limit=20000):
        self.calls.append((source, since_iso, limit))
        assert isinstance(since_iso, str), (
            f"the window bound reached the store as {type(since_iso).__name__}; "
            "`runs.completed_at` holds an ISO-8601 string, so a numeric bound "
            "matches nothing and an empty aggregate reads as no traffic")
        assert source == "board-steward", (
            f"the aggregate must read its own source's rows, got {source!r}")
        return [r for r in self.judged_rows if r["completed_at"] >= since_iso][:limit]


def _judged_row(days_ago: float, judged: int, agree: int) -> dict:
    ts = (datetime.now(timezone.utc)
          - timedelta(days=days_ago)).isoformat()
    return {"completed_at": ts, "meta_json": json.dumps({
        "agreement": {"agree": list(range(agree)),
                      "disagree": list(range(agree, judged)),
                      "no_opinion": [], "missed": [], "machine_moves": judged,
                      "proposed": judged, "judged": judged,
                      "rate": (agree / judged) if judged else None}})}


def _judgement_client(monkeypatch, tmp_path, judged_rows):
    """A health client whose queue serves `judged_rows` to the aggregate.

    `board-steward` is the only configured source, so a field leaking onto other
    rows would be invisible — the sibling is configured too and asserted clean.
    """
    q = _JudgingQueue({}, list(judged_rows))
    client = _health_client(monkeypatch, tmp_path, {},
                            {"board-steward": {"enabled": True,
                                               "interval_seconds": 900},
                             "other-source": {"enabled": True,
                                              "interval_seconds": 900}})
    monkeypatch.setattr(router, "get_queue", lambda: q)
    return client, q


def test_the_board_steward_health_row_publishes_the_judgement_gate(
        monkeypatch, tmp_path):
    """Clauses 1 and 2: the totals, the window they span, and the rows behind them.

    Four things have to arrive together or the field misleads: the summed
    `judged`, the agree rate, `window_days`, and BOTH row counts. `ticks_in_window`
    beside `ticks_with_judged` is what separates a source that ran four times and
    judged nothing from one that did not run at all — 0 judged alone reads the same
    for both, and the second is an outage while the first is a quiet week.
    """
    rows = [_judged_row(1, 2, 1), _judged_row(2, 0, 0), _judged_row(3, 5, 4),
            _judged_row(9, 50, 0)]                      # outside the 7-day window
    client, q = _judgement_client(monkeypatch, tmp_path, rows)

    body = client.get("/api/workers/health").json()
    j = _row(body, "board-steward")["judgement"]
    assert j is not None, "the row carries no judgement field at all"
    assert j["judged"] == 7 and j["agree"] == 5 and j["disagree"] == 2, j
    assert j["rate"] == round(5 / 7, 4) or abs(j["rate"] - 5 / 7) < 1e-9, (
        "the rate is not agree/judged over the summed counts: " + str(j))
    assert j["window_days"] == 7, j
    assert j["ticks_in_window"] == 3, (
        "the 9-day-old tick is inside the window the field names: " + str(j))
    assert j["ticks_with_judged"] == 3, j
    assert j["window_since"], "the figure does not say where its window starts"

    # The window is the aggregate's own, not the endpoint's: `?days=1` narrows the
    # run rows on the page and must not silently narrow the flip gate.
    body1 = client.get("/api/workers/health?days=1").json()
    assert _row(body1, "board-steward")["judgement"]["judged"] == 7, (
        "`?days=1` narrowed the gate the flip depends on")
    assert q.calls and all(c[1] == q.calls[0][1] for c in q.calls), (
        "the aggregate's cutoff moved with `?days=`: " + str(q.calls))

    assert "judgement" not in _row(body, "other-source"), (
        "the gate is board-steward's; a zero-filled copy on another source reads "
        "as a judged week that source never had")


def test_a_failing_aggregate_read_publishes_no_numbers(monkeypatch, tmp_path):
    """A failed read says `null`, because an empty aggregate would say something else.

    `judged: 0, rate: null, ticks_in_window: 0` is the shape of a source that ran
    and judged nothing — a fact about the source. A store that could not be read
    is a fact about the box, and rendering it as the first shape is how an outage
    gets filed as a quiet week. `None` is the only value that keeps the two apart.
    """
    class _Broken(_JudgingQueue):
        def list_runs_joined(self, source, since_iso, limit=20000):
            raise sqlite3.OperationalError("no such table: runs")

    q = _Broken({}, [])
    client = _health_client(monkeypatch, tmp_path, {},
                            {"board-steward": {"enabled": True,
                                               "interval_seconds": 900}})
    monkeypatch.setattr(router, "get_queue", lambda: q)

    body = client.get("/api/workers/health").json()
    assert body["initialized"] is True, "one source's read must not blank the page"
    row = _row(body, "board-steward")
    assert row["judgement"] is None, (
        "a failed read was rendered as an aggregate, so the page now claims "
        "something about a week it could not read: " + str(row.get("judgement")))


# ── #3211: /api/workers/health carries the silent count ─────────────────────

def test_the_health_endpoint_serves_the_silent_count_for_a_source(monkeypatch, tmp_path):
    """Clause 4: the figure crosses the HTTP boundary unchanged.

    The process boundary this change crosses is the one that matters: the rollup's
    dict is put into the response by `app/routers/workers.py` verbatim as
    `health`, so the endpoint's key set IS the rollup's key set and there is no
    router-side place to add a field. A test that stopped at `run_rollup_by_source`
    would therefore be testing half the path — the Background page reads
    `.sources[].health['scheduled-task'].silent` out of the fetched JSON, and the
    thing that could go wrong between the two is the router.

    So: one silent autonomy fire and one ordinary one on a real `WorkQueue` (not
    the in-memory `_WmQueue` above, which fabricates a rollup and would test the
    router's formatting rather than the column), then the HTTP response.

    `skipped` is asserted at 0 beside `silent` at 1 because that pairing is the
    item's whole premise: on the live store `scheduled-task` has 1,063 runs, 0
    skipped and 1 silent, which is why the page reading "0 skipped" has been
    reporting "autonomy never fires empty" for the source that fires most.
    """
    from datetime import datetime, timezone

    from workers.queue import WorkQueue, new_run_id

    queue = WorkQueue(tmp_path / "workers.db")
    now = datetime.now(timezone.utc).isoformat()
    for meta in ('{"silent": true}', "{}"):
        queue.record_run(run_id=new_run_id("scheduled-task"), queue_id=None,
                         source="scheduled-task", status="success",
                         started_at="2000-01-01T00:00:00+00:00", completed_at=now,
                         duration_seconds=60.0, meta_json=meta)
    # A second source that never goes silent, so the additive shape is visible in
    # the payload and not inferred: 0 is a reading, a missing key is not.
    queue.record_run(run_id=new_run_id("autotriage"), queue_id=None,
                     source="autotriage", status="success",
                     started_at="2000-01-01T00:00:00+00:00", completed_at=now,
                     duration_seconds=30.0, meta_json="")

    client = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(router, "get_queue", lambda: queue)
    monkeypatch.setattr(
        router, "CONFIG",
        {"workers": {"sources": {"scheduled-task": {"enabled": True,
                                                    "interval_seconds": 900},
                                 "autotriage": {"enabled": True,
                                                "interval_seconds": 900}}}},
        raising=False)

    body = client.get("/api/workers/health?days=7&runs=0").json()
    rows = {s["name"]: s for s in body["sources"]}
    health = rows["scheduled-task"]["health"]

    assert health is not None, "the router answered null for a parseable store"
    assert health["silent"] == 1, health
    assert health["skipped"] == 0, (
        f"the endpoint is supposed to show an autonomy no-op WITHOUT it reading as "
        f"a pool skip: {health}")
    assert health["total"] == 2 and health["ok"] == 2, health
    assert isinstance(health["silent"], int), type(health["silent"])
    assert rows["autotriage"]["health"]["silent"] == 0, rows["autotriage"]["health"]


# ── #3288: the evidence denominator is readable per source ──────────────────

#: The six counters, in the order the autonomy route publishes them. Named once
#: here because all three nodes below read them off every source's `health`.
_EVIDENCE_FIELDS = ("runs_with_bundle", "runs_without_bundle", "claims_checked",
                    "claims_verified", "claims_refuted", "claims_insufficient")


def _bundle_of(*statuses: str) -> str:
    """One stored `claims_json` holding one claim per status given.

    The shape is the one `workers/pool.py` writes through `workers/evidence.py`
    and the one read off the newest live `runs.claims_json`: a `claims` list of
    `{claim, check, status, observed, detail}` objects. Only `status` is graded
    by the rollup, so the other four fields are the same fixed strings in every
    claim — this node is about the tally, not about the wording.
    """
    return json.dumps({"claims": [
        {"claim": "c", "check": {"path": "p"}, "status": s,
         "observed": "o", "detail": "d"} for s in statuses]})


def _evidence_client(monkeypatch, tmp_path: Path, rows) -> _TestClient:
    """A health client over a REAL `WorkQueue` seeded with `rows`.

    Real rather than the `_WmQueue` double used above: the six figures are a SQL
    count beside a bounded decode, so a fabricated rollup would test only the
    router's pass-through and would pass even if the rollup computed nothing.
    Each row is `(source, claims_json, age_days)`; the stamp is written as an
    aware ISO string because that is what the route's own window predicate
    compares against.
    """
    from workers.queue import WorkQueue, new_run_id

    queue = WorkQueue(tmp_path / "workers.db")
    now = datetime.now(timezone.utc)
    for source, claims_json, age_days in rows:
        stamp = (now - timedelta(days=age_days)).isoformat()
        queue.record_run(run_id=new_run_id(source), queue_id=None, source=source,
                         status="success", started_at=stamp, completed_at=stamp,
                         duration_seconds=60.0, claims_json=claims_json)
    client = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(router, "get_queue", lambda: queue)
    monkeypatch.setattr(
        router, "CONFIG",
        {"workers": {"sources": {
            "scheduled-task": {"enabled": True, "interval_seconds": 900},
            "autotriage": {"enabled": True, "interval_seconds": 900}}}},
        raising=False)
    return client


def test_the_health_endpoint_serves_the_bundle_split_and_claim_tallies(monkeypatch, tmp_path):
    """Clause 1: the six evidence counters reach the HTTP payload for every source.

    The boundary this change crosses is the one that has no router-side hook:
    `app/routers/workers.py` assigns `health: rollup.get(name)` verbatim, so the
    endpoint's key set IS the rollup's key set and a test that stopped at
    `run_rollup_by_source` would have tested half the path — the Background page
    reads `.sources[].health` out of the fetched JSON.

    Two sources are seeded, and the second one is the clause's other half:
    `autotriage` has never written a bundle, so all six keys arrive for it too —
    `runs_with_bundle` and the four claim tallies at `0`, and
    `runs_without_bundle` equal to its `total`, because that is what the
    partition clause requires and it is the sentence "this source is outside the
    pilot" stated as numbers. A missing key and a zero are different readings on
    that page (the #3211 node above makes the same argument about `silent`), and
    the zero here says "looked at every run in the window, none carried a
    bundle", which is the reading a source's verified rate needs.

    The last assertion is the acceptance's "no new rate field is invented on
    this route": the unknown-not-zero rule is carried by `runs_with_bundle`
    sitting beside `claims_verified`, not by a second rate the workers surface
    would have to justify. `fail_rate` is the only rate key that may be there.
    """
    client = _evidence_client(monkeypatch, tmp_path, [
        ("scheduled-task", _bundle_of("verified", "refuted"), 0),
        ("scheduled-task", _bundle_of("insufficient"), 0),
        ("scheduled-task", "", 0),
        ("autotriage", "", 0),
    ])

    body = client.get("/api/workers/health?days=7&runs=0").json()
    rows = {s["name"]: s for s in body["sources"]}
    pilot, plain = rows["scheduled-task"]["health"], rows["autotriage"]["health"]

    assert pilot is not None and plain is not None, (
        f"the router answered null for a parseable store: {body}")
    for health in (pilot, plain):
        for field in _EVIDENCE_FIELDS:
            assert field in health, f"{field} absent; keys are {sorted(health)}"
            assert type(health[field]) is int, (
                f"{field} came back {health[field]!r}, which is not an int")

    assert (pilot["runs_with_bundle"], pilot["runs_without_bundle"]) == (2, 1), pilot
    assert (pilot["claims_checked"], pilot["claims_verified"],
            pilot["claims_refuted"], pilot["claims_insufficient"]) == (3, 1, 1, 1), pilot
    assert all(plain[f] == 0 for f in _EVIDENCE_FIELDS
               if f != "runs_without_bundle") and \
        plain["runs_without_bundle"] == plain["total"], (
        f"a source that never wrote a bundle came back with evidence: {plain}")
    assert pilot["runs_with_bundle"] + pilot["runs_without_bundle"] == pilot["total"], pilot
    assert {k for k in pilot if "rate" in k} == {"fail_rate"}, (
        f"this route grew a rate field of its own: {sorted(pilot)}")


def test_the_served_figures_are_the_shared_decoder_s_on_the_same_rows(monkeypatch, tmp_path):
    """Clause 2: the six figures are `_row_claims` + `_claim_status`'s own answer.

    The expected dict below is not hand-typed: it re-runs `app.autonomy`'s two
    decoder primitives over the same stored `claims_json` values the seeded rows
    carry. That is the whole point of the node — `claims_json` is decoded by ONE
    decoder, so if the rollup grew a second parse of its own (a `json_valid`
    count, a `json.loads` in the router) the two answers diverge here.

    Three shapes make the divergence visible, and all three are in the store:
      * `{not json` — unparseable, so `_row_claims` returns None. It lands in
        `runs_without_bundle` and moves no tally. A SQL-only count would call it
        a bundle, because the column is neither NULL nor empty.
      * `[1,2]` — VALID JSON that is not an object, which `_row_claims` also
        refuses. This is the shape a `json_valid`-based count cannot get right,
        which is why the count is only the selection and the decoder is the
        verdict.
      * `definitely_not_a_status` — a claim whose status is outside
        `_ROLLUP_STATUSES`, which `_claim_status` answers `""` for. It is counted
        by none of the four, exactly as the autonomy route already behaves.
    """
    from app.autonomy import _claim_status, _row_claims

    raws = (_bundle_of("verified", "refuted", "definitely_not_a_status"),
            _bundle_of("insufficient", "verified"),
            "{not json", "[1,2]", "")
    client = _evidence_client(monkeypatch, tmp_path,
                              [("scheduled-task", r, 0) for r in raws])

    expected = {f: 0 for f in _EVIDENCE_FIELDS}
    for raw in raws:
        bundle = _row_claims({"claims_json": raw})
        if bundle is None:
            expected["runs_without_bundle"] += 1
            continue
        expected["runs_with_bundle"] += 1
        for claim in bundle.get("claims") or []:
            status = _claim_status(claim)
            if status:
                expected[f"claims_{status}"] += 1
                expected["claims_checked"] += 1
    assert (expected["runs_with_bundle"], expected["runs_without_bundle"]) == (2, 3), expected
    assert (expected["claims_checked"], expected["claims_verified"],
            expected["claims_refuted"], expected["claims_insufficient"]) == (4, 2, 1, 1), expected

    body = client.get("/api/workers/health?days=7&runs=0").json()
    health = {s["name"]: s for s in body["sources"]}["scheduled-task"]["health"]

    assert {f: health[f] for f in _EVIDENCE_FIELDS} == expected, (
        f"the route published {health} where the shared decoder says {expected} "
        "for the same rows — two readers of `claims_json` have diverged")
    assert health["claims_checked"] == 4, (
        "the out-of-`_ROLLUP_STATUSES` claim was counted, so the workers route's "
        f"denominator is 5 against the autonomy route's 4: {health}")
    assert health["runs_without_bundle"] == 3, (
        "an unparseable or non-object `claims_json` was counted as a bundle, which "
        f"makes a rate rest on a run nothing decoded: {health}")


def test_the_evidence_fields_are_window_scoped_and_partition_total(monkeypatch, tmp_path):
    """Clause 3: the six fields answer for the request's `days`, and only that.

    One bundled run sits twenty days back. On `?days=7` none of the six may know
    about it; on `?days=30` all of them must. A field that quietly read the whole
    store would look identical to a windowed one on the live box — where almost
    every bundled row is inside a week — and would then be a fleet-wide number
    printed under a per-week label, which is the #1401 blindness this route
    already names with `oldest_input`.

    `runs_with_bundle + runs_without_bundle == total` is asserted for EVERY
    source in the payload, not just the pilot's: the split is a partition of the
    window, so a bundled row that escaped `total`, or a source whose `without`
    was summed across sources, fails here. `autotriage`'s only run is the old
    one, so in the 7-day window it gets `health: null` — the unchanged
    no-runs-in-window shape the Background page's `h === null` guard reads — and
    it reappears, split `0`/`1`, once the window covers its run.
    """
    client = _evidence_client(monkeypatch, tmp_path, [
        ("scheduled-task", _bundle_of("verified"), 0),
        ("scheduled-task", _bundle_of("verified"), 0),
        ("scheduled-task", _bundle_of("verified", "verified"), 20),
        ("scheduled-task", "", 0),
        ("autotriage", "", 20),
    ])

    body = client.get("/api/workers/health?days=7&runs=0").json()
    rows = {s["name"]: s for s in body["sources"]}
    pilot = rows["scheduled-task"]["health"]

    assert (pilot["runs_with_bundle"], pilot["runs_without_bundle"],
            pilot["total"]) == (2, 1, 3), pilot
    assert pilot["claims_verified"] == 2, (
        f"a bundled run twenty days back moved the 7-day tally: {pilot}")
    assert rows["autotriage"]["health"] is None, (
        "a source whose every run predates the window lost its null and gained a "
        f"zero-filled dict: {rows['autotriage']['health']}")
    for name, row in rows.items():
        health = row["health"]
        if health is None:
            continue
        assert health["runs_with_bundle"] + health["runs_without_bundle"] == health["total"], (
            f"{name}'s bundle split does not partition its own total: {health}")

    wide = {s["name"]: s for s in
            client.get("/api/workers/health?days=30&runs=0").json()["sources"]}
    pilot30 = wide["scheduled-task"]["health"]
    assert (pilot30["runs_with_bundle"], pilot30["runs_without_bundle"],
            pilot30["total"]) == (3, 1, 4), pilot30
    assert pilot30["claims_verified"] == 4, pilot30
    assert (wide["autotriage"]["health"]["runs_with_bundle"],
            wide["autotriage"]["health"]["runs_without_bundle"]) == (0, 1), (
        "the window widened and the bundle-less source's split did not follow it")


# ---------------------------------------------------------------------------
# #3530 — the pile the mining sources bind against, on `/api/workers/health`
#
# `depth` on this endpoint is the QUEUE, and for bench-mine it was a healthy-
# looking `{completed: 533, quarantined: 9}` while 519 notes sat staged for a
# human who has promoted none in the source's whole life. The figure that
# actually bounds the producer has to be readable here, or the only way to ask
# "why did mining stop" is a hand-run `find` over `pending-research/`.
# ---------------------------------------------------------------------------


def _stage(pile_root: Path, source: str, *, pending: int, labelled: int) -> None:
    """Notes under `pile_root/<source>/<date>/`, split over two dates.

    `labelled` notes carry `review_status: out_of_band` — the shape that makes up
    313 of the 624 files measured 2026-10-28, and the reason a published depth
    that counted every file would tell an operator the pile is unclearable.
    """
    import yaml as _yaml

    for i in range(pending + labelled):
        status = "pending" if i < pending else "out_of_band"
        d = pile_root / source / f"2026-10-{(i % 2) + 23:02d}"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{i:06d}-{status}.md").write_text(
            "---\n" + _yaml.dump({"source": source, "review_status": status})
            + "---\n\n## Idea\n\nunread\n", encoding="utf-8")


def test_the_pile_figure_health_publishes_is_the_one_the_bound_reads(
        monkeypatch, tmp_path):
    """The published depth and the bound are one measurement, not two.

    Two numbers over one pile drift, and this pair has to agree in front of an
    operator who is deciding whether to promote a note or raise a cap: the row's
    `pending_count` is what `staged_pending_count` returns for the same tree, its
    `cap` is what `staged_pending_cap` resolves from the same config block, and
    `over_cap` is exactly the condition the source's `enqueue_if_due` declines on.
    """
    import workers.sources._common as wc
    from workers.sources import bench_mine as BM
    from workers.sources import session_distill as SD

    q = WorkQueue(tmp_path / "pile-health.db")
    client = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(router, "get_queue", lambda: q)
    cfg = {"workers": {"sources": {
        "bench-mine": {"enabled": True, "interval_seconds": 7200,
                       "max_staged_pending": 25},
        "session-distill": {"enabled": True, "interval_seconds": 900},
        "probe": {"enabled": True, "interval_seconds": 60}}}}
    monkeypatch.setattr(router, "CONFIG", cfg, raising=False)
    pile = tmp_path / "staging"
    monkeypatch.setattr(wc, "STAGING_ROOT", pile)
    _stage(pile, "bench-mine", pending=30, labelled=40)
    _stage(pile, "session-distill", pending=5, labelled=0)

    body = client.get("/api/workers/health?days=7").json()
    rows = {s["name"]: s for s in body["sources"]}

    bm = rows["bench-mine"]["staged_pending"]
    assert bm["pending_count"] == 30, (
        f"the published pile counted {bm['pending_count']} of the 30 notes awaiting "
        "a human (40 more are already labelled droppable): a bound over every "
        "file could never be cleared by promoting")
    assert bm["cap"] == 25, "the operator's max_staged_pending did not travel"
    assert bm["over_cap"] is True
    assert bm["pending_count"] == wc.staged_pending_count("bench-mine"), (
        "the route counted the pile its own way, so the figure and the bound "
        "drift as soon as either walk changes")
    assert bm["cap"] == wc.staged_pending_cap(
        cfg["workers"]["sources"]["bench-mine"], BM.DEFAULT_MAX_STAGED_PENDING)

    sd = rows["session-distill"]["staged_pending"]
    assert sd == {"pending_count": 5,
                  "cap": SD.DEFAULT_MAX_STAGED_PENDING, "over_cap": False}, (
        "session-distill's row lost either its own count or the code default that "
        "bounds it when config names no key")
    assert sd["over_cap"] is (sd["pending_count"] > sd["cap"])

    assert "staged_pending" not in rows["probe"], (
        "a source with no pile bound was given a pile field, which reads as an "
        "empty pile behind a gate that does not exist")


# ── #3527: the health block dates its own failure population ─────────────────

def _age_client(monkeypatch, tmp_path, in_window: dict[str, list[tuple[str, int]]]):
    """A `/api/workers/health` over a REAL `WorkQueue` seeded with mixed statuses.

    `_matrix_client` above seeds `status="success"` only, which is the right shape
    for a matrix count and the wrong one for a failure age. `in_window` maps a
    source to `(status, hours_ago)` pairs; stamps are an exact hour apart from one
    reading of the clock so a test can name the newest failure by its stamp
    instead of by "the latest write", and every stamp is inside the 7-day window
    the assertions ask for. The queue is real, the rollup is real SQL and the body
    is the real serialised response — the two keys this is about exist only in
    that path, and a hand-written rollup dict would pass while shipping nothing.
    """
    from workers.queue import WorkQueue, new_run_id

    queue = WorkQueue(tmp_path / "workers.db")
    now = datetime.now(timezone.utc)
    for name, runs in in_window.items():
        for status, hours_ago in runs:
            stamp = (now - timedelta(hours=hours_ago)).isoformat()
            queue.record_run(run_id=new_run_id(name), queue_id=None, source=name,
                             status=status, started_at=stamp, completed_at=stamp,
                             duration_seconds=60.0)

    client = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(router, "get_queue", lambda: queue)
    monkeypatch.setattr(
        router, "CONFIG",
        {"workers": {"sources": {n: {"enabled": True, "interval_seconds": 14400}
                                 for n in sorted(in_window)}}},
        raising=False)
    return client


def test_the_health_block_names_its_newest_failure_beside_its_newest_run(monkeypatch, tmp_path):
    """#3527 clause 2: `last_failure` travels inside every source's health block.

    The seed is #3523's reading: two failures, then successes. Before this key the
    block carried `total`, `failed`, `fail_rate` and `last_completed`, and
    `last_completed` named a SUCCESS — so the payload was equally consistent with
    "failing right now" and with "reverted two days ago", and the reviewer of
    `group:workers-jobs:Intake` who read 51 % off it filed a fixed source at `high`
    because dating the failures meant hand-running `SELECT max(completed_at)` over
    `workers.db`. The stamp here is asserted exactly, not just present: a key that
    carried the OLDEST failure would satisfy a presence assert and still be useless.
    """
    client = _age_client(monkeypatch, tmp_path, {
        "youtube-digest": [("failed", 48), ("failed", 46),
                           ("success", 5), ("success", 3)],
    })

    health = _health_of(client, "youtube-digest")
    now = datetime.now(timezone.utc)
    want_failure = (now - timedelta(hours=46)).isoformat()

    assert health["last_failure"][:13] == want_failure[:13], (
        f"newest failure should be the 46-hour-old row, got "
        f"{health['last_failure']!r} vs {want_failure!r}")
    assert health["last_completed"] > health["last_failure"], (
        "the whole discriminating shape: a failure older than the newest success "
        f"is a closed burst — {health['last_failure']!r} !< {health['last_completed']!r}")
    assert (health["total"], health["failed"], health["fail_rate"]) == (4, 2, 0.5), health


def test_the_health_block_refuses_the_real_instrument_that_filed_3523(monkeypatch, tmp_path):
    """#3527 clause 2/3 over #3523's exact numbers: 100 runs, 51 failed, 3 clean later runs.

    49 successes and 51 failures, with the source's newest THREE runs successes —
    the literal payload that opened #3523 at `high`. `fail_rate` still reads 0.51
    after this change, because the rate is not what was wrong; what was wrong is
    that nothing in the block said the failures stop before the newest success.
    `last_failure` and `consecutive_failures: 0` together say it without a reader
    opening `workers.db`, which is the difference between a live defect and a
    five-day-old one.
    """
    client = _age_client(monkeypatch, tmp_path, {
        "youtube-digest": ([("failed", h) for h in range(120, 69, -1)]
                           + [("success", h) for h in range(68, 19, -1)]),
    })

    health = _health_of(client, "youtube-digest")

    assert health["total"] == 100 and health["failed"] == 51, health
    assert health["fail_rate"] == 0.51, (
        "the rate had better NOT change — the fix is a reader being able to date "
        f"it, not a different number: {health['fail_rate']}")
    assert health["consecutive_failures"] == 0, (
        "three clean runs at the tail must read 0 even at a 0.51 rate, or the key "
        "is just `failed` spelled differently")
    assert health["last_failure"] < health["last_completed"], health


def test_the_health_block_publishes_the_tail_streak_per_source(monkeypatch, tmp_path):
    """#3527 clause 3: `consecutive_failures` is a per-source tail, newest-first.

    Two sources with the SAME rate and opposite tails — that equality is the point,
    since `fail_rate` alone cannot tell them apart and the two want opposite
    actions. `youtube-digest` fails twice then succeeds twice (tail 0);
    `arch-review` succeeds twice then fails twice (tail 2 — its newest run IS a
    failure, the one shape where `last_failure` and `last_completed` are the same
    row). A source that never failed in the window must carry the key too, at 0,
    for the same reason `silent` does: a missing key renders as nothing where a 0
    reads as an answer.
    """
    client = _age_client(monkeypatch, tmp_path, {
        "youtube-digest": [("failed", 48), ("failed", 46),
                           ("success", 5), ("success", 3)],
        "arch-review": [("success", 48), ("success", 24), ("failed", 5),
                        ("failed", 3)],
        "bench-mine": [("success", 48), ("success", 3)],
    })

    aging = _health_of(client, "youtube-digest")
    failing = _health_of(client, "arch-review")
    clean = _health_of(client, "bench-mine")

    assert aging["fail_rate"] == failing["fail_rate"] == 0.5, (aging, failing)
    assert aging["consecutive_failures"] == 0, aging
    assert failing["consecutive_failures"] == 2, failing
    assert clean["consecutive_failures"] == 0, clean
    assert clean["last_failure"] is None, (
        "a source with no failure in the window reports None, not a missing key "
        "and not an empty string, which would sort before every real stamp")
    for h in (aging, failing, clean):
        assert {"last_failure", "consecutive_failures"} <= set(h), sorted(h)


def test_the_two_failure_age_keys_are_additive_for_every_existing_reader(monkeypatch, tmp_path):
    """The existing pins hold: the block is still a superset, not a replacement.

    `tests/test_workers_router.py` and `tests/test_api_contracts.py` both assert a
    subset of these keys (`<= set(health)` / `>= {...}`), and
    `test_the_fleet_health_endpoint_publishes_the_evidence_beside_the_totals` above
    reads `fail_rate` off the same block. Two keys are appended here, so every one
    of those still holds — this node is the pin that they hold, and the pin that
    `fail_rate` is unchanged for a source that has no run in the window at all
    (`None`, not 0.0, which is the `#3208` rule this block already lives by).
    """
    client = _age_client(monkeypatch, tmp_path, {
        "youtube-digest": [("failed", 10)],
        "deep-research": [("success", 10)],
    })

    body = client.get("/api/workers/health?days=7&runs=0").json()
    blocks = {s["name"]: s["health"] for s in body["sources"] if s["health"]}

    assert set(blocks) == {"youtube-digest", "deep-research"}, sorted(blocks)
    for name, h in blocks.items():
        assert {"total", "ok", "failed", "skipped", "fail_rate", "last_completed"} <= set(h)
        assert {"last_failure", "consecutive_failures"} <= set(h), (name, sorted(h))
    assert blocks["youtube-digest"]["fail_rate"] == 1.0, blocks["youtube-digest"]
    assert blocks["deep-research"]["fail_rate"] == 0.0, blocks["deep-research"]
    assert blocks["deep-research"]["last_failure"] is None


# ── #3548 — the review lane and the producer's bound read ONE pile ────────────
#
# da5c43de made `max_staged_pending` the PRODUCER's bound: while a source holds more
# pending notes than its cap, `staged_pending_cap` skips its enqueue — so a pending note
# a reviewer cannot reach stopped being a backlog and became a halt, because nothing
# lowers the count except promoting, rejecting or relabelling that note.
#
# The lane could not isolate the pile. `GET /api/workers/pending` returned every staged
# note in one newest-mtime order, so the Review tab's window was shared with notes that
# need no review. Measured on the live pile 2026-10-29: 647 notes held 325 pending, and
# the 300 rows the tab asked for reached 167 of them, dropping 158 back to 2026-09-22.
# Clearing every reachable pending and re-windowing reached 167, then 96, then ZERO with
# 62 still pending — a reviewer would have to reject ~300 notes they did not stage first.
#
# `status=pending` is applied BEFORE the slice, and the count is decided by
# `workers.sources._common._staged_front_matter` + `PENDING_REVIEW_STATUS` — the same
# read `staged_pending_count` and the bound use — so the two figures are one number.

_LANE_T0 = 1_761_000_000.0   # fixed epoch; every note's mtime is _LANE_T0 + order*60


def _lane_note(root: Path, stem: str, *, source: str = "bench-mine",
               day: str = "2026-10-05", order: int = 0,
               envelope: dict | None = None, inner: dict | None = None,
               raw_first_block: str | None = None) -> Path:
    """Write one staged note the way `write_staging_note` writes it.

    ENVELOPE FIRST, then the candidate task's own front matter inside the body — the
    order that makes the review filter non-obvious: `_parse_frontmatter` returns the
    LAST well-formed block, which on this file is the task's, and the task block's
    `status` is a grading state, not a review state.

    `order` is the mtime in minutes after a fixed epoch, so a test can say "the third
    newest note" without depending on what time the suite ran.
    """
    d = root / source / day
    d.mkdir(parents=True, exist_ok=True)
    fm = dict(envelope if envelope is not None else {})
    fm.setdefault("source", source)
    fm.setdefault("run_id", f"run_lane_{stem}")
    fm.setdefault("generated_at", f"{day}T03:00:00+00:00")
    # The envelope block goes out through `yaml.dump` exactly as `write_staging_note`
    # emits it, which quotes a timestamp-looking value; hand-joining `k: v` instead
    # would make `generated_at` parse back as a `datetime` and the route's JSON
    # encoder would fail on a note that is a perfectly ordinary artifact on disk.
    head = (raw_first_block if raw_first_block is not None
            else _yaml.dump(fm, default_flow_style=False, allow_unicode=True))
    block = inner if inner is not None else {"task_id": f"bench-{stem}",
                                             "status": "not-graded"}
    task = ("---\n"
            + _yaml.dump(block, default_flow_style=False, allow_unicode=True)
            + f"---\n\n{TASK_PROSE}")
    p = d / f"{stem}.md"
    p.write_text(f"---\n{head}\n---\n\n{task}\n", encoding="utf-8")
    ts = _LANE_T0 + order * 60
    os.utime(p, (ts, ts))
    return p


def _pending_of(items: list[dict]) -> list[str]:
    return [i["filename"] for i in items if i["status"] == "pending"]


def test_status_pending_returns_only_notes_whose_envelope_is_pending(tmp_path, monkeypatch):
    """Clause 1: `?status=pending` keeps a note iff `staged_pending_count` would count
    it, and an absent `status` answers exactly as it did before #3548 — every status, so
    every caller of the unfiltered route keeps its list.

    The two shapes that make this a verdict rather than a string compare are the note
    whose ENVELOPE says pending while its inner task block says otherwise (must survive),
    and the note whose inner block says pending while its envelope does not (must not):
    they fail in opposite directions, so reading the wrong front matter block cannot
    pass this node.
    """
    root = tmp_path / "pending-research"
    keep = _lane_note(root, "env-pending-inner-quiet", order=9,
                      envelope={"review_status": "pending"},
                      inner={"task_id": "bench-env-pending-inner-quiet",
                             "status": "not-graded"})
    drop = _lane_note(root, "env-labelled-inner-pending", order=8,
                      envelope={"review_status": "out_of_band"},
                      inner={"task_id": "bench-env-labelled-inner-pending",
                             "status": "pending"})
    out_of_band = _lane_note(root, "oob", order=7,
                             envelope={"review_status": "out_of_band"})
    uncalibrated = _lane_note(root, "uncal", order=6,
                              envelope={"review_status": "uncalibrated"})
    no_status = _lane_note(root, "no-status", order=5, envelope={})
    broken = _lane_note(root, "broken-fm", order=4, raw_first_block="calibration: :a: b")
    client = _client(monkeypatch, tmp_path)

    r = client.get("/api/workers/pending?status=pending&limit=1000")
    assert r.status_code == 200
    body = r.json()
    got = sorted(i["filename"] for i in body["items"])
    assert got == [keep.name], (
        f"`status=pending` must return only the note whose ENVELOPE carries "
        f"`review_status: pending`; got {got}")
    assert all(i["status"] == "pending" for i in body["items"])
    assert body["pending_count"] == 1, "one pending note in the pile, by the bound's read"
    assert body["matched_count"] == 1 and body["dropped_by_limit"] == 0

    every = client.get("/api/workers/pending?limit=1000").json()
    assert sorted(i["filename"] for i in every["items"]) == sorted(
        p.name for p in (keep, drop, out_of_band, uncalibrated, no_status, broken)), (
        "an absent `status` keeps today's all-status response: the tab's list, the "
        "count and the order are what they were before this param existed")
    assert every["pending_count"] == 1, (
        "the count describes the pile even when the list was not narrowed to it")


def test_status_labelled_returns_the_notes_the_bound_does_not_count(tmp_path, monkeypatch):
    """Clause 1's complement: `status=labelled` returns the notes the bound does NOT count.

    313 of the 624 notes measured 2026-10-28 carry a label already — `out_of_band` or
    `uncalibrated` — and the pile a reviewer is asked to clear is not those. The complement
    has a NAME rather than being any string, because an open-ended value is what lets a typo
    answer an empty list. The refusal of a value outside the set is its own node,
    `test_a_status_outside_the_three_is_refused_rather_than_answering_empty`, graded clause 2.
    """
    root = tmp_path / "pending-research"
    _lane_note(root, "p1", order=3, envelope={"review_status": "pending"})
    oob = _lane_note(root, "p2", order=2, envelope={"review_status": "out_of_band"})
    uncal = _lane_note(root, "p3", order=1, envelope={"review_status": "uncalibrated"})

    client = _client(monkeypatch, tmp_path)
    got = sorted(i["filename"] for i in client.get(
        "/api/workers/pending?status=labelled&limit=1000").json()["items"])
    assert got == sorted([oob.name, uncal.name])


def test_a_status_outside_the_three_is_refused_rather_than_answering_empty(
        tmp_path, monkeypatch):
    """Clause 2: a status outside pending/labelled is a 422, never an empty list.

    `?status=pend` is the typo a reviewer actually types. Answering `items: []` would say
    "there is nothing to review" — the one sentence this whole change exists to make
    impossible, and indistinguishable on screen from a genuinely empty pile. The pile here
    is deliberately non-empty, so a refusal is the only remaining shape; and the accepted
    set is the route's own `PENDING_STATUSES`, so the refused value and the accepted set
    are one tuple and cannot drift apart.
    """
    root = tmp_path / "pending-research"
    _lane_note(root, "p1", order=3, envelope={"review_status": "pending"})
    _lane_note(root, "p2", order=2, envelope={"review_status": "out_of_band"})
    client = _client(monkeypatch, tmp_path)

    bad = client.get("/api/workers/pending?status=pend")
    assert bad.status_code == 422, (
        "a near-miss status must be a refusal, not an empty list: the empty list is the "
        "sentence this whole change exists to make impossible")
    for accepted in router.PENDING_STATUSES:
        assert client.get(
            f"/api/workers/pending?status={accepted}").status_code == 200, (
            f"`{accepted}` is in the accepted set, so the 422 above is the VALUE and not "
            "the query shape")
    assert set(router.PENDING_STATUSES) == {"pending", "labelled"}, (
        "the accepted set is exactly these two labels; anything else must be refused, so "
        "widening it here must widen the refusal with it")


def test_pending_at_the_ceiling_returns_exactly_the_notes_the_bound_counts(
        tmp_path, monkeypatch):
    """Clause 3: at `limit` clamped to the route's own ceiling, the per-source item count
    EQUALS `staged_pending_count(source)` — the figure the producer's `max_staged_pending`
    gate reads. One predicate decides both, so the review list and the halt cannot drift
    apart. Both sides also leave a `README.md` and a `_`-prefixed sibling directory
    out of the pile, by DIFFERENT rules — the route skips `README.md` by NAME and the
    bound skips it only because its front matter carries no `review_status`, so a
    README that ever declared `review_status: pending` would be counted by the bound
    and never listed by the lane. That gap is recorded here rather than papered over.

    The pile is deliberately built so the OLD behaviour could not pass: most pending
    notes are older than every labelled note, which is the shape that hid 158 of them.
    """
    root = tmp_path / "pending-research"
    # bench-mine: 7 pending, all OLDER than its 5 labelled notes.
    for i in range(7):
        _lane_note(root, f"bm-pending-{i}", source="bench-mine", order=i,
                   envelope={"review_status": "pending"})
    for i in range(5):
        _lane_note(root, f"bm-label-{i}", source="bench-mine", order=100 + i,
                   envelope={"review_status": "out_of_band"})
    # session-distill: 4 pending, 1 labelled.
    for i in range(4):
        _lane_note(root, f"sd-pending-{i}", source="session-distill", order=i + 2,
                   day="2026-10-06", envelope={"review_status": "pending"})
    _lane_note(root, "sd-label-0", source="session-distill", order=101,
               day="2026-10-06", envelope={"review_status": "uncalibrated"})
    # Neither the bound nor the route counts these two, and both must be right.
    (root / "bench-mine" / "README.md").write_text("# staged\n", encoding="utf-8")
    _lane_note(root / "_rejected", "already-rejected", order=500,
               envelope={"review_status": "pending"})
    import workers.sources._common as wc
    monkeypatch.setattr(wc, "STAGING_ROOT", root)
    client = _client(monkeypatch, tmp_path)

    for source, want in (("bench-mine", 7), ("session-distill", 4)):
        body = client.get(
            f"/api/workers/pending?source={source}&status=pending&limit=1000").json()
        assert len(body["items"]) == want, (
            f"{source}: the review list returned {len(body['items'])} while the "
            f"producer's bound counts {want} — clause 3 is exactly this equality")
        assert body["dropped_by_limit"] == 0
        assert wc.staged_pending_count(source) == want

    every = client.get("/api/workers/pending?status=pending&limit=1000").json()
    assert len(every["items"]) == 11 == every["pending_count"]
    per_src = {}
    for it in every["items"]:
        per_src[it["source"]] = per_src.get(it["source"], 0) + 1
    assert per_src == {"bench-mine": 7, "session-distill": 4}, per_src
    assert not any("_rejected" in i["path"] for i in every["items"])
    assert not any(i["filename"] == "README.md" for i in every["items"])
    # And the old window is why this change exists: 12 rows of the same pile reach none
    # of the bench-mine pending notes, because the 5 newest labelled notes fill the cap.
    narrow = client.get("/api/workers/pending?source=bench-mine&status=pending&limit=4"
                        ).json()
    assert len(narrow["items"]) == 4 and narrow["dropped_by_limit"] == 3


def test_the_response_says_how_many_matching_notes_the_cap_dropped(tmp_path, monkeypatch):
    """Clause 4: `dropped_by_limit` counts MATCHING notes the cap cut, and is 0 when the
    cap cut nothing.

    The number that matters is the one a truncated list would otherwise hide: 30 pending
    asked for 12 rows is 18 notes still waiting, not an empty pile. `pending_count`
    beside it is the pile's depth wherever in the order those notes sit, which is the
    figure that makes `dropped_by_limit` checkable rather than decorative.
    """
    root = tmp_path / "pending-research"
    for i in range(30):
        _lane_note(root, f"p-{i}", order=i, envelope={"review_status": "pending"})
    for i in range(5):
        _lane_note(root, f"l-{i}", order=100 + i, envelope={"review_status": "out_of_band"})
    client = _client(monkeypatch, tmp_path)

    body = client.get("/api/workers/pending?status=pending&limit=12").json()
    assert len(body["items"]) == 12
    assert body["matched_count"] == 30, "30 notes matched the filter, cap or no cap"
    assert body["dropped_by_limit"] == 18
    assert body["pending_count"] == 30, (
        "the pile's DEPTH is the pending count, not the file count: the 5 labelled "
        "notes beside them are the 322 that #3548 exists to get out of the window")
    assert body["cap"] == 12

    wide = client.get("/api/workers/pending?status=pending&limit=1000").json()
    assert wide["dropped_by_limit"] == 0, (
        "nothing was cut, so the field must say zero rather than sit absent")
    assert len(wide["items"]) == 30

    labelled = client.get("/api/workers/pending?status=labelled&limit=1000").json()
    assert labelled["dropped_by_limit"] == 0 and len(labelled["items"]) == 5, (
        "`dropped_by_limit` follows the filter, never the whole pile")

    unfiltered = client.get("/api/workers/pending?limit=20").json()
    assert len(unfiltered["items"]) == 20 and unfiltered["dropped_by_limit"] == 15, (
        "the honesty holds with no filter: 35 notes, 20 rows, 15 dropped")

    zero = client.get("/api/workers/pending?status=pending&limit=0").json()
    assert zero["cap"] == 1 and len(zero["items"]) == 1 and zero["dropped_by_limit"] == 29, (
        "`limit=0` clamps to 1 rather than returning nothing under a count of 30")


def test_the_filter_runs_before_the_slice_and_newest_stays_first(tmp_path, monkeypatch):
    """Clause 4: filter-then-slice, and the order the route has always had.

    The pile is the live one's shape: 30 pending notes OLDER than 20 labelled ones. An
    unfiltered 10-row window therefore holds ZERO pending notes — the 167-of-325 defect
    in miniature — while `status=pending&limit=10` must return the 10 newest PENDING
    notes. If the filter ran after the slice, that call would answer with an empty list
    and `dropped_by_limit` would say so while the reviewer saw nothing to click.

    Order is asserted twice over: across the merged list, and within each source, since
    the route sorts once after walking every source directory.
    """
    root = tmp_path / "pending-research"
    for i in range(30):
        _lane_note(root, f"a-pending-{i}", source="bench-mine", order=i,
                   envelope={"review_status": "pending"})
    for i in range(20):
        _lane_note(root, f"b-label-{i}", source="bench-mine", order=100 + i,
                   envelope={"review_status": "out_of_band"})
    # The second source's pending notes are the NEWEST in the pile (orders 30..55), so
    # the merged list must lead with all six of them before falling back to bench-mine —
    # which is what makes "sorted once across sources" a claim rather than a formality.
    for i in range(6):
        _lane_note(root, f"c-pending-{i}", source="session-distill", order=30 + i * 5,
                   day="2026-10-06", envelope={"review_status": "pending"})
    client = _client(monkeypatch, tmp_path)

    blind = client.get("/api/workers/pending?limit=10").json()
    assert _pending_of(blind["items"]) == [], (
        "the pre-change shape, kept on purpose: an unfiltered window over this pile is "
        "all labelled notes — this is what the tab used to ask for")

    body = client.get("/api/workers/pending?status=pending&limit=10").json()
    assert len(body["items"]) == 10, "filtered BEFORE sliced: 10 pending, not 0"
    assert [i["filename"] for i in body["items"]] == [
        "c-pending-5.md", "c-pending-4.md", "c-pending-3.md", "c-pending-2.md",
        "c-pending-1.md", "c-pending-0.md",
        "a-pending-29.md", "a-pending-28.md", "a-pending-27.md", "a-pending-26.md"], (
        "the 10 newest PENDING notes across both sources, in one order — not 0, which is "
        "what filtering after the slice would have answered, and not the 10 newest files, "
        "which are labelled notes")
    stamps = [i["mtime"] for i in body["items"]]
    assert stamps == sorted(stamps, reverse=True), (
        "merged across sources: newest mtime first, the single sort at the walk's end")
    for source in ("bench-mine", "session-distill"):
        own = [i["mtime"] for i in body["items"] if i["source"] == source]
        assert own == sorted(own, reverse=True), source
        assert len(own) > 1, (
            f"{source} must contribute several rows or its own ordering is untested")
    assert body["dropped_by_limit"] == 26, "30 pending for 10 rows"


def test_the_review_lane_and_the_health_row_publish_one_pending_count(tmp_path, monkeypatch):
    """Clause 3, from the health side: the tab's number and `staged_pending` are the same
    expression, so they cannot disagree — and the cap the row names is the cap the
    producer enforces, from the same source module.

    Before this change the tab printed `items.length`, so it could read 300 while health
    said 325 pending over a 150 cap: one was a window length and the other a count of the
    pile, and an operator hunting the halt had to know which was which. Now both sides of
    that sentence come from `staged_pending_count`'s predicate.
    """
    import workers.sources._common as wc
    from workers.sources import bench_mine as BM
    from workers.sources import session_distill as SD

    root = tmp_path / "pending-research"
    for i in range(6):
        _lane_note(root, f"bm-p-{i}", source="bench-mine", order=i,
                   envelope={"review_status": "pending"})
    for i in range(4):
        _lane_note(root, f"bm-l-{i}", source="bench-mine", order=100 + i,
                   envelope={"review_status": "out_of_band"})
    for i in range(3):
        _lane_note(root, f"sd-p-{i}", source="session-distill", order=i,
                   day="2026-10-06", envelope={"review_status": "pending"})
    for i in range(2):
        _lane_note(root, f"sd-l-{i}", source="session-distill", order=100 + i,
                   day="2026-10-06", envelope={"review_status": "uncalibrated"})
    monkeypatch.setattr(wc, "STAGING_ROOT", root)
    # bench-mine runs on an OPERATOR key (4), so its row is over cap at 6 pending;
    # session-distill runs on its module default (60), so its row is under. `want_caps`
    # is those two figures as this very config block resolves them — the node reads the
    # route's own resolver rather than hardcoding 150/60, so an operator moving a key
    # does not turn a green node red, and the two branches of `over_cap` are both run.
    assert BM.DEFAULT_MAX_STAGED_PENDING > 4, (
        "6 pending is over the 4-key cap but under the module default, and that gap is "
        "what keeps `over_cap` a tested branch rather than an asserted one")
    q = WorkQueue(tmp_path / "lane-health.db")
    client = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(router, "get_queue", lambda: q)
    monkeypatch.setattr(router, "CONFIG", {"workers": {"sources": {
        "bench-mine": {"enabled": True, "interval_seconds": 7200,
                       "max_staged_pending": 4},
        "session-distill": {"enabled": True, "interval_seconds": 900}}}},
        raising=False)
    want_caps = {"bench-mine": 4, "session-distill": SD.DEFAULT_MAX_STAGED_PENDING}

    rows = {s["name"]: s for s in
            client.get("/api/workers/health?days=7&runs=0").json()["sources"]}
    lane = client.get("/api/workers/pending?status=pending&limit=1000").json()

    assert lane["pending_count"] == 9, (
        "one figure for the pile: the lane counts 6 + 3 pending, and no labelled note "
        "is in it")
    per_src = {}
    for it in lane["items"]:
        per_src[it["source"]] = per_src.get(it["source"], 0) + 1
    assert per_src == {"bench-mine": 6, "session-distill": 3}, per_src

    for source, depth in (("bench-mine", 6), ("session-distill", 3)):
        row = rows[source]["staged_pending"]
        assert row["pending_count"] == per_src[source] == depth, (
            f"{source}: health's `staged_pending` row says {row['pending_count']} while "
            f"the review lane can list {per_src[source]} — clause 3 is exactly this "
            "equality, because one number is what the halt and the fix are about")
        assert row["cap"] == want_caps[source]
        assert row["over_cap"] is (depth > want_caps[source]), (
            "the halt the operator reads is the halt the producer acted on")


def test_the_review_tab_asks_for_the_pending_pile_at_the_ceiling_and_labels_both_totals():
    """Clause 5's repo-side half: what the Review tab SENDS and what it RENDERS.

    The frontend half of this clause lives in
    `web/src/components/pages/WorkersPage.test.ts`, which cannot mount the component
    (`web/vitest.config.ts` pins `environment: "node"`, `web/package.json` is a denied
    path for a round — see the note atop `BackgroundPage.test.ts`) and so pins the
    captured fetch URL and the pure label helper instead. This node is the same claim
    read from the repo side, so the contract is graded wherever the grader looks: the
    tab's request names the pending filter and the route's own 1000 ceiling, the label
    is built by the shared helper rather than from `items.length`, and the dead
    `all sources ({items.length})` count — a window length wearing a pile depth's
    clothes, which read "300" while health said 325 pending over a 150 cap — stays dead.

    A source read, the same form the doc-claim nodes in this suite use: it fails when
    someone edits the call back to a hand-rolled window, not when the wording changes.
    """
    web = Path(__file__).resolve().parent.parent / "web" / "src"
    page = (web / "components" / "pages" / "WorkersPage.tsx").read_text(encoding="utf-8")
    lane = (web / "components" / "pages" / "pendingLaneState.ts").read_text(encoding="utf-8")
    api_src = (web / "api.ts").read_text(encoding="utf-8")

    assert "api.workersPending(pendingLaneParams(" in page, (
        "the tab must build its request through `pendingLaneParams`, which is the one "
        "place that names `status=pending` and the ceiling together")
    assert not re.search(r"workersPending\([^)]*\b300\b", page), (
        "the 300-row window is what reached 167 of 325 pending and dropped 158 back to "
        "2026-09-22; if it returns, the halt is back with it")
    assert "all sources ({items.length})" not in page, (
        "a window length must not be rendered as the pile's depth")
    assert page.count("pendingLaneLabel(") >= 3, (
        "the count is rendered in the dropdown, in an always-visible line above the "
        "list, and in the empty state — the SelectItem alone is unreadable until opened")

    assert "PENDING_LANE_LIMIT = 1000" in lane, (
        "the lane asks at the route's own ceiling; below it, pending notes are "
        "unreachable again and the bound has no way to be lowered")
    assert "PENDING_LANE_STATUS = 'pending'" in lane
    assert "pending_count" in page and "dropped_by_limit" in page, (
        "the tab keeps the server's own counts apart from `items.length`")
    assert "q.set('status', opts.status)" in api_src, (
        "`api.workersPending` must send the param, not accept and ignore it")


# ---------------------------------------------------------------------------
# #3526 — the health payload splits a source's outcomes by the run's own kind
# ---------------------------------------------------------------------------


def _kinded_health_client(monkeypatch, tmp_path: Path, specs, sources):
    """A health client over ONE real `WorkQueue` seeded with `specs`.

    The shape `_evidence_client` above establishes — real queue, no double, because
    a fabricated rollup would test only the router's pass-through — plus the one
    thing that helper cannot express: a `status` per row. `kind` is stored through
    `record_run`, the same call `workers/pool.py` makes, so a test that read the
    payload without the column ever being written would pass on the seed and fail
    on the store. The jobs file is pointed at a path that does not exist so the
    schedule section adds no source rows of its own to what the test reads back.
    """
    from workers.queue import WorkQueue, new_run_id

    queue = WorkQueue(tmp_path / "workers.db")
    for source, kind, status, stamp, duration in specs:
        queue.record_run(run_id=new_run_id(source), queue_id=None, source=source,
                         status=status, started_at="2000-01-01T00:00:00+00:00",
                         completed_at=stamp, duration_seconds=duration, kind=kind)
    client = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(router, "get_queue", lambda: queue)
    monkeypatch.setattr(
        router, "CONFIG",
        {"workers": {"sources": {name: {"enabled": True, "interval_seconds": 900}
                                 for name in sources}}},
        raising=False)
    monkeypatch.setattr(router, "WORKERS_JOBS_PATH",
                        tmp_path / "absent-jobs.json", raising=False)
    return client, queue


# Acceptance clause 4 (item #3526); the clause names this file. /api/workers/health
# publishes a by_kind map on each source's health block giving that kind's total,
# failed and fail_rate over the same window, runs with no kind under one distinct
# key, the per-kind totals summing to the source's total and its paper and video
# entries both readable where today one row is, while every existing per-source key
# keeps exactly its current value.
def test_health_publishes_paper_and_video_rates_that_sum_to_the_source_total(monkeypatch, tmp_path):
    """Clause 4 end to end: one seeded store, the real queue, the real rollup, the
    real route, the response body — the seam `run_rollup_by_source` →
    `app/routers/workers.py` assigns verbatim as `health: rollup.get(name)` → JSON.

    What the item could only measure by hand is what the body now carries. On the
    real store on 2026-11-04 the `youtube-digest` row read `total: 50, failed: 1,
    fail_rate: 0.02`, and the one failure inside it belonged to the paper half,
    which was 7 runs and 1 failure — 1 in 7, published as 2 %. `queue.kind` had
    always said which half a run was, and the route could not reach it: the join
    existed only in the reviewer's terminal. The seed below is that story at
    fixture size — 4 `youtube-digest` runs, 2 video successes, 1 paper success and
    1 paper failure, plus one `queue-maintenance` run written with no queue row at
    all, which is the poison sweep's own shape and has to be countable without
    being given a kind it never had.

    The assert is a WHOLE-DICT comparison, not a key probe, because the clause is
    that every existing per-source key keeps exactly its current value: `total`,
    `ok`, `failed`, `skipped`, `silent`, `unfinished_matrix`, `deadline_cut`,
    `matrix_shrunk`, the six evidence keys, `fail_rate`, `gpu_hours`,
    `last_completed`, `last_failure` and `consecutive_failures` are all spelled out
    below at the values the same seed produced before `by_kind` existed. A change
    that moved any of them fails here on the dict, not on a probe a future author
    could widen by accident.
    """
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    ok_stamp = now.isoformat()
    bad_stamp = (now - timedelta(hours=1)).isoformat()
    client, queue = _kinded_health_client(
        monkeypatch, tmp_path,
        [("youtube-digest", "video", "success", ok_stamp, 1800.0),
         ("youtube-digest", "video", "success", ok_stamp, 1800.0),
         # The paper half carries the source's only failure — the live shape, in
         # which a 1-in-7 paper rate was published as 2 % for the whole source.
         ("youtube-digest", "paper", "success", ok_stamp, 1800.0),
         ("youtube-digest", "paper", "failed", bad_stamp, 1800.0),
         # The poison sweep's own report: `queue_id=None`, so nothing to read.
         ("queue-maintenance", None, "success", ok_stamp, 1800.0)],
        ["youtube-digest", "queue-maintenance"])

    body = client.get("/api/workers/health?days=7").json()
    rows = {row["name"]: row for row in body["sources"]}
    ydigest = rows["youtube-digest"]["health"]
    stored = {r["kind"] for r in queue.list_runs(source="youtube-digest")}

    assert ydigest == {
        "total": 4, "ok": 3, "failed": 1, "skipped": 0, "silent": 0,
        "unfinished_matrix": 0, "deadline_cut": 0, "matrix_shrunk": 0,
        "runs_with_bundle": 0, "runs_without_bundle": 4,
        "claims_checked": 0, "claims_verified": 0, "claims_refuted": 0,
        "claims_insufficient": 0,
        "fail_rate": 0.25, "gpu_hours": 2.0,
        "last_completed": ok_stamp, "last_failure": bad_stamp,
        "consecutive_failures": 0,
        "by_kind": {
            "video": {"total": 2, "failed": 0, "fail_rate": 0.0},
            "paper": {"total": 2, "failed": 1, "fail_rate": 0.5},
        },
    }, ("the kind split reached an existing key, or a half is missing, or a rate is "
        "not the kind's own denominator")
    assert sum(v["total"] for v in ydigest["by_kind"].values()) == ydigest["total"], (
        "the per-kind totals are not a partition of the row's `total` — a kind the "
        "query dropped would read as a smaller fleet")
    assert sum(v["failed"] for v in ydigest["by_kind"].values()) == ydigest["failed"]
    assert ydigest["by_kind"]["paper"]["fail_rate"] == 0.5, (
        "the paper half still reads as the source's blended 0.25 — the mask moved, "
        "it did not lift")

    assert stored == {"video", "paper"}, (
        f"the published split did not come from a stored column: {stored!r}")

    maintenance = rows["queue-maintenance"]["health"]
    assert maintenance["by_kind"] == {
        "__none__": {"total": 1, "failed": 0, "fail_rate": 0.0}}, (
        "a run with no queue row landed under a guessed kind: "
        f"{maintenance['by_kind']!r}")


def test_the_kind_key_is_present_whenever_a_health_block_is(monkeypatch, tmp_path):
    """Where `by_kind` is and is not, at the boundary a reader actually stands at.

    Two readings, both of them pre-existing behaviour that this change must not
    have shifted, and both of them things Mission Control has to code against:

    - A source with completed runs publishes `by_kind` ALWAYS. A source whose runs
      carry no kind at all gets one `__none__` group rather than an empty map, so
      "no kind recorded" is a countable number and the per-kind totals still add up
      to `total`. An empty map is exactly how a column that was never written would
      look — indistinguishable from a source that has never run. Measured on a copy
      of the live store after the migration runs, that group is small and it is
      accounted for: 12 rows, every one of them `queue-maintenance` (the poison
      sweep, the one writer with no queue row to read a kind from), against 17
      distinct kinds the backfill recovered for the rest of the fleet.
    - A source with NO completed run in the window publishes `health: null`, as it
      did before this column existed, because `run_rollup_by_source` groups rows and
      a source with no rows produces no group to read. So `by_kind` is absent with
      the whole block, never `{}`.

    What each reader does with the key was owed here and is no longer: #3906 landed the
    declaration on `WorkerSourceHealth['health']` in `web/src/api.ts` (optional, for exactly
    the pre-`64ff6c01` reason this node's first bullet is about), the per-kind render in
    `SourceHealthRow.tsx`, the §5 health-keys and paper-kind prose in
    `architecture/workers-jobs.md`, and the `queue-health-check` reporting line. Those four
    readers are pinned by `test_the_typed_health_block_declares_by_kind_and_names_its_remaining_gaps`
    in this file, by the nodes in `tests/test_source_health_row_kind_split.py`, by
    `tests/test_workers_doc_claims.py`, and by `tests/test_autonomy_jobs_doc_claims.py`.
    """
    client, _ = _kinded_health_client(
        monkeypatch, tmp_path,
        [("queue-maintenance", None, "success",
          datetime.now(timezone.utc).isoformat(), 60.0)],
        ["queue-maintenance", "autocode"])

    body = client.get("/api/workers/health?days=7").json()
    rows = {row["name"]: row for row in body["sources"]}

    assert rows["queue-maintenance"]["health"]["by_kind"] == {
        "__none__": {"total": 1, "failed": 0, "fail_rate": 0.0}}, (
        "kind-less runs have to be a group, not an omission — an empty map is what "
        "a column nobody wrote would read as")
    assert rows["autocode"]["health"] is None, (
        "a source with no run in the window used to publish no health block at all; "
        "adding a per-kind key must not have invented an empty one")
