"""#5037: skill_lint's use-based staleness bucket (report-only).

`check_stale` reads mtime and returns early on `status: active`, so STALE reads 0.
USE_STALE ages a skill by its last load or read in the telemetry store, with a
grace period from its first commit and autonomy-referenced skills pinned.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import subprocess
from pathlib import Path

from app.skill_telemetry import skill_last_activity

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("skill_lint", ROOT / "scripts" / "skill_lint.py")
assert _SPEC and _SPEC.loader
sl = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sl)

NOW = dt.datetime.now(dt.timezone.utc)


def _ts(days_ago: float) -> str:
    return (NOW - dt.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _write_events(root: Path, session: str, rows: list[dict]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with (root / f"{session}.events.jsonl").open("a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _offer(skill, days_ago, landed):
    return {"ts": _ts(days_ago), "event": "prefetch.skill_match",
            "data": {"skill": skill, "score": 5.0, "landed": landed}}


def _embed(skill, days_ago):
    return {"ts": _ts(days_ago), "event": "skill.embedded",
            "data": {"route": "autonomy_task", "skill": skill, "embedded_chars": 10}}


def _read(skill, days_ago):
    return {"ts": _ts(days_ago), "event": "brain1.tool_call_proposed",
            "data": {"name": "skills_read", "args": json.dumps({"name": skill})}}


def test_last_activity_reads_offers_loads_embeds_and_reads(tmp_path):
    ev = tmp_path / "events"
    _write_events(ev, "s1", [
        _offer("loaded", 3, True), _offer("loaded", 1, True),
        _offer("offered-only", 2, False),
        _embed("embedded", 4),
        _read("pulled", 5),
        _offer("too-old", 45, True),
        {"ts": _ts(1), "event": "something.else", "data": {"skill": "noise"}},
    ])
    res = skill_last_activity(ev, 30)
    skills = res["skills"]
    assert set(skills) == {"loaded", "offered-only", "embedded", "pulled"}
    assert skills["loaded"]["last_loaded"] == skills["loaded"]["last_offer"]
    assert skills["loaded"]["last_loaded"].startswith(_ts(1)[:10])
    assert skills["offered-only"]["last_loaded"] is None
    assert skills["offered-only"]["last_offer"] is not None
    assert skills["embedded"]["last_loaded"] is not None
    assert skills["embedded"]["last_offer"] is None
    assert skills["pulled"]["last_read"] is not None
    assert res["events"] == 5 and res["no_telemetry"] is False
    assert res["first_event"].startswith(_ts(5)[:10])


def test_bucket_orders_evidence_used_then_pinned_then_grace_then_stale():
    activity = {"no_telemetry": False, "first_event": (NOW - dt.timedelta(days=30)).isoformat(),
                "since": None,
                "skills": {"used": {"last_loaded": NOW.isoformat(), "last_offer": None,
                                    "last_read": None},
                           "offered": {"last_loaded": None, "last_read": None,
                                       "last_offer": NOW.isoformat()}}}
    old = NOW - dt.timedelta(days=200)
    names = [(n, f"/s/{n}/SKILL.md") for n in
             ("used", "offered", "pinned", "young", "undated", "old")]
    created = {f"/s/{n}/SKILL.md": old for n in ("used", "offered", "pinned", "old")}
    created["/s/young/SKILL.md"] = NOW - dt.timedelta(days=3)
    b = sl.use_stale_bucket(names, activity, created=created,
                            pinned={"pinned": ["83-x.md"], "used": ["1-y.md"]}, now=NOW)
    assert b["measurable"] is True
    assert b["counts"] == {"used": 1, "pinned": 1, "grace": 2, "stale": 2, "unmeasured": 0}
    assert [r["name"] for r in b["stale"]] == ["offered", "old"]
    assert {r["name"] for r in b["grace"]} == {"young", "undated"}
    assert b["pinned"][0]["pinned_by"] == ["83-x.md"]


def test_a_shallow_or_empty_window_calls_nothing_stale():
    old = NOW - dt.timedelta(days=200)
    names = [("a", "/s/a/SKILL.md")]
    for activity in ({"no_telemetry": True, "first_event": None, "skills": {}},
                     {"no_telemetry": False, "skills": {},
                      "first_event": (NOW - dt.timedelta(days=5)).isoformat()}):
        b = sl.use_stale_bucket(names, activity, created={"/s/a/SKILL.md": old},
                                pinned={}, now=NOW)
        assert b["measurable"] is False
        assert b["counts"]["stale"] == 0 and b["counts"]["unmeasured"] == 1


def test_pinning_reads_task_files_only(tmp_path):
    (tmp_path / "83-nightly.md").write_text("skill_name: alpha\nalso uses `beta` here\n")
    (tmp_path / "skill-lint-report.md").write_text("gamma alpha beta delta\n")
    (tmp_path / "84-other.md").write_text("alpha-two is not alpha\n")
    got = sl.autonomy_referenced_skills(["alpha", "beta", "gamma", "alph"], tmp_path)
    assert got == {"alpha": ["83-nightly.md", "84-other.md"], "beta": ["83-nightly.md"]}


def test_first_commit_dates_come_from_the_skills_repo(tmp_path):
    root = tmp_path / "skills"
    (root / "one").mkdir(parents=True)
    f = root / "one" / "SKILL.md"
    f.write_text("v1\n")
    env = {"GIT_AUTHOR_DATE": "2026-01-02T03:04:05+00:00",
           "GIT_COMMITTER_DATE": "2026-01-02T03:04:05+00:00",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(tmp_path),
           "PATH": "/usr/bin:/bin"}
    git = ["git", "-C", str(root)]
    subprocess.run(git + ["init", "-q"], check=True, env=env)
    subprocess.run(git + ["add", "."], check=True, env=env)
    subprocess.run(git + ["commit", "-qm", "add"], check=True, env=env)
    f.write_text("v2\n")
    env2 = dict(env, GIT_AUTHOR_DATE="2026-06-01T00:00:00+00:00",
                GIT_COMMITTER_DATE="2026-06-01T00:00:00+00:00")
    subprocess.run(git + ["commit", "-qam", "edit"], check=True, env=env2)
    untracked = root / "two" / "SKILL.md"
    untracked.parent.mkdir()
    untracked.write_text("x\n")
    got = sl.skill_first_commit_dates([f, untracked])
    assert got == {str(f): dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc)}


def test_lint_reports_the_bucket_and_touches_no_skill(tmp_path, monkeypatch):
    skills = tmp_path / "skills"
    for n in ("a", "b"):
        (skills / n).mkdir(parents=True)
        (skills / n / "SKILL.md").write_text(
            f"---\nname: {n}\ndescription: Use this skill when testing {n}.\n"
            "tags: [t]\nstatus: active\n---\n\nDo it.\n")
    before = {p: p.read_bytes() for p in skills.rglob("*") if p.is_file()}
    from agent_mcp.skills import iter_active_skills
    recs = list(iter_active_skills(roots=[skills]))
    ev = tmp_path / "events"
    _write_events(ev, "s", [_offer("a", 1, True), _offer("x", 29.9, False)])
    real = sl.collect_use_staleness
    monkeypatch.setattr(sl, "collect_use_staleness",
                        lambda records: real(records, events_root=ev,
                                             autonomy_dir=tmp_path / "autonomy"))
    result = sl.lint(skill_records=recs, index_counts={}, quarantined_records=[])
    bucket = result["use_stale"]
    assert bucket["counts"]["used"] == 1
    # `b` is undated (no repo), so it is in grace, never stale.
    assert bucket["counts"]["grace"] == 1 and bucket["counts"]["stale"] == 0
    report = sl.render_report(result)
    assert f"### {sl.USE_STALE_CATEGORY}" in report and "Report-only" in report
    assert {p: p.read_bytes() for p in skills.rglob("*") if p.is_file()} == before
