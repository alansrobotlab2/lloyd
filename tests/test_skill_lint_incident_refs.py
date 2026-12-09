"""#5036: skill_lint's advisory INCIDENT_REF count.

Issue numbers and ISO dates in a served SKILL.md body are history the model pays
prefill for on every load. The count is a measurement beside the table, never a
finding, so it must not move the verdict or any category row.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("skill_lint", ROOT / "scripts" / "skill_lint.py")
assert _SPEC and _SPEC.loader
sl = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sl)


def _skill(root: Path, slug: str, body: str, extra_fm: str = "") -> None:
    d = root / slug
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {slug}\ndescription: Use this skill when testing {slug}.\n"
        f"tags: [test]\nstatus: active\n{extra_fm}---\n\n{body}\n", encoding="utf-8")


def _records(root: Path):
    from agent_mcp.skills import iter_active_skills
    return list(iter_active_skills(roots=[root]))


def test_issue_refs_and_dates_are_counted_and_lookalikes_are_not():
    text = ("Fixed in #1234 and #56789 (2026-09-14, again 2026-10-02T13:30Z). "
            "Not these: &#8212; https://x/#123 #12 #123456 #fff YYYY-MM-DD "
            "memory/2026-11-03.md counts as a date.")
    assert sl.incident_refs(text) == {"issues": 2, "dates": 3, "total": 5}


def test_census_counts_bodies_not_front_matter_and_ranks_largest(tmp_path):
    _skill(tmp_path, "clean", "1. Run the check.\n2. Read the result.",
           extra_fm="updated: '2026-12-01'\n")
    _skill(tmp_path, "noisy", "Step one. Since #4100 (2026-11-02) do X. See #4101.\n" * 40)
    census = sl.incident_ref_census(_records(tmp_path))
    assert census["skills"] == 2
    assert census["with_refs"] == 1
    assert census["issues"] == 80 and census["dates"] == 40 and census["total"] == 120
    assert [r["name"] for r in census["largest"]] == ["noisy", "clean"]
    assert census["top_by_refs"][0]["name"] == "noisy"
    clean = next(r for r in census["rows"] if r["name"] == "clean")
    assert clean["total"] == 0  # the front-matter `updated:` date is not counted


def test_lint_carries_the_census_and_the_report_renders_it_without_a_verdict_change(tmp_path):
    _skill(tmp_path, "alpha", "Do the thing. (#3001, 2026-09-30)")
    _skill(tmp_path, "beta", "Do the other thing.")
    result = sl.lint(skill_records=_records(tmp_path), index_counts={},
                     quarantined_records=[])
    census = result["incident_ref"]
    assert census["total"] == 2 and census["with_refs"] == 1
    report = sl.render_report(result)
    assert f"### {sl.INCIDENT_REF_CATEGORY}" in report
    assert "| `alpha` |" in report
    # A measurement, not a category row: the trust table has no entry for it.
    assert f"| {sl.INCIDENT_REF_CATEGORY} (" not in report
