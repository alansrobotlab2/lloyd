"""#5037: skill_lint's use-based staleness bucket (report-only).

`check_stale` reads mtime and returns early on `status: active`, so STALE reads 0.
USE_STALE ages a skill by its last load or read in the telemetry store, with a
grace period from its first commit and autonomy-referenced skills pinned.

#5091 pins the two things the first published bucket hid behind one number: the 106
stale rows of the 2026-12-11 run split into 60 with an offer row in the window and
46 with no row at all (that population bounded by the `SKILL_REPORT_TOP_K = 8`
offer-row ceiling, not proof of absence), and a `depth_days` that was the window's
own clamp — 29.9 published over a store reaching back 79.3 days.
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
    assert b["counts"] == {"used": 1, "pinned": 1, "grace": 2, "stale_offered": 1,
                           "stale_no_row": 1, "unmeasured": 0}
    assert [r["name"] for r in b["stale_offered"]] == ["offered"]
    assert [r["name"] for r in b["stale_no_row"]] == ["old"]
    assert {r["name"] for r in b["grace"]} == {"young", "undated"}
    assert b["pinned"][0]["pinned_by"] == ["83-x.md"]


def test_the_stale_count_splits_on_whether_the_window_holds_a_row():
    """The two stale populations are different evidence, and the fixture above puts
    them in one bucket: `offered` was surfaced to a turn and its body never
    rendered, `old` has no row the store could read as an offer at all.

    A no-row verdict is a BOUND, not a proof: an offer row is written only for the
    top `SKILL_REPORT_TOP_K = 8` skills the scorer ranked, so it cannot separate a
    skill nobody offered from one ranked 9th every turn.
    """
    old = NOW - dt.timedelta(days=200)
    activity = {"no_telemetry": False, "since": None,
                "first_event": (NOW - dt.timedelta(days=30)).isoformat(),
                "skills": {"offered": {"last_loaded": None, "last_read": None,
                                       "last_offer": _ts(12)}}}
    names = [(n, f"/s/{n}/SKILL.md") for n in ("offered", "old")]
    created = {f"/s/{n}/SKILL.md": old for n in ("offered", "old")}
    b = sl.use_stale_bucket(names, activity, created=created, pinned={}, now=NOW)
    assert b["counts"]["stale_offered"] == 1 and b["counts"]["stale_no_row"] == 1
    assert [r["name"] for r in b["stale_offered"]] == ["offered"]
    assert [r["name"] for r in b["stale_no_row"]] == ["old"]
    assert b["stale_offered"][0]["last_offer"] == _ts(12)
    assert b["stale_no_row"][0]["last_offer"] is None
    assert "stale" not in b["counts"], "an aggregate count would hide the split again"


def test_the_stale_gate_stays_on_the_window_when_the_probe_reaches_deeper():
    """`a5fd6e437` (2026-10-05) refuses a stale verdict over a span the store does
    not reach, and deciding `measurable` from the UNCLAMPED probe would weaken it.

    A store with one row 79 days ago and a 20-day hole in the middle has real depth;
    certifying from that depth would call skills stale over a window that measured
    almost nothing. So the gate stays on the window's oldest counted row and the
    deeper number is published beside it, never in its place.
    """
    old = NOW - dt.timedelta(days=200)
    activity = {"no_telemetry": False, "skills": {},
                "first_event": (NOW - dt.timedelta(days=5)).isoformat()}
    probe = {"window_days": 400, "events": 75_982,
             "first_event": (NOW - dt.timedelta(days=79, hours=4)).isoformat()}
    b = sl.use_stale_bucket([("a", "/s/a/SKILL.md")], activity, created={"/s/a/SKILL.md": old},
                            pinned={}, now=NOW, history=probe)
    assert b["measurable"] is False
    assert b["counts"]["unmeasured"] == 1
    assert b["counts"]["stale_offered"] == 0 and b["counts"]["stale_no_row"] == 0
    assert 79 < b["history_days"] < 80, b["history_days"]


def test_the_window_clamp_and_the_real_reach_are_two_published_numbers():
    """`depth_days` was the clamp: `skill_last_activity`'s `first_event` is bumped
    only for rows already inside its own window, so the field could never exceed
    `days` — 29.9 published against 79.3 measured over the same store. It is now
    named for what it measures, and the store's reach travels as a second number.
    """
    activity = {"no_telemetry": False, "skills": {}, "since": None, "events": 16_710,
                "first_event": (NOW - dt.timedelta(days=29, hours=22)).isoformat()}
    probe = {"window_days": 400, "events": 75_982,
             "first_event": (NOW - dt.timedelta(days=79, hours=4)).isoformat()}
    b = sl.use_stale_bucket([("a", "/s/a/SKILL.md")], activity, created={}, pinned={},
                            now=NOW, history=probe)
    assert "depth_days" not in b
    assert 29 < b["oldest_counted_in_window_days"] < 30, b
    assert 79 < b["history_days"] < 80
    assert b["history_probe_days"] == 400
    assert b["history_first_event"] == probe["first_event"]
    # With no probe there is no reach to publish — not a zero that reads as shallow.
    bare = sl.use_stale_bucket([("a", "/s/a/SKILL.md")], activity, created={}, pinned={},
                               now=NOW)
    assert bare["history_days"] is None
    assert bare["oldest_counted_in_window_days"] > 29


def test_a_shallow_or_empty_window_calls_nothing_stale():
    old = NOW - dt.timedelta(days=200)
    names = [("a", "/s/a/SKILL.md")]
    for activity in ({"no_telemetry": True, "first_event": None, "skills": {}},
                     {"no_telemetry": False, "skills": {},
                      "first_event": (NOW - dt.timedelta(days=5)).isoformat()}):
        b = sl.use_stale_bucket(names, activity, created={"/s/a/SKILL.md": old},
                                pinned={}, now=NOW)
        assert b["measurable"] is False
        assert (b["counts"]["stale_offered"] == 0 and b["counts"]["stale_no_row"] == 0
                and b["counts"]["unmeasured"] == 1)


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
    assert bucket["counts"]["grace"] == 1
    assert bucket["counts"]["stale_offered"] == 0 and bucket["counts"]["stale_no_row"] == 0
    report = sl.render_report(result)
    assert f"### {sl.USE_STALE_CATEGORY}" in report and "Report-only" in report
    # The trust table reaches the reader through this render, so the corrected STALE
    # row is pinned here and not only at the CATEGORY_TRUST constant.
    assert "listed as unmeasured" not in report, report[report.find("STALE"):][:400]
    assert "stale_no_row" in report and "SKILL_REPORT_TOP_K" in report
    assert {p: p.read_bytes() for p in skills.rglob("*") if p.is_file()} == before


# ── #5091: what one stale number hid ────────────────────────────────────

def _measurable_bucket():
    """A measured bucket with one skill the window saw offered and one it has no row
    for at all, plus a probe reaching further back than the window does."""
    old = NOW - dt.timedelta(days=200)
    activity = {"no_telemetry": False, "skills": {}, "since": None, "events": 16_710,
                "first_event": (NOW - dt.timedelta(days=29, hours=22)).isoformat()}
    activity["skills"]["offered"] = {"last_loaded": None, "last_read": None,
                                     "last_offer": _ts(12)}
    probe = {"window_days": 400, "events": 75_982,
             "first_event": (NOW - dt.timedelta(days=79, hours=4)).isoformat()}
    names = [("offered", "/s/offered/SKILL.md"), ("never", "/s/never/SKILL.md")]
    created = {f"/s/{n}/SKILL.md": old for n in ("offered", "never")}
    return sl.use_stale_bucket(names, activity, created=created, pinned={}, now=NOW,
                               history=probe)


def test_the_section_prints_both_stale_populations_and_names_the_bound():
    """`render_use_stale` had no test at all before #5091, which is how one number
    came to be printed for two populations. The split has to be readable, and the
    no-row population has to be worded as what it is: the `SKILL_REPORT_TOP_K = 8`
    ceiling means an absent row cannot be read as an absent offer."""
    bucket = _measurable_bucket()
    text = "\n".join(sl.render_use_stale({"use_stale": bucket}))
    assert "offered-in-window: 1" in text, text
    assert "no row in window: 1" in text, text
    assert "SKILL_REPORT_TOP_K" in text and "bound" in text.lower(), text


def test_the_no_row_marker_is_printed_whole_not_sliced_to_ten_characters():
    """The table sliced `(last_offer or 'none in window')[:10]`, so the one marker a
    reader needs to tell the two populations apart was the one mangled: the published
    report printed `none in wi` 46 times — exactly the no-row population."""
    text = "\n".join(sl.render_use_stale({"use_stale": _measurable_bucket()}))
    assert "| none in window |" in text, text
    assert "none in wi |" not in text, "the marker is still sliced"
    assert "| " + _ts(12)[:10] + " |" in text, "the offered row's date must stay clipped"


def test_the_section_publishes_the_window_clamp_and_the_stores_reach_apart():
    """One line used to say "Telemetry reaches back {depth_days} d", which was the
    window's clamp. Both numbers have to appear, labelled, and the left-edge slack
    that the `days - 1` gate leaves has to be stated where the verdict is printed."""
    bucket = _measurable_bucket()
    text = "\n".join(sl.render_use_stale({"use_stale": bucket}))
    assert str(bucket["oldest_counted_in_window_days"]) in text, text
    assert str(bucket["history_days"]) in text, text
    assert bucket["history_days"] > bucket["oldest_counted_in_window_days"]
    assert "left edge" in text and "first day" in text, text


def test_the_trust_table_stops_promising_unmeasured_for_a_skill_with_no_row():
    """The STALE row of the section-trust table published the opposite property: "a
    skill with no row is listed as unmeasured, not zero-offer". USE_STALE put it in
    `stale`, so the table made a coverage claim the bucket did not honour; text and
    bucket move together or the sentence keeps lying."""
    text = sl.CATEGORY_TRUST["STALE"][1]
    assert "listed as unmeasured" not in text, text
    assert "stale_no_row" in text and "SKILL_REPORT_TOP_K" in text, text


def test_the_probe_pass_measures_the_store_reach_the_window_cannot_see(tmp_path):
    """Across the skill_lint → telemetry seam on real rows. `skill_last_activity`
    skips any file whose mtime predates its own `since`, so the windowed pass cannot
    report a depth beyond `days` however deep the store is — the real reach needs its
    own pass over the same files. A 45-day row and a 29.9-day row: the window reports
    ~30 d and calls nothing about the 45; the probe reports ~45 d."""
    from types import SimpleNamespace
    skills = tmp_path / "skills"
    names = ("recent", "edge", "older")
    for n in names:
        (skills / n).mkdir(parents=True)
        (skills / n / "SKILL.md").write_text(f"---\nname: {n}\n---\n")
    ev = tmp_path / "events"
    _write_events(ev, "s", [_offer("recent", 29.9, False), _offer("edge", 45, False),
                            _offer("recent", 1, False)])
    recs = [SimpleNamespace(name=n, skill_file=str(skills / n / "SKILL.md")) for n in names]
    b = sl.collect_use_staleness(recs, events_root=ev, autonomy_dir=tmp_path, now=NOW)
    assert not b.get("error"), b
    assert 29 < b["oldest_counted_in_window_days"] < 30, b
    assert 44 < b["history_days"] < 46, b
    assert b["history_probe_days"] == sl.USE_STALE_HISTORY_PROBE_DAYS
    assert b["oldest_counted_in_window_days"] < b["history_days"]


def test_the_split_lands_on_rows_parsed_from_disk_not_only_hand_built_dicts(tmp_path):
    """The split above is pinned on a synthetic `activity` dict. This one feeds the
    bucket rows parsed from an event file on disk — `skill_last_activity`'s own output
    over a 30-day window and over the probe horizon — so the offer row has travelled
    through the reader that produces every real verdict.

    The three skills have to be dated old enough to leave grace, which is why `created`
    is supplied rather than derived: a tmp_path tree has no git repo, so
    `skill_first_commit_dates` would return nothing and every skill would land in grace
    instead of reaching a stale arm at all.
    """
    from app.skill_telemetry import skill_last_activity
    ev = tmp_path / "events"
    # `offered` also carries a 29.9-day-old row: the window needs `days - 1` of reach
    # before any skill can be called stale at all, and that depth is what this test is
    # measuring, not a property of the skill being split.
    _write_events(ev, "s", [_offer("offered", 12, False), _offer("offered", 29.9, False),
                            _offer("recent", 1, False)])
    window = skill_last_activity(ev, sl.USE_STALE_DAYS)
    probe = skill_last_activity(ev, sl.USE_STALE_HISTORY_PROBE_DAYS)
    assert window["skills"].get("offered"), "the reader parsed no offer row"
    old = NOW - dt.timedelta(days=200)
    names = [(n, f"/s/{n}/SKILL.md") for n in ("offered", "recent", "never")]
    created = {f"/s/{n}/SKILL.md": old for n in ("offered", "recent", "never")}
    b = sl.use_stale_bucket(names, window, created=created, pinned={}, now=NOW,
                            history=probe)
    assert b["measurable"] is True, b
    assert b["counts"]["used"] == 0, "an offer row is ranking, not a use"
    assert [r["name"] for r in b["stale_offered"]] == ["offered", "recent"], b["counts"]
    assert [r["name"] for r in b["stale_no_row"]] == ["never"], b["counts"]
