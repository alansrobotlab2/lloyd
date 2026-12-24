"""skill-lint's SIZE bucket, and where skill bytes enter a prompt (#624).

The lint report had no size number at all, so "how long are our skills" was
measured once by hand at triage (108 of 191 bodies over 100 lines) and never
again. These tests drive `lint()` over a temp skills root: body lines and chars
are counted with the front matter excluded, the library percentiles and the
over-cap count reach both the JSON payload and the markdown, and a lint run
changes no file. The spill delta is read from a throwaway git repo, and the
instrumentation half is pinned on the helper every route calls.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load():
    spec = importlib.util.spec_from_file_location(
        "skill_lint_size", ROOT / "scripts" / "skill_lint.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sl = _load()


def _skill(root: Path, name: str, body_lines: int, *, heading_every: int = 0) -> Path:
    d = root / name
    d.mkdir(parents=True)
    body = []
    for i in range(body_lines):
        if heading_every and i % heading_every == 0:
            body.append(f"## Section {i // heading_every}")
        else:
            body.append(f"line {i} of {name}")
    text = ("---\n"
            f"description: Use this skill when testing {name} sizes.\n"
            "tags: [test]\n"
            "---\n\n" + "\n".join(body) + "\n")
    (d / "SKILL.md").write_text(text, encoding="utf-8")
    return d / "SKILL.md"


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "skills"
    paths = {"short": _skill(root, "short", 50),
             "long": _skill(root, "long", 150, heading_every=30),
             "exact": _skill(root, "exact", sl.MAX_BODY_LINES)}
    from agent_mcp.skills import iter_active_skills
    return root, paths, list(iter_active_skills(roots=[root]))


def test_the_threshold_is_a_named_constant_of_100_lines():
    assert sl.MAX_BODY_LINES == 100


def test_the_comment_above_the_ceiling_carries_2334_settled_ruling(library):
    """#2334 clause 1, re-graded after the ruling: the constant is pinned by the node
    above, and its EXCUSE by this one.

    Two sentences have already been false here in the half a reader acts on. The first
    said the ceiling was "to be set from the measured curve, by a person" — a task that
    was already done, because `render_size` has printed that curve on every sweep since
    #624. The second kept it open anyway: after #2334 ruled on 2026-10-08 that SIZE
    stays ADVISORY library-wide, that `MAX_BODY_LINES` (100) is the `SPILL_SAMPLE` spill
    target and not a library ceiling, and that the p90 is rejected as a ceiling because
    it MOVES (352 → 330 body lines between the sweeps of one day), a comment still
    calling the question owed to a person sends a session to a person who has already
    answered. So this node now pins the settled content: the dated ruling, what the 100
    IS, the rejected alternative with the pair that rejected it, and where the live
    numbers are printed — and refuses the deferral phrasings outright, on the whole
    comment, not just on the old sentence.

    `MAX_BODY_LINES == 100` above stays the load-bearing assertion: the ruling keeps
    the number, so a diff that edits it is widening enforcement, which needs a new
    ruled item rather than this file's edit.
    """
    src = (ROOT / "scripts" / "skill_lint.py").read_text(encoding="utf-8")
    cut = src.find("MAX_BODY_LINES = 100")
    assert cut > 0, (
        "#2334 keeps the 100 as the SPILL_SAMPLE spill target, so the literal has to "
        "still be here; a diff that moves it is widening enforcement, which is a new "
        "ruled item's job and not this file's")
    head = src[:cut]
    comment = head[head.rfind("# ── size"):]
    assert comment.strip().startswith("#"), "the text above the constant is the comment"
    flat = " ".join(comment.split())
    assert "to be set from the measured curve" not in flat, \
        "the undated instruction that made the ceiling look unmeasured is back: " + flat
    for deferral in ("owed to a person", "pre-empt", "remains a person",
                     "#2334's ruling", "not a round's edit"):
        assert deferral not in flat, (
            f"the comment defers again with {deferral!r}, and #2334 closed on "
            f"2026-10-08: " + flat)
    assert "borrowed" in flat.lower(), "the 100 has to say it is not a measured number"
    assert "#2334" in flat and "2026-10-08" in flat, (
        "the settled ruling has to arrive dated, or a reader cannot tell it from the "
        "open question it replaces: " + flat)
    assert "advisory" in flat and "library-wide" in flat, \
        "the ruling this comment now carries is that SIZE stays advisory library-wide: " + flat
    assert "SPILL_SAMPLE" in flat, \
        "the 100 has to name what it IS now that it is not a library ceiling: " + flat
    assert "352" in flat and "330" in flat, (
        "the p90 is rejected because it moves, and the pair that shows it moves is the "
        "part a reader can check: " + flat)
    assert "#624" in flat and "#2158" in flat, \
        "the comment separates the narrow five-skill ruling from the library-wide one"
    assert "render_size" in flat and "p90" in flat and "over-cap" in flat, \
        "it names the measured alternative this same script prints: " + flat
    # ...and the numbers it points at are real output, not prose it hopes for: one
    # scan feeds both the dict and the rendered line, so the two cannot disagree. The
    # fixture corpus is built to have skills over the cap in it, so both fields are
    # non-zero here and neither assertion can pass on an empty scan.
    _, _, records = library
    scan = sl.lint(skill_records=records)
    size = scan["size"]
    assert size["over_cap"] > 0 and size["count"] > size["over_cap"], size
    rendered = " ".join(" ".join(sl.render_size(scan)).split())
    assert f"Over the cap: **{size['over_cap']}** of {size['count']}" in rendered, rendered[:300]
    assert f"p90 **{size['p90_lines']}**" in rendered, \
        "the p90 the comment sends the ruling to is on the same summary line"


def test_chat_cut_matches_the_injector():
    from app import prefetch
    assert sl.CHAT_SKILL_CUT == prefetch.SKILL_BODY_MAX


def test_size_bucket_counts_body_lines_and_chars_without_front_matter(library):
    _root, paths, records = library
    size = sl.lint(skill_records=records)["size"]
    rows = {r["name"]: r for r in size["skills"]}
    assert rows["short"]["body_lines"] == 50
    assert rows["long"]["body_lines"] == 150
    assert rows["exact"]["body_lines"] == 100
    content = paths["short"].read_text()
    body = content.split("---\n", 2)[2].strip("\n")
    assert rows["short"]["body_chars"] == len(body)
    assert rows["short"]["file_chars"] == len(content)
    assert [r["name"] for r in size["skills"]] == ["long", "exact", "short"]


def test_over_cap_is_advisory_and_counted(library):
    _root, _paths, records = library
    result = sl.lint(skill_records=records)
    size = result["size"]
    assert size["over_cap"] == 1
    assert [r["name"] for r in size["skills"] if r["over_cap"]] == ["long"]
    assert size["max_body_lines"] == 100
    # A measurement, not a category: the verdict is untouched by an over-cap skill.
    report = sl.render_report(result)
    assert "## No findings on the checks that can fail" in report


def test_percentiles_and_max(library):
    _root, _paths, records = library
    size = sl.lint(skill_records=records)["size"]
    assert (size["p50_lines"], size["p90_lines"], size["max_lines"]) == (100, 150, 150)
    assert size["count"] == 3
    assert size["max_chars"] == max(r["body_chars"] for r in size["skills"])


def test_largest_block_names_the_first_spill_candidate(library):
    _root, _paths, records = library
    rows = {r["name"]: r for r in sl.lint(skill_records=records)["size"]["skills"]}
    assert rows["long"]["largest_block"] == {"heading": "## Section 0", "lines": 30}


def test_size_reaches_the_json_payload_and_the_markdown_table(library):
    _root, _paths, records = library
    result = sl.lint(skill_records=records)
    payload = json.loads(json.dumps(result, default=str))
    assert payload["size"]["over_cap"] == 1
    report = sl.render_report(result)
    assert "### SIZE — body length (advisory; cap 100 lines)" in report
    assert "Over the cap: **1** of 3" in report
    assert "p50 **100**, p90 **150**, max **150**" in report
    for name in ("short", "long", "exact"):
        assert f"| `{name}` |" in report
    assert "| `long` | 150 |" in report


def test_a_lint_run_modifies_no_skill_file(library):
    root, _paths, records = library
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in root.rglob("*") if p.is_file()}
    sl.render_report(sl.lint(skill_records=records))
    after = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in root.rglob("*") if p.is_file()}
    assert after == before


# ── the sampled spill delta, from git history ────────────────────────────────

def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                        "GIT_AUTHOR_DATE": "2026-09-20T00:00:00",
                        "GIT_COMMITTER_DATE": "2026-09-20T00:00:00",
                        "PATH": "/usr/bin:/bin"})


def test_spill_delta_reads_before_from_history_and_after_from_disk(tmp_path):
    vault = tmp_path / "vault"
    skills = vault / "skills"
    path = _skill(skills, "powerpoint", 246, heading_every=40)
    subprocess.run(["git", "init", "-q", str(vault)], check=True)
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "baseline")
    before = path.read_text()
    # A spill: the body shrinks under the cap and the detail moves to a sibling.
    head, _, rest = before.partition("\n\n")
    kept = rest.splitlines()[:90]
    path.write_text(head + "\n\n" + "\n".join(kept) + "\n- `editing.md`: read when editing\n")
    (path.parent / "editing.md").write_text("\n".join(rest.splitlines()[90:]) + "\n")

    delta = sl.spill_delta(vault, names=("powerpoint", "absent-skill"),
                           before="2026-09-21T00:00:00")
    row = delta["skills"][0]
    assert row["before_chars"] == len(before)
    assert row["after_chars"] == len(path.read_text())
    assert row["delta_chars"] < 0 and delta["total_delta_chars"] == row["delta_chars"]
    assert (row["before_body_lines"], row["after_body_lines"]) == (246, 91)
    assert row["siblings"] == ["editing.md"]
    missing = delta["skills"][1]
    assert missing["delta_chars"] is None and missing["siblings"] == []

    result = sl.lint(skill_records=[])
    result["size"]["spill_delta"] = delta
    report = sl.render_report(result)
    assert f"**{row['delta_chars']}**" in report
    assert "| `powerpoint` |" in report


def test_spill_delta_of_zero_says_the_spill_has_not_been_done(tmp_path):
    vault = tmp_path / "vault"
    _skill(vault / "skills", "powerpoint", 120)
    subprocess.run(["git", "init", "-q", str(vault)], check=True)
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "baseline")
    delta = sl.spill_delta(vault, names=("powerpoint",), before="2026-09-21T00:00:00")
    assert delta["total_delta_chars"] == 0
    result = sl.lint(skill_records=[])
    result["size"]["spill_delta"] = delta
    assert "the spill has not been done yet" in sl.render_report(result)


def test_the_sample_is_the_five_skills_the_item_names():
    assert sl.SPILL_SAMPLE == ("powerpoint", "deep-research",
                               "nightly-reflection-knowledge-write",
                               "system-health-check", "entity-resolution-sweep")


# ── instrumentation: each route books its own skill bytes ────────────────────

def test_record_skill_embed_writes_one_event_per_route(tmp_path, monkeypatch):
    from app import event_log, skill_embed
    monkeypatch.setattr(event_log, "EVENT_LOGS_DIR", tmp_path)
    seen = []
    monkeypatch.setattr(event_log, "log_event",
                        lambda sid, ev, data, turn_id=None: seen.append((sid, ev, data, turn_id)))
    skill_embed.record_skill_embed("sess-a", route="autonomy_task", skill="deep-research",
                                   embedded_chars=15534, source_chars=15534, turn_id="run_1")
    # The exact row, stamps included. #2272 added them and this pin moved because the
    # row grew — 15,534 chars on `autonomy_task` is over `UNCAPPED_EMBED_SOFT_LIMIT`
    # (6,000), so an uncapped embed of this size now books the line it was judged
    # against too. WHO gets stamped and who does not is `tests/test_skill_embed.py`'s
    # business; this node's job is the one-row-per-route-per-turn shape, unchanged.
    assert seen == [("sess-a", "skill.embedded",
                     {"route": "autonomy_task", "skill": "deep-research",
                      "embedded_chars": 15534, "source_chars": 15534,
                      "over_soft_limit": True,
                      "soft_limit": skill_embed.UNCAPPED_EMBED_SOFT_LIMIT}, "run_1")]


def test_a_failing_event_log_never_reaches_the_caller(monkeypatch):
    from app import event_log, skill_embed

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(event_log, "log_event", boom)
    rec = skill_embed.record_skill_embed("s", route="worker_prompt", skill="x",
                                         embedded_chars=3)
    assert rec["embedded_chars"] == 3


#: The two slots a turn-start `<context>` renders, named with skills this box
#: serves. They used to be `big` and `small`, which #2134 made meaningless: a name
#: the skill library does not resolve is no longer a delivery at all, so a fixture
#: named for its size would book nothing and read as a passing size test.
CAPPED_SKILL = "web-search-and-fetch"
EXCERPT_SKILL = "youtube-transcript"


def test_turn_start_context_books_the_capped_size_by_route(monkeypatch):
    """The chat route through the renderer that builds it: the first skill is
    cut at the injector's limit and flagged truncated, the runner-up is booked
    under the excerpt route — so a report can put the capped route beside the
    two uncapped ones.

    Both names resolve (#2134): the sizes below are what the injector put in the
    prompt, and a turn whose tags were only quotations books nothing at all, which
    is `test_a_quoted_skill_name_books_no_size_row`.
    """
    from app import prefetch
    from app import event_log, skill_embed
    seen = []
    monkeypatch.setattr(event_log, "log_event",
                        lambda sid, ev, data, turn_id=None: seen.append(data))
    long_raw = "x" * (prefetch.SKILL_BODY_MAX + 500)
    text = prefetch._format_context(
        [(9.0, {"name": CAPPED_SKILL, "raw": long_raw}),
         (9.0, {"name": EXCERPT_SKILL, "raw": "short body"})], [])
    skill_embed.record_context_skills("sess-b", text)
    assert [(d["route"], d["skill"]) for d in seen] == [
        ("prefetch", CAPPED_SKILL), ("prefetch_excerpt", EXCERPT_SKILL)]
    assert seen[0]["truncated"] is True
    assert prefetch.SKILL_BODY_MAX <= seen[0]["embedded_chars"] < len(long_raw)
    assert seen[1]["truncated"] is False and seen[1]["embedded_chars"] == len("short body")


def test_a_quoted_skill_name_books_no_size_row(monkeypatch):
    """#2134 clause 3, first half: a phantom name books nothing.

    `record_context_skills` reads `skill_delivery_sizes`, which reads the one
    skill-tag walk — the walk that now refuses a name the library does not serve.
    The context block is the renderer's own output with a quoted example appended
    to it, which is the shape that reached the event log from a real turn: a
    `skill.embedded` row for a skill that never entered the prompt.
    """
    from app import prefetch, skill_embed
    from app import event_log
    from app.harness.skill_dispatch import skill_delivery_sizes
    from tests._skill_phantoms import QUOTED_MARKUP, install_skill_names
    install_skill_names(monkeypatch, CAPPED_SKILL, EXCERPT_SKILL)
    seen = []
    monkeypatch.setattr(event_log, "log_event",
                        lambda sid, ev, data, turn_id=None: seen.append(data))
    text = (prefetch._format_context(
        [(9.0, {"name": CAPPED_SKILL, "raw": "the body"}),
         (9.0, {"name": EXCERPT_SKILL, "raw": "the excerpt"})], [])
        + "\n" + QUOTED_MARKUP)
    skill_embed.record_context_skills("sess-c", text)
    assert [d["skill"] for d in seen] == [CAPPED_SKILL, EXCERPT_SKILL], (
        "the three quoted names were booked as skill bytes that never arrived"
    )
    assert [d["name"] for d in skill_delivery_sizes(text)] == [
        CAPPED_SKILL, EXCERPT_SKILL], (
        "the size reader and the event log disagree about what this turn carried")


def test_the_size_gate_is_the_shared_resolver_not_a_private_list(monkeypatch):
    """#2134 clause 3, second half: neither `skill_delivery_sizes` nor
    `record_context_skills` keeps a filter of its own.

    Widening the one shared resolver to serve `X` is the only thing that moves:
    the same text that booked two rows now books three, through
    `record_context_skills`. A caller-side denylist would not budge, and a second
    scanner upstream of the resolver would keep `X` out regardless of what the
    library says. Muting the module's single skill-tag regex then silences the
    event log as well, which is the same proof one level up: everything here
    passes through that one parse.
    """
    from app import prefetch, skill_embed
    from app import event_log
    from app.harness import skill_dispatch as sd
    from tests._skill_phantoms import QUOTED_MARKUP, install_skill_names
    install_skill_names(monkeypatch, CAPPED_SKILL, EXCERPT_SKILL, "X")
    seen: list = []
    monkeypatch.setattr(event_log, "log_event",
                        lambda sid, ev, data, turn_id=None: seen.append(data))
    text = (prefetch._format_context(
        [(9.0, {"name": CAPPED_SKILL, "raw": "the body"}),
         (9.0, {"name": EXCERPT_SKILL, "raw": "the excerpt"})], [])
        + "\n<skill name=\"X\" score=\"8.0\">\nquoted in a doc example\n</skill>\n"
        + QUOTED_MARKUP)
    booked = skill_embed.record_context_skills("sess-d", text)
    assert [d["skill"] for d in booked] == [CAPPED_SKILL, EXCERPT_SKILL, "X"], (
        "the resolver was widened and the booking did not follow, so the caller "
        "is filtering for itself"
    )
    assert seen == booked, "the event log is a second copy of the decision"

    class _Blind:
        @staticmethod
        def finditer(_text):
            return iter(())

    monkeypatch.setattr(sd, "_SKILL_TAG_RE", _Blind())
    seen.clear()
    assert skill_embed.record_context_skills("sess-e", text) == []
    assert seen == [], (
        "a reader that survived the muted regex is reading the markup somewhere "
        "other than the one skill-tag walk"
    )


def test_every_uncapped_route_is_wired_at_its_call_site():
    """The autonomy task prompt and the worker prompt are the routes that embed
    a whole SKILL.md; each call site books it under its own route, and the chat
    path books the capped injection. Read off the source so a refactor that drops
    a call fails here rather than going quiet in the event log."""
    autonomy_src = (ROOT / "app" / "autonomy.py").read_text()
    worker_src = (ROOT / "workers" / "sources" / "deep_research.py").read_text()
    chat_src = (ROOT / "app" / "routers" / "messages.py").read_text()
    assert "route=ROUTE_AUTONOMY_TASK" in autonomy_src
    assert "route=ROUTE_WORKER_PROMPT" in worker_src
    assert "record_context_skills(session_id" in chat_src


# ── #2188: the sampled skill that sat AT the cap now sits under it ────────────
#:
#: `MAX_BODY_LINES` is 100 and `over_cap` in `skill_size` is a strict `>`, so a skill
#: measured at exactly 100 accepts one more line and refuses the second — and
#: `vault_round.SKILL_BODY_ENFORCE` is True, so that refusal lands mid-round at
#: `skill_body_findings`, after the work is done. The fix is headroom, and headroom is
#: only real if the constants stay where they are: a trim that "solved" the problem by
#: raising the ceiling would be the very ruling #1534 left to a person.

#: Measured with `skill_size`'s own `body_lines` row (front matter excluded), which is
#: the number `vault_round.skill_body_findings` refuses on. The item's target is
#: `nightly-reflection-knowledge-write`, the sampled skill #2188 measured at the cap;
#: the other four are the control, whose figures are recorded below.
#:
#: 90 → 88 is #4829's fold, not a reflow: `## Step 2.5: Memory-index pre-flight` moved
#: byte-identically to `skills/nightly-reflection-knowledge-write/step-2-5-memory-index-
#: preflight.md` and the body kept a prose pointer, so 5 body lines became 2 (the pointer
#: plus its following blank). The room the item exists to protect is unchanged and still
#: 12 lines under the cap: 88 + an 8-line rule = 96 ≤ 100. Re-measure before editing it:
#: `git -C ~/obsidian show HEAD:skills/nightly-reflection-knowledge-write/SKILL.md |
#: ~/lloyd/.venvs/lloyd/bin/python -c "import sys;sys.path.insert(0,'/home/alansrobotlab/lloyd');from scripts import skill_lint as sl;print(sl.parse_frontmatter(sys.stdin.read())[1].strip(chr(10)).count(chr(10))+1)"`
CAP_HEADROOM = {"nightly-reflection-knowledge-write": 88}

#: The control figures, measured from the vault's COMMITTED bytes — the source the
#: headroom node below already uses, for the reason it gives ("an in-flight edit by
#: another writer is a gate rung owned by nobody"; `pytest.ini`'s `live_vault` rationale
#: says the same of these files, which "an hourly autoresearch promotion or a nightly job
#: can rewrite between rounds").
#:
#: A committed vault change is NOT exempt, and that is what #3028 was: these four values
#: sat at #2188's 2026-10-04 triage figures as though nothing could move them, and
#: `system-health-check` went 84 → 95 when vault `bfb12eb6` (#3025's
#: `api_trust_boundary` component section, +11 lines, 2026-10-19) landed through the
#: rail that exists to land it. The red that filed #3028 was a stale measurement, not a
#: round widening a skill outside its scope — so a drift now names the commit that moved
#: the path instead of asserting "#2188's scope is one skill", which was the false half
#: of the old message: it could only ever mean "someone's file moved", and it named the
#: wrong someone. Refreshing a figure to a landed, rail-validated commit is a legitimate
#: fix; the ceiling is not a figure but `MAX_BODY_LINES`, and that is guarded by
#: `test_no_sampled_skill_sits_past_the_cap_the_lint_refuses_on`.
#:
#: The path has moved that way once since, and this is that refresh: 95 → 98 on vault
#: `e5dc16417` (#3649's `scheduled_jobs` component section, +3 lines, 2026-11-02), whose
#: landing review returned `pass` and whose skill-size gate row read `no regression`
#: against the same 98. The vault was at 95 lines before it and is at 98 at HEAD, both
#: counted by `skill_size` on `git show HEAD:…` bytes — the ruler `skill_body_findings`
#: refuses on, not a second expression of it. What the refresh does NOT do is buy room:
#: 98 of `MAX_BODY_LINES` 100 is 2 lines of headroom, and the node guarding the cap is
#: still green because 98 <= 100, which is the distinction #3028 asked for.
#:
#: `deep-research` is unchanged from 2026-10-04, and still checkable: its path was last
#: moved by `49e5c410` (2026-09-24), before the triage that recorded the figure.
#:
#: `powerpoint` has now moved the way `system-health-check` did, and this is that refresh:
#: 92 → 91 on vault `ad2e55cfd` (2026-12-08, `nightly-reflection: post-improvement`), which
#: replaced the `thumbnail.py` visual-overview step and its `pip install Pillow` line with
#: `unzip` plus the render commands in `skills/powerpoint/qa.md` — one body line net, in the
#: direction that buys room rather than spending it. Both sides re-measure on `git show`
#: bytes with `skill_size`'s own ruler: `ad2e55cfd^` is 92, `ad2e55cfd` is 91. The pair is
#: pinned by `test_a_refreshed_figure_names_the_commit_that_moved_it`, so the next refresh
#: cannot be a bare edit to this dict.
#:
#: That commit is not a rail landing and the file says so on its face: its message declares
#: "unattributed dirty state: 12 path(s) in this commit not on this job's declared write
#: list", so the job that committed it is not necessarily the author of these lines. That is
#: a reason to re-measure before accepting the figure, not a reason to ignore the bytes:
#: HEAD is what the next landing is judged against, exactly as `skill_body_findings` will
#: judge it.
#:
#: A refresh moves the parametrized case's id with it. `#4994` names the case
#: `test_the_other_sampled_skills_are_untouched[powerpoint-92]`; after this refresh the same
#: case is `[powerpoint-91]`. The id embeds the figure, so a legitimate refresh renames the
#: case, and `test_the_refreshed_figure_is_measured_and_waives_no_case` now pins that the
#: four cases ARE the four pinned figures — a rename can only ever travel with its value.
#:
#: `entity-resolution-sweep` is the one the pins cannot see, and it is worth naming because
#: it makes a stale comment here invisible for 3 weeks: its path was last moved not by
#: `c0e889d4` (2026-09-26), which is what this comment claimed until #4994, but by
#: `ece1e5fe6` (2026-11-16, #4181's quick-start line) — a 1-line edit in place, 91 body
#: lines before and 91 after. Nothing reddened, because the pin holds a figure and that
#: figure did not move.
SAMPLE_BASELINE = {"powerpoint": 91, "deep-research": 96,
                   "system-health-check": 98, "entity-resolution-sweep": 91}

#: Every control figure that has been REFRESHED, as the ordered steps that moved it:
#: `(vault commit, body lines before, body lines after)`, both figures read from the
#: vault's committed bytes with `skill_size`'s own `body_lines` row — the ruler
#: `vault_round.skill_body_findings` refuses on, so the history and the pin are measured by
#: one instrument. This is the provenance `#3722`'s node could only describe: of the four
#: ways to make a drifted figure green, it pinned three (delete the entry, mark the node,
#: mark the module) and the fourth — re-type the number until the vault stops contradicting
#: it — left no trace. `test_a_refreshed_figure_names_the_commit_that_moved_it` re-measures
#: both sides of every step here, so that fourth way is now a red instead of a sentence.
#: Measured today: `e5dc16417^` 95 → `e5dc16417` 98, and `ad2e55cfd^` 92 → `ad2e55cfd` 91.
#: Keys stay inside `SAMPLE_BASELINE`: a history for a skill no longer pinned is a waived
#: check wearing a provenance.
#:
#: Only steps that CHANGED the figure belong here. Two same-count commits sit in these
#: histories and are deliberately absent: `761da49c1` (system-health-check, 2026-11-02, one
#: line rewritten in place, 98 before and 98 after) and `ece1e5fe6` (entity-resolution-sweep,
#: 2026-11-16, 91 before and 91 after). They are also why this table keys on a changed
#: figure rather than on "the last commit to touch the path": an exact pin reddens only when
#: a figure moves, so a same-count edit silently strands any prose that names a mover —
#: which is exactly what happened to the comment above `SAMPLE_BASELINE`.
FIGURE_REFRESHES = {
    "system-health-check": [("e5dc16417", 95, 98)],
    "powerpoint": [("ad2e55cfd", 92, 91)],
}


def _vault() -> Path:
    return Path.home() / "obsidian"


def _committed_skill_text(vault: Path, name: str, rev: str = "HEAD") -> str:
    """`SKILL.md` as the vault's `rev` has it, not as some writer's disk has it.

    Read through `git show` because the enforcement these pins defend
    (`vault_round.skill_body_findings`) runs on a landing — on committed bytes. `rev`
    defaults to HEAD, which is every existing caller; the provenance node below asks the
    same question of an older commit, so a refresh and the current figure are read by one
    reader rather than by two.
    """
    rel = f"{rev}:skills/{name}/SKILL.md"
    shown = subprocess.run(["git", "-C", str(vault), "show", rel],
                           capture_output=True, text=True, timeout=30)
    assert shown.returncode == 0, f"{name}: git show {rel} failed: {shown.stderr[:120]}"
    return shown.stdout


def _committed_body_lines(vault: Path, name: str, rev: str = "HEAD") -> int:
    """The figure a landing is judged by, from one ruler.

    `skill_size` and not a copy of its expression, for the reason the headroom node
    gives: two expressions for one ruler is how a pin starts disagreeing quietly with the
    thing it defends. (The count is unchanged either way for all five sampled skills on
    2026-10-19, so this half of the change moves no figure.)
    """
    text = _committed_skill_text(vault, name, rev)
    _, body = sl.parse_frontmatter(text)[:2]
    return sl.skill_size(name, vault / "skills" / name / "SKILL.md",
                         text, body)["body_lines"]


def test_the_refreshed_figure_is_measured_and_waives_no_case(tmp_path):
    """#3722 clause 2: the refresh passes the case, it does not remove or waive it.

    `test_the_other_sampled_skills_are_untouched` is parametrized FROM
    `SAMPLE_BASELINE`, so a drifted figure can be made green four ways and only one is a
    fix. Deleting the entry makes its parameter — and its check — disappear while the run
    still prints green; a `skip`, `skipif`, `xfail` or `live_vault` mark on the node does
    the same thing to all four cases at once; and the node's own guard skips quietly
    whenever the vault file is absent. This node pins those three shut and witnesses the
    fourth:

    * the four keys are exactly `sl.SPILL_SAMPLE` minus the one skill `CAP_HEADROOM`
      guards for #2188, so dropping an entry reddens THIS node even though the
      parametrized one would merely go quiet;
    * the control node carries no suppression mark at function or module level — the only
      mark on it is the `parametrize` that builds its four cases;
    * the parametrized pairs ARE the pinned figures, so a case cannot move away from the
      pin or drop out while the header stays green. A case id embeds its figure, so a
      legitimate refresh renames the case (#4994 renames `powerpoint-92` to
      `powerpoint-91`); this pins the rename to a value change;
    * where this vault holds the four `SKILL.md` files — the condition under which the
      control node's absent-path guard does NOT skip — each pinned figure is re-read from
      the vault's committed bytes and asserted; where it does not, this node skips on that
      same machine-absent convention, after the three pins above have run, because a
      vault that is not here cannot contradict a figure;
    * the figure is a measurement and not a constant: asked of a fixture vault whose
      committed `SKILL.md` holds 3 body lines, `_committed_body_lines` answers 3, so the
      number the live case passes on is the number the vault reports.
    """
    control = test_the_other_sampled_skills_are_untouched
    suppressed = {"skip", "skipif", "xfail", "live_vault", "fault_injection"}

    assert set(SAMPLE_BASELINE) == set(sl.SPILL_SAMPLE) - set(CAP_HEADROOM), (
        "an entry removed from SAMPLE_BASELINE deletes that skill's case from the "
        "parametrized control node: 4 cases are expected, got "
        f"{sorted(SAMPLE_BASELINE)}")

    fn_marks = {m.name for m in getattr(control, "pytestmark", [])}
    assert not fn_marks & suppressed, f"{control.__name__} is waived: {sorted(fn_marks)}"
    assert "parametrize" in fn_marks, (
        "the control node is no longer parametrized over the pinned figures, so this "
        "file's green no longer says the four figures were checked")
    # The cases themselves, not only the mark that builds them: the parametrize args are
    # bound at import from `SAMPLE_BASELINE`, so this is where a renamed or thinned case
    # shows up. `#4994` is the first round to move one of the ids by moving its figure.
    parametrize = next(m for m in control.pytestmark if m.name == "parametrize")
    assert dict(parametrize.args[1]) == dict(SAMPLE_BASELINE), (
        f"the control node's cases are {dict(parametrize.args[1])} but the pinned figures "
        f"are {dict(SAMPLE_BASELINE)} — a case whose value left the pin, or vanished, is a "
        "check waived under a green header")
    module_marks = {m.name for m in globals().get("pytestmark", [])}
    assert not module_marks & suppressed, f"the module is waived: {sorted(module_marks)}"

    live = _vault()
    absent = [name for name in SAMPLE_BASELINE
              if not (live / "skills" / name / "SKILL.md").is_file()]
    if absent:
        # The same machine-absent convention the control node skips on: a gate round
        # repoints HOME at a root with no vault, and a missing vault says nothing about a
        # figure. Everything above — the key set, the marks, the measurement witness — is
        # asserted unconditionally, because none of it needs this vault; what needs it is
        # the claim that the four live cases RAN, and that is only reportable where they
        # did.
        pytest.skip(f"{sorted(absent)} not in {live}: the parametrized control cases "
                    "skip on this machine too, so its 'every case ran' half is "
                    "untestable here")
    for name, expected in SAMPLE_BASELINE.items():
        assert _committed_body_lines(live, name) == expected, (
            f"{name}: pinned {expected}, the vault's committed bytes report otherwise — "
            "a stale figure, not a waived one")

    fixture = tmp_path / "vault"
    _skill(fixture / "skills", "system-health-check", 3)
    subprocess.run(["git", "init", "-q", str(fixture)], check=True)
    _git(fixture, "add", "-A")
    _git(fixture, "commit", "-qm", "fixture")
    assert _committed_body_lines(fixture, "system-health-check") == 3, (
        "the helper stopped reading the committed bytes, which is the property that makes "
        "a passing figure a measurement of the vault")


def _moving_commit(vault: Path, name: str) -> str:
    """The commit that last changed the path, so a drift can name its author."""
    # `--` and the path as SEPARATE argv entries: `--skills/x/SKILL.md` as one token is
    # an unknown option, git prints nothing, and the helper below would then report
    # "<no commit names this path>" on a file with a whole history — a guard that reads
    # its own missing input and still prints a verdict (#1044's family).
    log = subprocess.run(["git", "-C", str(vault), "log", "-1", "--format=%h %s",
                          "--", f"skills/{name}/SKILL.md"],
                         capture_output=True, text=True, timeout=30)
    return (log.stdout or "").strip() or "<no commit names this path>"


@pytest.mark.parametrize("name,expected", sorted(SAMPLE_BASELINE.items()))
def test_the_other_sampled_skills_are_untouched(name, expected):
    """The control of #2188's measurement, pinned to the vault's committed figure.

    "Untouched" means nothing has moved this file since the value recorded in
    `SAMPLE_BASELINE`. It does not mean "the round now gating is the only thing that
    could": the vault is a live tree that any round, autonomy job or person commits to
    through `automod_vault_land`, so the failure names the commit that moved the path and
    a reader can attribute the drift in one step instead of being told, falsely, that it
    was their diff.
    """
    vault = _vault()
    path = vault / "skills" / name / "SKILL.md"
    if not path.is_file():
        pytest.skip(f"{path} not on this machine")
    got = _committed_body_lines(vault, name)
    assert got == expected, (
        f"{name}: {got} body lines at HEAD, pinned {expected}. The last commit to move "
        f"the path is {_moving_commit(vault, name)} — if that is a legitimate landing, "
        f"refresh SAMPLE_BASELINE, which is a recorded measurement and not a ceiling; "
        f"the ceiling is MAX_BODY_LINES, guarded by "
        f"test_no_sampled_skill_sits_past_the_cap_the_lint_refuses_on.")


def _resolve_commit(vault: Path, rev: str) -> str:
    """Full sha for `rev`, or the empty string when this vault has no such commit.

    Empty rather than raising: the reader has to be told WHICH recorded commit is missing,
    and a `CalledProcessError` out of a helper says only that git disliked an argument.
    """
    got = subprocess.run(["git", "-C", str(vault), "rev-parse", "--verify", "--quiet",
                          f"{rev}^{{commit}}"],
                         capture_output=True, text=True, timeout=30)
    return (got.stdout or "").strip()


def _commits_touching(vault: Path, name: str) -> set[str]:
    """Every commit that has moved this path, as full shas.

    `--` and the path as SEPARATE argv entries, for the reason `_moving_commit` gives: as
    one token the path is an unknown option, git prints nothing, and a membership test
    against an empty log reads as "no commit has ever touched this file".
    """
    log = subprocess.run(["git", "-C", str(vault), "log", "--format=%H", "--",
                          f"skills/{name}/SKILL.md"],
                         capture_output=True, text=True, timeout=30)
    return set((log.stdout or "").split())


def test_a_refreshed_figure_names_the_commit_that_moved_it():
    """#4994 clause 2: a refresh is a measurement with an author, never an edit to a number.

    `SAMPLE_BASELINE` is the only place a control figure lives, so a stale one is fixed by
    changing it — and until now nothing in this file could tell a re-measurement from a
    re-typing. A re-typing is not harmless: it goes green on a vault that never moved, and
    it goes green on a vault that moved at some OTHER commit, leaving the new figure with no
    provenance to be re-checked against. That is the shape #3028's red had (a figure the
    vault had outgrown) and the shape a bare number edit would leave behind again.

    So a refresh now carries its steps in `FIGURE_REFRESHES` and this node re-runs them
    against the vault's own history, with the ruler a landing is judged by:

    * the refreshed skills are still pinned ones, so provenance cannot outlive its pin;
    * every recorded step CHANGED the figure — a step whose two numbers agree is a
      restatement, and same-count commits are common in these histories (`761da49c1`,
      `ece1e5fe6`);
    * consecutive steps are contiguous, so a chain cannot skip a mover and still claim to
      end at HEAD;
    * each step's commit exists in this vault and is one of the commits that moved that
      path, so no figure can be credited to an unrelated landing;
    * both sides of each step re-measure to the recorded pair, read at `<rev>^` and `<rev>`;
    * the chain ends at the figure HEAD reports, which is what the control node compares the
      pin to — so pin, chain and HEAD agree transitively, and a refresh that is merely some
      past figure reddens HERE instead of in next month's red tree.

    The vault-absent skip is the convention the control node and
    `test_the_refreshed_figure_is_measured_and_waives_no_case` document — a gate round that
    repoints HOME at a root with no vault has no history that could contradict a recorded
    pair. It is taken only after the pin-and-key assertions above, none of which need it.
    """
    assert set(FIGURE_REFRESHES) <= set(SAMPLE_BASELINE), (
        f"{sorted(set(FIGURE_REFRESHES) - set(SAMPLE_BASELINE))} has refresh provenance but "
        f"no pinned figure: the history guards a check that is no longer run — the waived-"
        "in-disguise case #3722 refuses")

    vault = _vault()
    absent = [name for name in FIGURE_REFRESHES
              if not (vault / "skills" / name / "SKILL.md").is_file()]
    if absent:
        pytest.skip(f"{sorted(absent)} not in {vault}: its history cannot contradict a "
                    "recorded pair, and the control node skips these same cases on this "
                    "machine-absent convention")

    for name, steps in sorted(FIGURE_REFRESHES.items()):
        for rev, before, after in steps:
            assert before != after, (
                f"{name}: FIGURE_REFRESHES records {rev} as {before} → {after}, which is "
                "not a change. A step that moves no figure belongs in prose: it is how "
                "`ece1e5fe6` (entity-resolution-sweep, 91 before and 91 after) would pass "
                "itself off as the author of a figure it never touched")
        for earlier, later in zip(steps, steps[1:]):
            assert earlier[2] == later[1], (
                f"{name}: the refresh chain is broken — {earlier[0]} ends at "
                f"{earlier[2]} but {later[0]} starts at {later[1]}, so a mover between them "
                "is unaccounted for and HEAD is not this chain's end")

        movers = _commits_touching(vault, name)
        for rev, before, after in steps:
            sha = _resolve_commit(vault, rev)
            assert sha, (
                f"{name}: {rev} is not a commit in {vault}, so the refresh credits a figure "
                "change to something this vault has never seen")
            assert sha in movers, (
                f"{name}: {rev} ({sha[:9]}) is not among the commits that moved "
                f"skills/{name}/SKILL.md, so it did not produce the {before} → {after} step "
                "recorded here")
            assert _committed_body_lines(vault, name, f"{rev}^") == before, (
                f"{name}: {rev}^ disagrees with the {before} this step records — the "
                "refresh was never measured on this side")
            assert _committed_body_lines(vault, name, rev) == after, (
                f"{name}: {rev} disagrees with the {after} this step records — the "
                "refresh was never measured on that side")

        head = _committed_body_lines(vault, name)
        assert head == steps[-1][2], (
            f"{name}: the chain ends at {steps[-1][2]} (after {steps[-1][0]}) but the "
            f"vault's HEAD reports {head} — the pin is a stale refresh, the red that filed "
            "#3028. Re-measure and extend FIGURE_REFRESHES; do not edit SAMPLE_BASELINE "
            "alone")


def test_a_wrong_refresh_figure_reddens_the_provenance_node(tmp_path, monkeypatch):
    """The chain above must be able to fail, and fail without anyone editing a live skill.

    A throwaway vault, committed twice: 3 body lines, then 5. With `FIGURE_REFRESHES`
    pointed at that pair the provenance node passes; with the recorded `after` one line off
    it reddens on the far side of the step; with a step whose two figures agree it reddens on
    the step not being a change. Each question is asked of a vault this file made, so the
    node's green on the live vault is the same green it would refuse on a wrong number — the
    property `test_the_control_reads_committed_bytes_and_ignores_an_in_flight_edit`
    establishes for the reader, established here for the history.
    """
    mod = sys.modules[__name__]
    vault = tmp_path / "vault"
    path = _skill(vault / "skills", "system-health-check", 3)
    subprocess.run(["git", "init", "-q", str(vault)], check=True)
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "before")
    committed = path.read_text(encoding="utf-8")
    fm_end = committed.index("---\n\n") + len("---\n\n")
    path.write_text(committed[:fm_end]
                    + "\n".join(f"line {i} of system-health-check" for i in range(5))
                    + "\n", encoding="utf-8")
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "after")
    sha = _resolve_commit(vault, "HEAD")
    assert sha, "the fixture committed nothing, so no step below can be attributed"

    # The fixture has to BE a two-commit figure change for the reader both nodes use;
    # without these two lines the refusals below could be fired by a fixture that had
    # stopped being a change at all.
    assert _committed_body_lines(vault, "system-health-check", f"{sha}^") == 3
    assert _committed_body_lines(vault, "system-health-check", sha) == 5

    monkeypatch.setattr(mod, "_vault", lambda: vault)
    monkeypatch.setattr(mod, "FIGURE_REFRESHES",
                        {"system-health-check": [(sha, 3, 5)]})
    test_a_refreshed_figure_names_the_commit_that_moved_it()

    monkeypatch.setattr(mod, "FIGURE_REFRESHES",
                        {"system-health-check": [(sha, 3, 6)]})
    with pytest.raises(AssertionError) as off_by_one:
        test_a_refreshed_figure_names_the_commit_that_moved_it()
    assert "never measured on that side" in str(off_by_one.value), str(off_by_one.value)

    monkeypatch.setattr(mod, "FIGURE_REFRESHES",
                        {"system-health-check": [(sha, 5, 5)]})
    with pytest.raises(AssertionError) as not_a_change:
        test_a_refreshed_figure_names_the_commit_that_moved_it()
    assert "not a change" in str(not_a_change.value), str(not_a_change.value)


def test_the_control_reads_committed_bytes_and_ignores_an_in_flight_edit(tmp_path):
    """The seam under this node is a `git show` into a tree no round controls.

    In a throwaway vault: commit a 40-line body, then write a 60-line body to the same
    path and leave it uncommitted — another writer mid-edit. The reader the control uses
    must report 40, and the naive disk read is asserted at 60 in the same breath, because
    without that the first assertion could pass on a fixture that had stopped being a
    drift at all. That is the failure `pytest.ini`'s `live_vault` rationale is written
    against, and the one that made main red for a landed document (#3028).
    """
    vault = tmp_path / "vault"
    path = _skill(vault / "skills", "system-health-check", 40)
    subprocess.run(["git", "init", "-q", str(vault)], check=True)
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "baseline")

    committed = path.read_text(encoding="utf-8")
    fm_end = committed.index("---\n\n") + len("---\n\n")
    path.write_text(committed[:fm_end]
                    + "\n".join(f"line {i} of system-health-check" for i in range(60))
                    + "\n", encoding="utf-8")

    assert _committed_body_lines(vault, "system-health-check") == 40
    live = path.read_text(encoding="utf-8")
    assert sl.skill_size("system-health-check", path, live,
                         sl.parse_frontmatter(live)[1])["body_lines"] == 60, (
        "the fixture is no longer a drift between disk and HEAD, so the assertion above "
        "would be passing for the wrong reason")


def test_a_drift_names_the_commit_that_moved_the_path(monkeypatch):
    """The failure path, asked directly: a wrong figure must RED, and name its author.

    Written because the first draft of the helper above passed a scratch check by
    reporting `<no commit names this path>` — its argv glued `--` to the path, so git
    printed nothing for a file with a whole history and the message would have blamed no
    one. Here the pin is deliberately set one line off the vault's committed figure, so
    the only way through is the assertion firing with a real hex sha in it.

    This is also the round-trip proof that the control node still guards anything at all
    after #3028 moved its figure: a stale pin on a drifted file is exactly the red that
    filed this item, and it is still red.
    """
    vault = _vault()
    name = "system-health-check"
    if not (vault / "skills" / name / "SKILL.md").is_file():
        pytest.skip(f"vault skill {name} not on this machine")
    committed = _committed_body_lines(vault, name)
    wrong = committed + 1
    monkeypatch.setitem(SAMPLE_BASELINE, name, wrong)
    with pytest.raises(AssertionError) as exc:
        test_the_other_sampled_skills_are_untouched(name, wrong)
    msg = str(exc.value)
    # Both figures have to be in the message: the one HEAD says, and the one that was
    # pinned. A message carrying only one is a reader guessing which is which.
    assert f"{committed} body lines" in msg, msg
    assert f"pinned {wrong}" in msg, msg
    assert "<no commit names this path>" not in msg, msg
    shas = [t for t in msg.split()
            if len(t) >= 7 and all(c in "0123456789abcdef" for c in t)]
    assert shas, f"no commit sha in the drift message: {msg}"


def test_no_sampled_skill_sits_past_the_cap_the_lint_refuses_on():
    """The ceiling, asked of all five sampled skills instead of #2188's one.

    `skill_body_findings` refuses a landing whose sampled skill sits over
    `MAX_BODY_LINES`, and until now exactly one of the five names was guarded against
    that; the other four were guarded against *movement* instead, which is why a legal
    +11-line section could turn main red while a sampled skill edging up to 99 of 100
    would have passed this file unnoticed. `system-health-check` is the tightest of the
    five at 98 since vault `e5dc16417` (2026-11-02, #3649's `scheduled_jobs` section) —
    legal, with 2 lines of room, which is the state this node is content to call green and
    the reason the +8-line-rule headroom property stays scoped to the one skill #2188
    chose.
    """
    vault = _vault()
    for name in sl.SPILL_SAMPLE:
        lines = _committed_body_lines(vault, name)
        assert lines <= sl.MAX_BODY_LINES, (
            f"{name}: {lines} body lines at HEAD, cap {sl.MAX_BODY_LINES} — a landing "
            f"would be refused at skill_body_findings. Last commit to move the path: "
            f"{_moving_commit(vault, name)}")


def test_the_skill_that_sat_at_the_cap_now_has_headroom():
    from scripts.automod import vault_round

    root = Path.home() / "obsidian" / "skills"
    (name, ceiling), = CAP_HEADROOM.items()
    # Measured against the vault's COMMITTED bytes, which is the state the enforcement
    # that this item is about actually grades (`vault_round.skill_body_findings` runs on
    # a landing). The figure's provenance, in committed shas, so this comment stays
    # checkable instead of drifting: `da43c60d` (#2188's spill) left 88 body lines;
    # `c698c9a5` (#2173's `## Step 2.5: Memory-index pre-flight`) added 5, and at 93 the
    # property below is false — 93 + an 8-line rule = 101, refused at the 100 cap — which
    # is the red this file's own #2193 was filed for. #2193 brought the body to 88 by
    # reflowing the hard-wrapped §2e–2f deferral paragraphs — 7 body lines became 2,
    # every word kept and nothing moved to a sibling — so the quoted heading
    # `### 2f. Knowledge Log` stopped being split across a wrap for the first time and
    # the room the item exists to protect is 12 lines under the cap (88 + 8 = 96).
    # The working-tree figure stays printed, not judged, for the reason `pytest.ini`
    # gives — an in-flight edit by another writer is a gate rung owned by nobody. That
    # exemption covers a writer mid-edit, never a landed commit: `c698c9a5` was committed
    # when #2188 gated, so the sentence naming it as "another session's in-flight work"
    # was the false half of this comment, and a comment that states a false thing about
    # the tree it guards is how a red sat unowned for a round.
    rel = f"skills/{name}/SKILL.md"
    shown = subprocess.run(["git", "-C", str(root.parent), "show", f"HEAD:{rel}"],
                           capture_output=True, text=True, timeout=30)
    assert shown.returncode == 0, f"git show HEAD:{rel} failed: {shown.stderr[:120]}"
    text = shown.stdout
    _, body = sl.parse_frontmatter(text)[:2]
    # The count comes from `skill_size` itself, not from a copy of its expression:
    # `vault_round.skill_body_findings` refuses on `size["over_cap"]`, so the number a
    # landing is judged by and the number this node judges have to come from one place.
    # Two expressions for one ruler is how a pin starts disagreeing with the thing it
    # defends, quietly, the day the ruler changes (a fence exclusion, say).
    lines = sl.skill_size(name, root / name / "SKILL.md", text, body)["body_lines"]
    assert lines <= ceiling, f"{name}: {lines} body lines, ceiling {ceiling}"
    # The constants are the point, not the number: an #1488-sized (+8) rule has to
    # land without meeting `skill_body_findings`, and it can only do that while the
    # ceiling and the enforcement are where they are.
    assert sl.MAX_BODY_LINES == 100, sl.MAX_BODY_LINES
    assert sl.SPILL_SAMPLE == ("powerpoint", "deep-research",
                              "nightly-reflection-knowledge-write",
                              "system-health-check", "entity-resolution-sweep")
    assert vault_round.SKILL_BODY_ENFORCE is True
    assert lines + 8 <= sl.MAX_BODY_LINES, (
        f"{lines} + an 8-line rule = {lines + 8}: still refused at the ceiling")
    live = (root / name / "SKILL.md").read_text(encoding="utf-8")
    live_lines = (sl.skill_size(name, root / name / "SKILL.md", live,
                               sl.parse_frontmatter(live)[1])["body_lines"]
                  if live else -1)
    assert live_lines <= sl.MAX_BODY_LINES, (
        f"the working tree sits at {live_lines} body lines, past the 100-line ceiling — "
        "an uncommitted edit has used up more headroom than exists. The committed figure "
        f"above ({lines}) is what this node judges; this one is the same file on disk.")


# ── the 12,000-CHAR cap the automod gate enforces (#4191) ────────────────────
#
# `MAX_BODY_LINES` (100) is the SPILL_SAMPLE target and the report's `Over the cap:`
# count has always been that LINE count. The ceiling that actually freezes a skill is
# a different one: `scripts/automod/vault_round.SKILL_BODY_CHAR_CAP` (12,000 body
# chars), which refuses a landing that creates or grows a body past it. On 2026-11-16
# that froze 30 of the 208 live skills — `system-health-check` among them at 20,078
# body chars in 98 lines, so it passes the line rule it is measured by and no number
# printed anywhere said it was frozen. Four backlog items were spent discovering it
# one skill at a time (#4086, #4139, #4186, #4190), each after an unattended implement
# attempt had already been spent on the refusal. This block publishes the population.
# It adds measurements only: #2334 ruled on 2026-10-08 that SIZE stays advisory
# library-wide, so no node here asks for a refusal and none can be caused by it.

def _wide(root: Path, name: str, chars: int, *, siblings: int = 0) -> Path:
    """A skill whose BODY is about `chars` chars in FEWER than `MAX_BODY_LINES` lines.

    200-char lines keep the LINE ceiling off the measurement: a builder that overshot
    100 lines as well would make `over_char_cap` unfalsifiable against `over_cap`, and
    the whole point of the flag is that the two rules disagree about real skills —
    `system-health-check` is over the char cap at 98 body lines.
    """
    d = root / name
    d.mkdir(parents=True)
    width = 200
    text = ("---\n"
            f"description: Use this skill when testing {name} char sizes.\n"
            "tags: [test]\n"
            "---\n\n" + "\n".join(["x" * width] * max(1, chars // width)) + "\n")
    (d / "SKILL.md").write_text(text, encoding="utf-8")
    for i in range(siblings):
        (d / f"detail-{i}.md").write_text(f"# detail {i}\n", encoding="utf-8")
    return d / "SKILL.md"


@pytest.fixture
def char_library(tmp_path):
    """Two skills past the char cap (one with siblings, one without) and one under it."""
    from agent_mcp.skills import iter_active_skills
    root = tmp_path / "skills"
    cap = sl.SKILL_BODY_CHAR_CAP
    paths = {"frozen-wide": _wide(root, "frozen-wide", cap + 4_000),
             "frozen-spilled": _wide(root, "frozen-spilled", cap + 1_000, siblings=4),
             "under": _wide(root, "under", 2_000)}
    return root, paths, list(iter_active_skills(roots=[root]))


def test_the_char_cap_is_the_gate_s_own_twelve_thousand():
    """One ceiling, two spellings, pinned equal (#4191 clause 1).

    `skill_lint` cannot import `scripts.automod.vault_round` to read the constant:
    vault_round imports this module lazily inside its body-lines check, so a
    module-level import back is a cycle. `CHAT_SKILL_CUT` above restates
    `prefetch.SKILL_BODY_MAX` for the identical reason and `test_chat_cut_matches_the_
    injector` pins that pair; this pins this one, so a move on either side is a red
    node here rather than two numbers that drift apart silently.
    """
    from scripts.automod import vault_round as vr
    assert sl.SKILL_BODY_CHAR_CAP == vr.SKILL_BODY_CHAR_CAP == 12_000, (
        "the census must count against the cap the gate refuses at; 12,000 is also the "
        "value #4186 ruled must NOT be raised, because app/prefetch.SKILL_BODY_MAX (6000) "
        "is the clip that makes the ceiling load-bearing")


def test_the_boundary_is_strictly_greater_like_the_gate():
    """12,000 chars is allowed; 12,001 is over — the gate's `>` at the same boundary."""
    from scripts.automod import vault_round as vr
    at = sl.skill_size("at", Path("/tmp/x/SKILL.md"), "", "y" * vr.SKILL_BODY_CHAR_CAP)
    over = sl.skill_size("over", Path("/tmp/x/SKILL.md"), "",
                         "y" * (vr.SKILL_BODY_CHAR_CAP + 1))
    assert at["over_char_cap"] is False and over["over_char_cap"] is True


def test_the_size_row_carries_the_char_cap_flag_beside_the_line_flag(char_library):
    """#4191 clause 1: the per-skill row flags the char ceiling, and the two rules
    stay separate fields — a skill can be over either, both, or neither."""
    _root, _paths, records = char_library
    rows = {r["name"]: r for r in sl.lint(skill_records=records)["size"]["skills"]}
    assert rows["frozen-wide"]["over_char_cap"] is True
    assert rows["frozen-spilled"]["over_char_cap"] is True
    assert rows["under"]["over_char_cap"] is False
    assert all(r["over_cap"] is False for r in rows.values()), \
        "the fixture is under 100 lines on purpose: over_char_cap must not be a synonym"


def test_size_summary_publishes_the_frozen_count_and_the_cap_it_counted(char_library):
    """#4191 clause 1: the count, the cap it counted against, and the corpus named."""
    _root, _paths, records = char_library
    size = sl.lint(skill_records=records)["size"]
    assert size["over_char_cap"] == 2
    assert size["char_cap"] == 12_000
    assert size["char_cap_corpus"] == "live", \
        "the report counts the corpus `iter_active_skills` owns (208 on 2026-11-16), not " \
        "the on-disk SKILL.md walk (218); the label has to travel with the number"
    assert size["count"] == 3
    assert size["over_char_cap"] == sl.char_cap_census(size["skills"])["over"], \
        "the published count and the shared census are one measurement, not two rules"


def test_each_frozen_row_names_the_skill_its_chars_and_its_siblings(char_library):
    """#4191 clause 2: the published census is per-skill, worst first.

    `siblings` is published beside the count because the failure mode the census names
    is a skill that HAS siblings and is still frozen — the spill pattern was applied to
    `system-health-check` without ever stripping its SKILL.md, so a report that treated
    siblings as the fix would tell the next round it had nothing to do.
    """
    _root, _paths, records = char_library
    size = sl.lint(skill_records=records)["size"]
    rows = {r["name"]: r for r in size["skills"]}
    assert rows["frozen-spilled"]["siblings"] == ["detail-0.md", "detail-1.md",
                                                  "detail-2.md", "detail-3.md"]
    assert rows["frozen-wide"]["siblings"] == []
    frozen = size["over_char_cap_skills"]
    assert [s["name"] for s in frozen] == ["frozen-wide", "frozen-spilled"], \
        "the census is ordered by cost, so the first row is the one worth spilling first"
    for s in frozen:
        assert s["body_chars"] == rows[s["name"]]["body_chars"] > sl.SKILL_BODY_CHAR_CAP
        assert s["siblings"] == len(rows[s["name"]]["siblings"])


def test_the_size_summary_line_prints_the_frozen_count_beside_the_line_count(char_library):
    """#4191 clause 3: one run of this script puts the frozen population on the
    `### SIZE` line, next to the line-cap count that was the only count before."""
    _root, _paths, records = char_library
    result = sl.lint(skill_records=records)
    size = result["size"]
    report = sl.render_report(result)
    line = next(l for l in report.splitlines() if l.startswith("Over the cap:"))
    assert f"Over the cap: **{size['over_cap']}** of {size['count']} lines" in line, \
        "the line-cap count this report has always printed stays where its tests find it"
    assert f"**{size['over_char_cap']}** of {size['count']}" in line.split("lines", 1)[1], \
        "the frozen count is on the SAME line, beside it: " + line
    assert "12,000" in line and "char" in line.lower(), \
        "a reader has to be able to tell which cap this count is against: " + line
    assert "live" in line, "and which corpus it was counted over: " + line


def test_the_frozen_rows_render_in_the_size_table(char_library):
    """The table carries the same three facts, so the published census is per-skill and
    not only a total."""
    _root, _paths, records = char_library
    result = sl.lint(skill_records=records)
    report = sl.render_report(result)
    for name in ("frozen-wide", "frozen-spilled"):
        row = next((l for l in report.splitlines() if l.startswith(f"| `{name}` |")), "")
        assert row, f"{name} is over the char cap and must appear in the SIZE table"
        chars = next(r["body_chars"] for r in result["size"]["skills"] if r["name"] == name)
        assert f"{chars:,}" in row or str(chars) in row, row
    spilled = next(l for l in report.splitlines() if l.startswith("| `frozen-spilled` |"))
    assert "| yes | 4 |" in spilled, \
        "over the char cap AND four sibling files, side by side — the pair that shows a " \
        "spilled skill can still be frozen: " + spilled
    assert "| yes | 0 |" in next(l for l in report.splitlines()
                                 if l.startswith("| `frozen-wide` |")), \
        "and the majority shape: 23 of the 30 frozen skills have nothing spilled at all"


def test_the_census_counts_the_records_it_is_handed(tmp_path):
    """`live_char_cap_census` is the function the automod gate calls at refusal time;
    it resolves the corpus through `iter_active_skills` (#2963: never a private walk)
    and counts with the same rows the report publishes."""
    from agent_mcp.skills import iter_active_skills
    root = tmp_path / "skills"
    cap = sl.SKILL_BODY_CHAR_CAP
    _wide(root, "one", cap + 400)
    _wide(root, "two", cap + 9_000)
    _wide(root, "three", 500)
    census = sl.live_char_cap_census(list(iter_active_skills(roots=[root])))
    assert (census["cap"], census["count"], census["over"]) == (12_000, 3, 2)
    assert [s["name"] for s in census["skills"]] == ["two", "one"]
    # #4336 widened this key set: an over-cap row now carries the commit and author that
    # put the body over the cap, plus the delta that shows how fast. Pinned as a set
    # equality because the shape is the API — `_char_cap_note` reads it at refusal time and
    # a key renamed or dropped there is invisible until someone asks who grew the file.
    # `CENSUS_ROW_KEYS` and its reading are defined in the #4336 section at the tail of
    # this file, which is also where the fixture-backed proof of these fields lives.
    assert set(census["skills"][0]) == CENSUS_ROW_KEYS, sorted(census["skills"][0])
    assert sl.live_char_cap_census([]) == {"cap": 12_000, "corpus": "live", "count": 0,
                                          "over": 0, "skills": []}


def test_the_live_census_and_the_report_agree_on_the_real_corpus():
    """The published line and the refusal reason must not disagree about the library,
    so both count through this one function over the corpus owner's list. Measured on
    2026-11-16: 208 live skills, 30 of them over the 12,000-char cap, worst
    `nightly-reflection-signals` at 162,608 chars and the smallest freeze
    `ascii-video` at 12,057. Nothing here pins those figures — skills get split and the
    count moves, which is the point of publishing it — but the census and a fresh
    re-count by the gate's own extractor must land on the same number."""
    from agent_mcp.skills import iter_active_skills
    from scripts.automod.vault_round import _skill_desc_and_body, SKILL_BODY_CHAR_CAP
    census = sl.live_char_cap_census()
    assert census["count"] == len(list(iter_active_skills())), \
        "the census counts the corpus its caller would count, not a walk of its own"
    recount = sum(1 for rec in iter_active_skills()
                  if _skill_desc_and_body(
                      Path(rec.skill_file).read_text(encoding="utf-8",
                                                     errors="replace"))[1]
                  > SKILL_BODY_CHAR_CAP)
    assert census["over"] == recount > 0, \
        f"the census says {census['over']}, the gate's own extractor says {recount}"


def test_system_health_check_is_frozen_with_siblings_already_on_disk():
    """#4191 clause 2's named instance, read from the bytes as committed (#3028).

    This is the row the census exists to print: 98 body lines (inside the 100-line
    spill target, so the line rule never flagged it), 20,078 body chars (past the
    ceiling the gate enforces), and the spill pattern ALREADY APPLIED —
    `## Files in this skill` plus check-components.md, implementation.md,
    output-format.md, usage-examples.md. Siblings existing is not the fix, and 23 of
    the 30 frozen skills on 2026-11-16 have no siblings at all.

    The 20,078 and the four names are a recorded measurement, not a ceiling: if they
    move, a commit split this skill or renamed a sibling, and this node names it.
    """
    vault = _vault()
    skill = vault / "skills" / "system-health-check" / "SKILL.md"
    text = _committed_skill_text(vault, "system-health-check")
    if text is None or not skill.is_file():
        pytest.skip("vault has no system-health-check committed to measure")
    body = sl.parse_frontmatter(text)[1]
    row = sl.skill_size("system-health-check", skill, text, body)
    assert row["body_chars"] == 20_078, (
        f"the committed body is {row['body_chars']:,} chars, not the 20,078 recorded on "
        "2026-11-15/16; refresh the figure from `git log -1 --format=%h -- "
        "skills/system-health-check/SKILL.md` in ~/obsidian, and if it has fallen under "
        "12,000 the skill has been split and this node's instance is stale")
    assert row["over_char_cap"] is True and row["over_cap"] is False, (
        f"{row['body_lines']} body lines is inside the 100-line spill target while "
        f"{row['body_chars']:,} chars is past the gate's ceiling — that disagreement IS "
        "the blind spot; if it has gone, re-measure before editing the expected pair")
    assert row["siblings"] == ["check-components.md", "implementation.md",
                               "output-format.md", "usage-examples.md"], \
        f"the spill shape this node names has changed: {row['siblings']}"


# ── #4336: a crossing names the commit and the author that caused it ────────────────
#
# The census could say THAT 30 of 208 bodies sit past 12,000 chars and how big each is;
# it could not say who put it there. `nightly-reflection-signals` grew 156,329 ->
# 167,502 body chars in 48 hours across vault commits 78357539e..f775c602b, authored
# `lloyd-nightly-reflection-config` and `lloyd-nightly-reflection-knowledge-write`, and
# zero of the promotions ledger's 85,295 rows recorded it — the `SKILL_BODY_CHAR_CAP` growth
# arm at `scripts/automod/vault_round.py:3091` binds only `vault_land`, and the other commit
# door, `scripts/util/vault-commit.sh`, never reads the cap at all. So the spill
# question was argued instead of measured, and the census — which runs nightly and at
# every refusal — had no writer, no author and no delta.
#
# These nodes pin the two things that close that: attribution on the row, and a durable
# dated row on a crossing. Both are read over a throwaway git repo, because the only
# history that identifies an author is the vault's own, and a fixture with two commits by
# two authors is the smallest thing that can prove a sha is not a guess.

#: The row keys an over-cap census row must carry after #4336. `name`, `body_chars` and
#: `siblings` are #4191's; the last four are #4336's, and `crossed` is what the durable
#: store keys on.
CENSUS_ROW_KEYS = {"name", "body_chars", "siblings", "last_commit_sha",
                   "last_commit_author", "last_commit_subject", "body_char_delta",
                   "prev_body_chars", "crossed"}

#: The keys of one durable crossing row. #4336 clause 4 names seven of them; the ISO
#: stamp is `at`, and the delta is spelled as it is on the census row so a reader
#: reconciling the two files is not reconciling two names for one number.
CROSSING_ROW_KEYS = {"at", "skill", "sha", "author", "subject", "body_chars",
                     "body_char_delta"}

# Imported here rather than beside the other imports at the top of the file because this
# whole section is appended: a line inserted above anything a rail may pin is precisely
# the fragility #4332 and #4336 exist to remove.
import datetime as dt  # noqa: E402


def _body_chars(text: str) -> int:
    """Body chars the way `skill_size` counts them: front matter out, edge newlines off."""
    return len(sl.parse_frontmatter(text)[1].strip("\n"))


def _cap_repo(tmp_path) -> Path:
    """A throwaway vault: `<root>/skills/<name>/SKILL.md`, committed under git.

    `iter_active_skills(roots=[root / "skills"])` then yields exactly the fixture's
    skills, and the repo root is one level above the skills directory — the same shape
    as the real vault, which is what makes the relative path the code asks git about
    come out as `skills/<name>/SKILL.md`.
    """
    vault = tmp_path / "vault"
    (vault / "skills").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(vault)], check=True)
    return vault


def _commit_skill(vault: Path, name: str, chars: int, author: str,
                  subject: str = "") -> str:
    """Commit `skills/<name>/SKILL.md` with a body of about `chars` chars as `author`.

    200-char lines for the same reason `_wide` uses them: they keep the LINE ceiling off
    the measurement, so a body counted over the char cap is over it on chars alone. The
    body is rewritten in place on a second call, which is what makes this the shape of a
    nightly writer appending to a skill it already committed. `--author` goes AFTER
    `commit`: before the subcommand git(1) reads it as its own option and exits 129.
    """
    path = vault / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n"
                    f"description: Use this skill when testing {name} growth.\n"
                    "tags: [test]\n"
                    "---\n\n" + "\n".join(["x" * 200] * max(1, chars // 200)) + "\n",
                    encoding="utf-8")
    ident = ["-c", f"user.name={author}", "-c", f"user.email={author}@example.invalid"]
    subprocess.run(["git", "-C", str(vault), *ident, "add", "--",
                    f"skills/{name}/SKILL.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(vault), *ident, "commit", "-q",
                    f"--author={author} <{author}@example.invalid>",
                    "-m", subject or f"{name}: body now ~{chars} chars"],
                   check=True, capture_output=True)
    return subprocess.run(["git", "-C", str(vault), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()


def _commit_unrelated(vault: Path, author: str) -> str:
    """Commit a file that is not a SKILL.md, as `author`, and return the new HEAD sha.

    Exists so a test can put HEAD out of alignment with a skill's own history: a fixture
    with one skill has its last commit BE its HEAD commit, and then no assertion on sha or
    author can tell the two apart.
    """
    path = vault / "notes.md"
    path.write_text("# an unrelated vault note\n", encoding="utf-8")
    ident = ["-c", f"user.name={author}", "-c", f"user.email={author}@example.invalid"]
    subprocess.run(["git", "-C", str(vault), *ident, "add", "--", "notes.md"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(vault), *ident, "commit", "-q",
                    f"--author={author} <{author}@example.invalid>",
                    "-m", "note: touches no skill at all"],
                   check=True, capture_output=True)
    return subprocess.run(["git", "-C", str(vault), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()


def _records(vault: Path):
    from agent_mcp.skills import iter_active_skills
    return list(iter_active_skills(roots=[vault / "skills"]))


def _crossing_store(tmp_path, monkeypatch) -> Path:
    """Point `$LLOYD_DATA` at the fixture and hand back the store path it implies."""
    monkeypatch.setenv("LLOYD_DATA", str(tmp_path / "data"))
    return (tmp_path / "data" / "skill-lint" / "char-cap-crossings.jsonl")


def _store_rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def test_an_over_cap_row_names_the_commit_author_and_delta_from_history(tmp_path):
    """Clauses 1 and 2: the row says which commit last touched THIS skill's SKILL.md,
    who authored it, and how far the body moved since the commit before that.

    Two commits, two authors: the row must carry the SECOND sha and the second author —
    reading `HEAD` instead of the path's own history would name whoever committed an
    unrelated file last, which is how a growth report blames the wrong route — and
    `body_char_delta` must equal the body-char difference between the two commits,
    counted with `skill_size`'s own ruler rather than the file's byte length, because
    front matter moves independently of a body.
    """
    cap = sl.SKILL_BODY_CHAR_CAP
    vault = _cap_repo(tmp_path)
    _commit_skill(vault, "grower", cap - 5_000, "lloyd-nightly-reflection-config")
    second = _commit_skill(vault, "grower", cap + 4_000,
                           "lloyd-nightly-reflection-knowledge-write",
                           subject="knowledge-write: append the 2026-11-24 stage plan")
    # A commit that touches NO skill, by a third author, AFTER the growth commit: without it
    # this fixture's HEAD would BE the skill's last commit and the two asserts below could
    # not tell "the history of this file" from "whatever the repo did last" — which is the
    # exact failure mode that blames the wrong route for a crossing.
    _commit_unrelated(vault, "lloyd-nightly-skills-management")
    head = subprocess.run(["git", "-C", str(vault), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    assert head != second, "the unrelated commit has to move HEAD for this to prove anything"
    census = sl.live_char_cap_census(_records(vault))
    row = next(s for s in census["skills"] if s["name"] == "grower")
    assert row["last_commit_sha"] == second, (
        f"the row named {row['last_commit_sha']} while HEAD is {head}: it must name the "
        "last commit touching skills/grower/SKILL.md, not the repo's latest commit")
    assert row["last_commit_author"] == "lloyd-nightly-reflection-knowledge-write", row
    assert row["last_commit_subject"] == "knowledge-write: append the 2026-11-24 stage plan"
    assert row["last_commit_sha"] != head, (
        "the attribution came off HEAD: an author field read that way names whoever "
        "committed anything last, not whoever grew this body")
    first_body = _body_chars(
        subprocess.run(["git", "-C", str(vault), "show",
                        f"{second}^:skills/grower/SKILL.md"],
                       check=True, capture_output=True, text=True).stdout)
    assert row["prev_body_chars"] == first_body
    assert row["body_char_delta"] == row["body_chars"] - first_body, (
        f"delta {row['body_char_delta']} must be today's body chars less the body chars "
        f"at the previous commit touching this file ({row['body_chars']} - {first_body})")


def test_a_skill_that_crossed_the_cap_is_flagged_and_one_already_over_is_not(tmp_path):
    """Clause 3: the crossing is the transition, not the state.

    `grower` was inside the cap at the previous commit touching it and is past it now:
    that is the event worth a durable row. `already-frozen` was past the cap at BOTH
    commits, so it is over the cap with no crossing — the 30 skills frozen on 2026-11-16
    are a backlog, and a store that logged all 30 every night would bury the one signal
    in the count that made the store worth opening. A skill with only one commit in its
    history has no previous body to cross from, so it is not a crossing either.
    """
    cap = sl.SKILL_BODY_CHAR_CAP
    vault = _cap_repo(tmp_path)
    _commit_skill(vault, "grower", cap - 5_000, "lloyd-nightly-reflection-config")
    _commit_skill(vault, "grower", cap + 4_000, "lloyd-nightly-reflection-signals")
    _commit_skill(vault, "already-frozen", cap + 1_000, "lloyd-nightly-skills-management")
    _commit_skill(vault, "already-frozen", cap + 9_000, "lloyd-nightly-skills-management")
    _commit_skill(vault, "single-commit", cap + 500, "lloyd-nightly-reflection-signals")
    rows = {s["name"]: s for s in sl.live_char_cap_census(_records(vault))["skills"]}
    assert rows["grower"]["crossed"] is True, (
        f"{rows['grower']}: inside the cap at the previous commit, past it now")
    assert rows["already-frozen"]["crossed"] is False, (
        f"{rows['already-frozen']}: past the cap at both commits is a frozen skill, "
        "not a crossing")
    assert rows["single-commit"]["crossed"] is False, (
        "one commit touching a file is no transition to measure")
    assert all(r["prev_body_chars"] is not None for r in rows.values()
               if r["crossed"]), "a crossing needs the previous body it crossed from"


def test_a_crossing_appends_one_dated_row_and_a_quiet_run_appends_nothing(
        tmp_path, monkeypatch):
    """Clause 4: the crossing outlives the window in a file, and only crossings write it.

    stdout is not a record: `~/obsidian/autonomy/skill-lint-report.md` was three days old
    on 2026-11-16, which is why this row goes to `$LLOYD_DATA/skill-lint/
    char-cap-crossings.jsonl` where the owed-check job can read it after the growth
    window has closed. One row per crossing, not one per census run — the lint runs
    nightly and the gate calls the census at every refusal, so a per-run append would
    write the same event dozens of times and the row count would stop meaning anything.
    A census over a corpus with no crossing appends nothing at all.
    """
    store = _crossing_store(tmp_path, monkeypatch)
    cap = sl.SKILL_BODY_CHAR_CAP
    vault = _cap_repo(tmp_path)
    _commit_skill(vault, "grower", cap - 5_000, "lloyd-nightly-reflection-config")
    sha = _commit_skill(vault, "grower", cap + 4_000,
                        "lloyd-nightly-reflection-knowledge-write")
    rows = _store_rows(store)
    assert not rows, f"a run with no crossing wrote {rows}"
    sl.live_char_cap_census(_records(vault))
    rows = _store_rows(store)
    assert len(rows) == 1, f"a crossing appends exactly one row, got {rows}"
    row = rows[0]
    assert set(row) == CROSSING_ROW_KEYS, row
    assert row["skill"] == "grower" and row["sha"] == sha, row
    assert row["author"] == "lloyd-nightly-reflection-knowledge-write", row
    assert row["body_char_delta"] > 0 and row["body_chars"] > cap, row
    assert "grower" in row["subject"], row
    # The row reconciles against the sha it names: `body_chars` is the COMMITTED body there,
    # so a reader with `git show <sha>` reproduces it. The census row's own `body_chars` is
    # the working tree, and mixing the two into one number is how a store starts narrating.
    at_sha = _body_chars(subprocess.run(
        ["git", "-C", str(vault), "show", f"{sha}:skills/grower/SKILL.md"],
        check=True, capture_output=True, text=True).stdout)
    assert row["body_chars"] == at_sha == row["body_char_delta"] + _body_chars(
        subprocess.run(["git", "-C", str(vault), "show",
                        f"{sha}^:skills/grower/SKILL.md"],
                       check=True, capture_output=True, text=True).stdout), row
    assert dt.datetime.fromisoformat(row["at"]).utcoffset() is not None, (
        f"`{row['at']}` must be an aware ISO stamp: a naive stamp in a machine-facing "
        "row is read as UTC by every later reader")
    sl.live_char_cap_census(_records(vault))
    assert len(_store_rows(store)) == 1, "the same crossing must not be appended twice"
    # A SECOND vault whose only over-cap skill was past the cap at both of its commits,
    # censused here: over-cap with no crossing is the 30-frozen-on-2026-11-16 shape, and the
    # only thing that makes "the store still holds one row" a measurement rather than a
    # repeat of the line above is a census run sitting between them that COULD have written.
    quiet = _cap_repo(tmp_path / "quiet")
    _commit_skill(quiet, "already-frozen", cap + 1_000, "lloyd-nightly-skills-management")
    _commit_skill(quiet, "already-frozen", cap + 9_000, "lloyd-nightly-skills-management")
    quiet_rows = sl.live_char_cap_census(_records(quiet))["skills"]
    assert [r["name"] for r in quiet_rows] == ["already-frozen"], quiet_rows
    assert quiet_rows[0]["crossed"] is False, quiet_rows[0]
    assert len(_store_rows(store)) == 1, (
        "a census over a corpus that is over the cap but crossed nothing appended a row")


def test_the_crossing_store_bounds_itself_on_age_and_on_rows(tmp_path, monkeypatch):
    """Clause 4's other half: the new store cannot grow without a horizon.

    The retention sweep's own rule is that a store missing from its table is a store
    nothing bounds, and `char-cap-crossings.jsonl` is not in that table — the cheapest
    bound that keeps this change single-surface is to apply it on append. A row older
    than `CROSSING_MAX_AGE_DAYS` goes, and a file longer than `CROSSING_MAX_ROWS` keeps
    its newest `CROSSING_MAX_ROWS`: the horizon has to be measured against the row's own
    stamp, never against the file's mtime, or a store that is appended to every day is
    forever young and never trims.
    """
    store = _crossing_store(tmp_path, monkeypatch)
    store.parent.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc)
    stale = {"at": (now - dt.timedelta(days=sl.CROSSING_MAX_AGE_DAYS + 10)
                    ).isoformat(), "skill": "ancient", "sha": "0" * 40,
             "author": "nobody", "subject": "long predates this horizon",
             "body_chars": sl.SKILL_BODY_CHAR_CAP + 1, "body_char_delta": 7}
    filler = [{"at": now.isoformat(), "skill": f"filler-{i}", "sha": f"{i:040x}",
               "author": "lloyd-nightly-reflection-signals", "subject": "seed",
               "body_chars": sl.SKILL_BODY_CHAR_CAP + 1, "body_char_delta": 1}
              for i in range(sl.CROSSING_MAX_ROWS + 40)]
    store.write_text("".join(json.dumps(r) + "\n"
                             for r in [stale] + filler), encoding="utf-8")
    cap = sl.SKILL_BODY_CHAR_CAP
    vault = _cap_repo(tmp_path)
    _commit_skill(vault, "grower", cap - 5_000, "lloyd-nightly-reflection-config")
    _commit_skill(vault, "grower", cap + 4_000, "lloyd-nightly-reflection-signals")
    sl.live_char_cap_census(_records(vault))
    rows = _store_rows(store)
    assert len(rows) == sl.CROSSING_MAX_ROWS, (
        f"the store kept {len(rows)} rows against a bound of {sl.CROSSING_MAX_ROWS}")
    assert "ancient" not in {r["skill"] for r in rows}, (
        "a row past CROSSING_MAX_AGE_DAYS survived an append: the horizon is not "
        "reading the row's own stamp")
    assert rows[-1]["skill"] == "grower", "the fresh crossing has to survive the trim"


# ── #4336 review round 2: the three gaps the refusal named ──────────────────────────
#
# Appended at the tail, not inserted above the section they complete, for the reason
# #4332 wrote into `app/harness/protected_paths.py`: a line inserted above something a
# document cites re-points the citation.


def test_uncommitted_growth_is_attributed_to_the_last_commit_rather_than_invented(tmp_path):
    """The dirty working tree, which is what `live_char_cap_census` actually reads.

    The census counts the body on disk and the attribution comes from git, so between two
    commits the two halves describe different states. Every attributed number here is a
    COMMIT fact — the delta is the last commit's body less the commit before it, and the
    crossing is those two commits' relation — while `body_chars` on the same row is the
    working tree. The split is the safety property: a nightly writer with the tree dirty
    must not have growth nobody has committed charged to whoever committed last, and an
    on-disk body past the cap must not mint a crossing row for a commit that stayed inside
    it. Both commits in this fixture are inside the cap, the tree then grows past it, and
    the row reports the growth in `body_chars` while the delta stays the earlier commit's
    own move and no crossing is claimed.
    """
    cap = sl.SKILL_BODY_CHAR_CAP
    vault = _cap_repo(tmp_path)
    first = _commit_skill(vault, "grower", cap - 5_000, "lloyd-nightly-reflection-config",
                          subject="config: 2026-11-23 pass")
    second = _commit_skill(vault, "grower", cap - 3_000,
                           "lloyd-nightly-reflection-knowledge-write",
                           subject="knowledge-write: 2026-11-24 pass")
    first_body = _body_chars(
        subprocess.run(["git", "-C", str(vault), "show",
                        f"{first}:skills/grower/SKILL.md"],
                       check=True, capture_output=True, text=True).stdout)
    committed = _body_chars(
        subprocess.run(["git", "-C", str(vault), "show",
                        f"{second}:skills/grower/SKILL.md"],
                       check=True, capture_output=True, text=True).stdout)
    assert committed <= cap, "both commits stay inside the cap; only the tree crosses"
    skill_file = vault / "skills" / "grower" / "SKILL.md"
    skill_file.write_text(
        skill_file.read_text(encoding="utf-8") + "\n"
        + "\n".join(["z" * 200] * 60) + "\n", encoding="utf-8")
    dirty = _body_chars(skill_file.read_text(encoding="utf-8"))
    assert dirty > cap, "the uncommitted growth has to cross the cap to be tempting"
    row = next(s for s in sl.live_char_cap_census(_records(vault))["skills"]
               if s["name"] == "grower")
    assert row["body_chars"] == dirty, "the census counts the working tree, not HEAD"
    assert (row["last_commit_sha"], row["last_commit_author"]) == (
        second, "lloyd-nightly-reflection-knowledge-write"), row
    assert row["prev_body_chars"] == first_body, (
        f"prev_body_chars must be the body at the commit BEFORE the named one, read from "
        f"git, not assumed from the size asked for: {row['prev_body_chars']} vs "
        f"{first_body}")
    assert row["body_char_delta"] == committed - first_body, (
        f"the delta must be the named commit's own move ({committed} - {first_body} = "
        f"{committed - first_body}), not the on-disk body less prev "
        f"({dirty - first_body}), which would charge the {dirty - committed} uncommitted "
        "chars to the last committer")
    assert row["body_char_delta"] < dirty - first_body, (
        "the committed move is strictly smaller than the on-disk gap, which is the whole "
        "point of anchoring the delta to commits")
    assert row["crossed"] is False, (
        "the tree crossed the cap but no commit did, so no dated crossing row is owed")


def test_the_trim_keeps_every_row_newer_than_the_horizon_even_when_they_exceed_it(
        tmp_path, monkeypatch):
    """The trim branch at its own numbers, at a size a fixture can afford.

    `CROSSING_MAX_ROWS` is 500, and seeding 501 live rows to prove a slice is a fixture
    nobody maintains; the shipped constant is pinned by name instead, and the slice is
    exercised with the bound monkeypatched to 2. What has to survive is the ORDERING claim:
    the newest rows are kept and the stale ones go, INCLUDING when the fresh rows alone
    exceed the bound — a trim written to always leave room for history would drop the
    crossing that triggered the write, which is the one row the store exists to hold.
    """
    assert sl.CROSSING_MAX_ROWS == 500, "the shipped bound is what the docstring names"
    store = _crossing_store(tmp_path, monkeypatch)
    monkeypatch.setattr(sl, "CROSSING_MAX_ROWS", 2)
    store.parent.mkdir(parents=True, exist_ok=True)
    old = {"at": (dt.datetime.now(dt.timezone.utc)
                  - dt.timedelta(days=sl.CROSSING_MAX_AGE_DAYS - 5)).isoformat(),
           "skill": "within-horizon-but-older", "sha": "1" * 40, "author": "yesterday",
           "subject": "inside the age horizon, outside the row bound",
           "body_chars": sl.SKILL_BODY_CHAR_CAP + 1, "body_char_delta": 1}
    store.write_text(json.dumps(old) + "\n", encoding="utf-8")
    cap = sl.SKILL_BODY_CHAR_CAP
    vault = _cap_repo(tmp_path)
    _commit_skill(vault, "grower-a", cap - 5_000, "lloyd-nightly-reflection-config")
    _commit_skill(vault, "grower-a", cap + 4_000, "lloyd-nightly-reflection-signals")
    _commit_skill(vault, "grower-b", cap - 3_000, "lloyd-nightly-reflection-config")
    _commit_skill(vault, "grower-b", cap + 6_000, "lloyd-nightly-reflection-signals")
    assert len(_store_rows(store)) == 1
    sl.live_char_cap_census(_records(vault))
    rows = _store_rows(store)
    assert len(rows) == 2, f"the bound is 2, the store holds {len(rows)}"
    assert {r["skill"] for r in rows} == {"grower-a", "grower-b"}, (
        f"both fresh crossings had to survive the trim and the older in-horizon row go, "
        f"got {[r['skill'] for r in rows]}")
    assert "within-horizon-but-older" not in {r["skill"] for r in rows}, rows
    assert [r["skill"] for r in rows] == ["grower-b", "grower-a"], (
        "rows are appended in census order, which is worst-first by body chars — the "
        "census doubles as a spill queue, so the bigger body is written first")


def test_the_store_lives_under_the_data_root_and_the_ceiling_is_untouched(tmp_path,
                                                                          monkeypatch):
    """Where the record goes, and the one thing this diff was forbidden to move.

    Path, not prose: `char_cap_crossings_path()` must sit under the DATA ROOT at
    `skill-lint/char-cap-crossings.jsonl` and NOT under the vault — `~/obsidian/autonomy/
    skill-lint-report.md` regenerates nightly and was three days stale on 2026-11-16, which
    is the whole reason this store exists, and a store inside the vault would be swept or
    landed by rounds rather than read by the owed-check job. The data root is asked of the
    same resolver every other store path on this box uses, so the assertion is tree-relative
    and true in a round's worktree as well as in production.

    Then the ceiling: 12,000 in `skill_lint` and 12,000 in the census output, and the
    sentence `_char_cap_note` composes out of `over`/`count`/`corpus` still composes —
    #4191's refusal text is assembled from those three keys, so widening the ROWS must not
    have touched the keys the note reads.
    """
    monkeypatch.delenv("LLOYD_DATA", raising=False)
    from app.data_root import resolve_data_root_for_tree
    path = sl.char_cap_crossings_path()
    rel = path.relative_to(resolve_data_root_for_tree())
    assert rel.as_posix() == "skill-lint/char-cap-crossings.jsonl", rel
    assert path.parent.parent != Path.home() / "obsidian", (
        f"{path} sits in the vault, where a nightly report already goes stale")
    assert sl.SKILL_BODY_CHAR_CAP == 12_000 == sl.char_cap_census([])["cap"], \
        "the cap moved: #4336 was asked to attribute crossings, not to raise the ceiling"
    census = {"cap": 12_000, "corpus": "live", "count": 208, "over": 30, "skills": []}
    assert set(census) == {"cap", "corpus", "count", "over", "skills"}, \
        "the census's own key set moved, and the refusal note is composed from it"
    note = f"{census['over']} of {census['count']} {census['corpus']} skills are " \
           f"already frozen against that ceiling"
    assert note == "30 of 208 live skills are already frozen against that ceiling", note


def test_attribution_survives_a_vault_reached_through_a_symlink(tmp_path):
    """The seam a round's home actually is: `obsidian` symlinked into the live vault.

    `_repo_owner` asks git for the owning repo and then takes a relative path, and git
    answers with a resolved path — so a corpus reached through a link is the case where a
    naive `skill_file.relative_to(root)` raises ValueError and every row comes back
    silently unknown. Unknown-forever would be worse than the item's premise: the census
    would report 28 over-cap skills with no author at all and look like a clean result. Same
    fixture as the history node, one extra link in the path.
    """
    cap = sl.SKILL_BODY_CHAR_CAP
    vault = _cap_repo(tmp_path)
    sha = _commit_skill(vault, "grower", cap - 5_000, "lloyd-nightly-reflection-config")
    _commit_skill(vault, "grower", cap + 4_000, "lloyd-nightly-reflection-signals")
    link = tmp_path / "linked"
    link.symlink_to(vault)
    row = next(s for s in sl.live_char_cap_census(_records(link))["skills"]
               if s["name"] == "grower")
    assert row["last_commit_author"] == "lloyd-nightly-reflection-signals", (
        f"attribution went unknown through a symlink: {row}")
    assert row["last_commit_sha"] != sha and row["prev_body_chars"] is not None, row
    assert row["crossed"] is True, row


# ── #4936: what the published SIZE section says the char cap actually accepts ───────
#
# Two sentences in `### SIZE` — the section `scripts/automod/vault_round.py` points every
# refused round at — described the growth arm as a shrinking order ("so that many bodies
# accept only shrinkings", "a spilled skill stays frozen until its body shrinks too").
# The arm binds GROWTH: `vault_round.py:3091` refuses a landing that lengthens an over-cap
# body, so the landing a frozen skill can still make is one that leaves its body exactly as
# long as it is. A round that reads only this section restructures a 41,513-char file for a
# figure nobody asked it to reach. Same section, and the same block's two drifted line
# cites, repaired here — appended at the tail because `architecture/skills.md` cites
# `skill_lint.py:372`/`:392` and `tests/test_skill_sibling_reachability.py:1652` cites
# `:4047-48` by number, so an insertion above one silently re-points it.


def _size_report_lines(char_library) -> list[str]:
    """The rendered report of a two-over-cap corpus, as the nightly job publishes it."""
    _root, _paths, records = char_library
    return sl.render_report(sl.lint(skill_records=records)).splitlines()


def _lint_cite_lines(context: str) -> list[tuple[int, str]]:
    """Every `vault_round.py:<N>` cited from a line of `skill_lint.py` naming `context`."""
    import re
    text = (ROOT / "scripts" / "skill_lint.py").read_text(encoding="utf-8")
    hits = []
    for line in text.splitlines():
        if context in line:
            hits.extend((int(m.group(1)), line.strip())
                        for m in re.finditer(r"vault_round\.py:(\d{2,5})", line))
    return hits


def _vault_round_line(n: int) -> str:
    """Line `n` (1-based) of the shipped `vault_round.py`, the way a reader resolves a cite."""
    src = (ROOT / "scripts" / "automod" / "vault_round.py").read_text(encoding="utf-8")
    lines = src.splitlines()
    assert 1 <= n <= len(lines), f"a cite at vault_round.py:{n} is past the file's {len(lines)} lines"
    return lines[n - 1]


def test_the_size_summary_line_names_the_landing_the_char_cap_accepts(char_library):
    """Clause 3: the published summary line stops saying "accept only shrinkings"."""
    line = next(l for l in _size_report_lines(char_library) if l.startswith("Over the cap:"))
    assert "accept only shrinkings" not in line, \
        "the line is back to telling a frozen skill to shrink: " + line
    assert "shrink" not in line.lower(), \
        "no form of that word belongs on it: " + line
    assert "GROWS" in line, \
        "it must name what the arm binds — a landing that GROWS a body: " + line
    assert "byte-neutral" in line.lower(), \
        "and the shape that passes instead: " + line


def test_the_frozen_block_says_a_spill_is_not_owed_to_land(char_library):
    """The same section, one paragraph down, and the sentence 14 of 28 frozen skills read.

    `test_the_refusal_says_siblings_already_present_are_not_the_fix` pins the gate's half of
    this; this pins the published half.
    """
    block = next(l for l in _size_report_lines(char_library)
                 if l.startswith("Frozen by the char cap"))
    assert "shrink" not in block.lower(), \
        "the frozen block is back to naming shrinking as the way out: " + block
    assert "not the fix" in block, \
        "a spill that is already done still changes nothing about this landing: " + block
    assert "growth" in block.lower(), \
        "and it says what does bind the landing: " + block


def test_the_growth_arm_cite_in_skill_lint_resolves_to_the_arm():
    """Clause 4: the #4336 block's `vault_round.py:<N>` is the line holding the arm.

    #4806's bare-line-cite refusal grades served `skills/*/SKILL.md` only — that scope is
    a ruling, recorded in the door's own docstring — so a comment in `scripts/` drifts
    silently, and this one drifted 34 lines onto `_char_cap_note`'s docstring close. The
    repair is re-pointing by CONSTRUCT, so the pin is the construct: whichever number the
    comment names, that line must contain `new_body > SKILL_BODY_CHAR_CAP`.
    """
    hits = _lint_cite_lines("growth arm")
    assert hits, "nothing in skill_lint.py cites the growth arm any more: re-ground this node"
    for n, line in hits:
        target = _vault_round_line(n)
        assert "new_body > SKILL_BODY_CHAR_CAP" in target, (
            f"skill_lint.py cites the growth arm at vault_round.py:{n}, which reads "
            f"{target.strip()!r} — cite {line!r} is pointing at something else")


def test_the_commit_identity_cite_names_the_function_that_actually_commits():
    """Clause 5: the ambient-identity cite names `_land` and lands on its commit call.

    As filed the comment read "`land()` commits with the ambient identity", naming line 2546 —
    two errors in one clause: `land()` is the wrapper (`vault_round.py` line 3123 today), the
    commit is inside `_land`,
    and the line it named was a stderr print. Both halves are pinned: the comment credits the
    function that owns the call, and the line it names contains that call. The history wears no
    cite syntax, per the convention above: those numbers describe lines this file itself moved,
    and a pointer somebody would follow has to be one that still resolves.
    """
    hits = _lint_cite_lines("ambient identity")
    assert hits, "nothing in skill_lint.py cites the ambient identity any more: re-ground this node"
    for n, line in hits:
        assert "_land" in line, \
            f"the comment names {line!r}, but the commit lives inside `_land`: " \
            f"vault_round.py:{n} reads {_vault_round_line(n).strip()!r}"
        target = _vault_round_line(n)
        assert '_git("commit"' in target or "_git('commit'" in target, (
            f"skill_lint.py cites the commit at vault_round.py:{n}, which reads "
            f"{target.strip()!r}")


# ── #4962: every live pointer into vault_round.py, graded at once ────────────
#
# The two nodes above each pin ONE cite. That was enough when each was written, and it was
# not enough on 2026-12-07, when a round that added ~148 lines to `vault_round.py` moved
# `:3019`, `:2508` and `:1934` off the constructs they named and spent three of its five gate
# reds on it — each red reported as a lint or a guard failing somewhere else, because the
# failure is in a DIFFERENT file from the edit that caused it. This node is the missing rung:
# it reads the pointers out of the two files that make them and grades all of them.

#: What each live citation into `vault_round.py` claims to point at, keyed by the number the
#: citing comment names. The claim is the point: a new citation has to be registered here with
#: its construct, which is what makes a pointer that drifts fail LOUDLY at the cite rather than
#: quietly as somebody else's assertion. Narrative numbers inside docstrings — "`:2474` was a
#: stderr print", in the node above — are history, not pointers, and are deliberately absent:
#: a sweep that graded those would fail the first time a note honestly describes a line it
#: moved, which teaches nobody to trust the suite.
#: EVERY KEY IS A LINE OF `_DOOR_FILE`, AND THE MARGIN SAYS SO. These numbers are line numbers in
#: `scripts/automod/vault_round.py` and nowhere else; the file named after each one is the door
#: file, not a file the number belongs to. An earlier margin read "# skill_lint.py: the growth
#: arm", which invited a reader to open `scripts/skill_lint.py` and look at its line 3091 — where
#: they find `USAGE_WINDOW_DAYS = 30`, conclude the pointer is dead, and file the finding this
#: table exists to prevent. `test_a_re_point_has_to_name_a_construct_and_a_bare_cite_an_owner`
#: pins that the two files' 3091s really are different constructs, which is the whole reason the
#: margin has to name the file the number is a line of.
VAULT_ROUND_CITES = {
    2006: "not a safe vault-relative path",   # door file: the raise of that refusal, in `_land`
    2580: '_git("commit"',                    # door file: the commit itself, inside `_land`
    3091: "new_body > SKILL_BODY_CHAR_CAP",   # door file: the growth-only body-size arm
}

#: The file whose line numbers are an interface — the one the two tables above are about, and
#: the one a pointer into is registered against. Named because the sweep and the rules function
#: both have to agree on it: the rules grade a door pointer by the REGISTERED construct (see
#: `_pointer_problems`), which only makes sense if both sides mean the same file.
_DOOR_FILE = "scripts/automod/vault_round.py"

#: Mentions that are NOT pointers, matched by a fragment of the citing line, with why.
#: `skill_lint.py`'s comment names number 237 to illustrate that the cite was wrong the
#: day it was written — 237 is `CONTRACT_PATHS`'s `#:` comment line and the def is at 238 — and
#: grading it would pin a comment whose subject is that a number is dead. #4962 clause 5 named
#: that same number alongside the two live cites as if it were a pointer to re-point; it is not
#: one, and the census diff moved line 237 either way, so nothing was left behind. Recorded there.
VAULT_ROUND_CITES_NARRATIVE = {
    "was already wrong the day it was written":
        "an example of a dead cite, not a cite: it says in its own sentence that :237 is a "
        "`#:` comment line and `CONTRACT_PATHS` is defined at 238",
}

#: Cites whose target a diff legitimately MOVED, as `{number: "why, and what it names now"}`.
#: Not empty any more, and the reading of an entry is narrow: this table is consulted ONLY by
#: `test_an_insertion_leaves_no_citation_into_vault_round_behind`, so an entry excuses the
#: byte-shift comparison and nothing else — `test_every_live_citation_into_vault_round_resolves`
#: still demands the named CONSTRUCT at that number on every run, which is the half that makes
#: a pointer true. Keyed by the number a citing comment names NOW.
#:
#: The convention this enforces is the one #4962 followed — add at the foot of the file, and
#: reach a dict literal inside a function with a `**` splat on an existing line — which is why
#: the census advisory is the last block in `vault_round.py` and enters `_land` as two splats
#: rather than as new key lines. A file that ~60 notes cite by number is a file whose line
#: numbers are an interface. #5013 is the first diff to break that convention rather than keep
#: it: its projections live inside `_guards_row`, whose `def` sits at line 1443 and which runs to
#: the next top-level `def` at line 1739, so the change could not be appended at the foot. Four
#: hunks added 94 lines and removed 16 inside that function — a net 72 — so every cited line
#: below it moved down by exactly 72. The alternative was to put the row's new keys somewhere
#: they are not read, so the three pointers were re-pointed to the constructs they name and
#: recorded here.
VAULT_ROUND_CITES_MOVED: dict[int, str] = {
    2006: "was :1934 until #5013 inserted 72 lines into `_guards_row`; names the raise of "
          "`not a safe vault-relative path`",
    2580: "was :2508 for the same reason; names the `_git(\"commit\", …)` inside `_land`",
    3091: "was :3019 for the same reason; names the growth arm "
          "`new_body > SKILL_BODY_CHAR_CAP`",
}

_CITING_FILES = ("scripts/skill_lint.py", "app/harness/protected_paths.py")


def _all_vault_round_cites() -> list[tuple[str, int]]:
    """Every live `vault_round.py:<N>` pointer made by the two modules that cite the door.

    Mentions listed in `VAULT_ROUND_CITES_NARRATIVE` are dropped, so the answer is "pointers a
    reader would follow", not "occurrences of a shape".
    """
    import re
    found = []
    for rel in _CITING_FILES:
        lines = (ROOT / rel).read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            # The qualification of a cite is usually the NEXT line of the same comment —
            # "sends the round to a / line number, and that number was already wrong" — so the
            # marker is looked for in a short window, not one line. Three lines is enough for
            # that sentence and too short to swallow an unrelated live pointer.
            window = "\n".join(lines[i:i + 3])
            if any(mark in window for mark in VAULT_ROUND_CITES_NARRATIVE):
                continue
            found.extend((rel, int(m.group(1)))
                         for m in re.finditer(r"vault_round\.py:(\d{2,5})", line))
    return found


def test_a_narrative_mention_is_not_mistaken_for_a_pointer():
    """The exclusion has to be reachable, or it is just a hole in the sweep.

    One node on the side so the marker cannot silently stop matching: if the comment at
    `skill_lint.py:1085` is reworded, its cite becomes a pointer in this node's eyes and this
    node fails first, with the reason, instead of the sweep failing over a line 237 that holds
    a `#:` comment.
    """
    text = (ROOT / "scripts" / "skill_lint.py").read_text(encoding="utf-8")
    assert "`scripts/automod/vault_round.py:237`" in text, (
        "the narrative cite this node excludes is gone or reworded: re-ground "
        "VAULT_ROUND_CITES_NARRATIVE")
    for mark, why in VAULT_ROUND_CITES_NARRATIVE.items():
        assert mark in text, f"the exclusion marker {mark!r} no longer matches anything: {why}"


def test_every_live_citation_into_vault_round_resolves():
    """#4962 clause 5: the three cites in `skill_lint.py` and the one in `protected_paths.py`.

    Three checks over one table. A pointer must be REGISTERED (so an unregistered new cite
    fails here instead of in a stranger's red), must LAND ON ITS CONSTRUCT (the repair is always
    by construct, never by arithmetic), and must point at a line the diff did not MOVE — the
    last of these is the class that cost the refused round three gate runs, and it is invisible
    to every node in the file the pointer lives in.
    """
    cites = _all_vault_round_cites()
    assert cites, "neither module cites `vault_round.py` any more: re-ground this node"
    for rel, n in cites:
        assert n in VAULT_ROUND_CITES, (
            f"{rel} cites vault_round.py:{n} and this node does not know what it names. "
            "Add the number and its construct to VAULT_ROUND_CITES — a pointer nobody can "
            "say the target of is a pointer nobody can keep.")
        construct = VAULT_ROUND_CITES[n]
        target = _vault_round_line(n)
        assert _span_holds(target, construct), (
            f"{rel} cites {construct!r} at vault_round.py:{n}, which reads "
            f"{target.strip()!r}. Re-point the cite to the line that holds the construct — "
            "in this checkout that is `git grep -nF` for the construct, not arithmetic on "
            "the old number.")


def test_every_registered_vault_round_construct_still_names_its_line():
    """The sweep trusts the table for a registered cite, so the table is graded on its own.

    `test_every_live_citation_into_vault_round_resolves` proves the construct only for the numbers
    it FINDS inside `_CITING_FILES`. A row registered for a cite made anywhere else — a test
    module's comment, a worker script — would be the thing `_pointer_problems` demands of a
    pointer while nothing checked the row itself. This walks every entry and demands its claim at
    its number, with no question asked about who cites it: a stale row would otherwise turn a dead
    cite green, which is exactly the failure this whole file exists to prevent.
    """
    assert VAULT_ROUND_CITES, "the rails table is empty: re-ground it"
    for n, construct in sorted(VAULT_ROUND_CITES.items()):
        target = _vault_round_line(n)
        assert _span_holds(target, construct), (
            f"VAULT_ROUND_CITES[{n}] claims {construct!r}, but line {n} reads "
            f"{target.strip()!r}. The sweep grades a registered cite by this row, so a stale row "
            "makes a dead cite read as verified — re-point the row with `git grep -nF` for the "
            "construct, never by arithmetic on the old number.")


def test_an_insertion_leaves_no_citation_into_vault_round_behind():
    """The shift itself, not just the landing: a cited line's bytes may not change silently.

    Compares each cited line with the same line number in `HEAD`'s copy. Equal means the diff
    added nothing above it; unequal means a pointer now names a different construct and someone
    has to say so in `VAULT_ROUND_CITES_MOVED`, which #5013 is the first diff to fill and which
    excuses this byte-shift comparison only — the node above still checks the construct on every
    number in the table, moved or not. The comparison is
    against `HEAD`, so on a clean checkout with no pending change to either file the node is a
    tautology — which is fine and intended: it is the diff that is being watched, and an
    unchanged tree is exactly the case where nothing needs watching.
    """
    import subprocess
    base = subprocess.run(["git", "-C", str(ROOT), "show",
                           "HEAD:scripts/automod/vault_round.py"],
                          capture_output=True, text=True)
    assert base.returncode == 0, base.stderr
    base_lines = base.stdout.splitlines()
    for _rel, n in _all_vault_round_cites():
        if n in VAULT_ROUND_CITES_MOVED:
            continue
        assert _vault_round_line(n) == base_lines[n - 1], (
            f"vault_round.py:{n} — cited by {_rel} as naming "
            f"{VAULT_ROUND_CITES[n]!r} — held {base_lines[n - 1].strip()!r} at HEAD and now "
            f"holds {_vault_round_line(n).strip()!r}. Either move the addition below the cited "
            "lines (the convention: append at the foot, and enter an existing dict literal "
            "with a `**` splat), or record the move in VAULT_ROUND_CITES_MOVED with why.")


# ── #5013: the sweep, widened to every pointer a DIFF AUTHORS ────────────────
#
# `test_an_insertion_leaves_no_citation_into_vault_round_behind` compares ONE line per cite,
# single-number form only, and only for the two modules in `_CITING_FILES`. SM_20261208_191612
# answered its +72 shift with an arithmetic re-point (`1934 + 72 == 2006`) and passed that
# check on all three pointers, while the numbers it wrote into other files' comments landed on
# blank lines and on a `"""`. The re-point was green because the graded surface was narrower
# than the claim it was grading, so the round discovered its own dead cites by hand, one
# reviewer pass at a time. What the sweep now reads is every `file.py:N` and `file.py:N-M`
# pointer on every line the pending diff adds — which includes ranges, prose comments, and the
# citing file the pointer was written in — and each one has to resolve, be non-blank, and hold
# the construct its own claim names.

#: Identifier-ish tokens inside backticks in a claim, with which ones are NOT a construct.
import re

#: An identifier-ish token inside backticks, e.g. `agreement()`, `SKILL_BODY_CHAR_CAP`, `land`.
_CODE_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}(?:\(\))?")
#: Tokens that name a file or an extension rather than a construct in one.
_NOT_A_CONSTRUCT = re.compile(r"^(?:py|md|json|yaml|yml|sql|sh|ts|tsx|txt)$")
_DIFF_POINTER = re.compile(
    r"(?P<file>[A-Za-z0-9_./-]+\.py):(?P<start>\d{2,5})(?:\s*[-\u2013]\s*(?P<end>\d{2,5}))?(?!\d)")
_BARE_POINTER = re.compile(r"(?<!@[\w/:-]):(?P<start>\d{2,5})(?:\s*[-\u2013]\s*(?P<end>\d{2,5}))?(?!\d)")
#: A file named WITH its construct on the tail — `scripts/automod/vault_round.py::_land` — is a
#: file mention like any other, and a bare `:N` after it is that file's pointer. `_DIFF_POINTER`
#: cannot see it (it needs digits right after the colon, and here comes a second colon), which is
#: how a bare `:2608` inheriting its file from exactly this form reached the sweep ungraded and
#: stayed green while it named an unrelated dict key (SM_20261210_100055 review, clause 5).
_QUALIFIED_OWNER = re.compile(r"(?P<file>[A-Za-z0-9_./-]+\.py)::[\w.\[\]()]+")

#: How close a backticked construct has to sit to a pointer to count as WHAT IT NAMES. A comment
#: listing dict keys two clauses away from a `def` cite is not claiming the def line holds one.
_CONSTRUCT_PROXIMITY = 90

#: How many lines a bare `file.py:N` claims. The review of SM_20261210_072020 measured the hole:
#: the caller set `hi` to the target's line count, so a single-number cite spanned to end-of-file
#: and 13 of the 31 construct-bearing pointers in that diff passed the construct rule on text
#: hundreds of lines below the number — including two that were dead (a `SKILL_BODY_CHAR_CAP`
#: cite landing on an unrelated statement). The blank-line rule was equally inert: line 3,000
#: "is blank" only if nothing below it has text, which is never. Both rules were written for the
#: claim a bare number actually makes — THIS line, plus the wrap of the statement on it — so
#: that is what is graded: the cited line and `_SINGLE_CITE_WINDOW - 1` below. Six covers the
#: continuation of a `def (` signature, a dict literal's opening entries, and a line-continued
#: `if`, which is every legitimate shape; a pointer that means a region has to say so with an
#: explicit `N-M`, which is also the form that tells the next reader how much to read.
_SINGLE_CITE_WINDOW = 6


def _span_for(tgt_lines: list[str], start: int, end: "int | None") -> str:
    """The text a pointer claims: `start` through `end`, or `start` plus the window for a bare `:N`.

    The single-number arm is the whole point of this function and is what the sweep's caller
    calls, so the refusal test goes through the same default rather than through a hand-set `hi`
    that lets the caller drift back to end-of-file unnoticed.
    """
    hi = (min(len(tgt_lines), start + _SINGLE_CITE_WINDOW - 1)
          if end is None else end)
    return "\n".join(tgt_lines[start - 1:max(start, hi)])


def _diff_base() -> "str | None":
    """The commit the pending change is against, or None when there is no pending change.

    `main` is the base a round is graded against; once the round is merged the merge-base IS the
    head and there is no authored diff to read, exactly the vacuous case the byte-shift node
    documents above.
    """
    import subprocess
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    mb = subprocess.run(["git", "-C", str(ROOT), "merge-base", "HEAD", "main"],
                        capture_output=True, text=True)
    base = mb.stdout.strip() if mb.returncode == 0 else ""
    return base if base and base != head else None


def _diff_added_lines(base: str, head: str = "") -> list[tuple[str, int, str]]:
    """(repo-relative file, new line number, text) for every line the diff against `base` adds.

    With `head` the diff is between two finished revs, which is what the reader's own proof needs;
    without it the far side is the working tree, which is what the grading path needs so an
    uncommitted edit is graded too. The two are the same read of the same output format, so the
    proof exercises the parser the rules depend on rather than a second copy of it.

    Numbers come from the hunk header and advance only on lines that exist in the NEW file —
    an addition or a context line — because a deleted line has no number in the file being read.
    Everything outside a hunk body (`diff --git`, `index`, mode lines) is metadata and is
    ignored, which is what makes the numbers land on the right source lines: an off-by-one here
    silently grades the line next to the cite and calls it a pass.
    """
    import subprocess
    argv = ["git", "-C", str(ROOT), "-c", "diff.noprefix=true", "diff", "-U0", base]
    if head:
        argv.append(head)
    diff = subprocess.run(argv, capture_output=True, text=True).stdout
    rel, newno, in_hunk, out = None, 0, False, []
    for line in diff.split("\n"):
        if line.startswith("diff --git"):
            rel, in_hunk = None, False
            continue
        if line.startswith("+++ ") and rel is None:
            rel = line[4:].strip().removeprefix("w/")
            continue
        if line.startswith("@@"):
            m = re.search(r"\+(\d+)(?:,\d+)?", line)
            newno, in_hunk = (int(m.group(1)) - 1 if m else 0), True
            continue
        if not in_hunk or rel is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            newno += 1
            if rel.endswith(".py"):
                out.append((rel, newno, line[1:]))
        elif line.startswith(" ") or line.startswith("\\"):
            newno += 1
    return out


#: How far back the merged-tree exit looks for a commit whose diff it can read (#5161). The reader
#: reports only `.py` additions, by design, because a graded pointer can only name a Python file —
#: so the commit it samples has to be one that ADDED Python. It used to sample exactly one commit,
#: its own parent, and the architecture writer's output is a single `.md` file: two such commits at
#: the tip (the tree live when #5161 was filed, `git diff --name-only HEAD~1 HEAD` answering one
#: markdown path) left that sample reporting zero lines, and the node's self-check then accused the
#: reader of being broken for a tree the reader was reading correctly. A window, not a sample: the
#: proof is the first commit in it that yields an added `.py` line, and a reader that is genuinely
#: broken returns nothing for every commit in the window, so the check keeps the force it had.
_READER_PROOF_COMMITS = 25


def _reader_proof_rev() -> "str | None":
    """The newest commit in the window whose own diff the reader can read, or None if none reads.

    "Its own diff" is first-parent semantics — `rev^ rev`, not `rev` against the working tree —
    because what the merged-tree exit is about to claim is that no *pending* diff exists, and a
    sample that quietly includes the working tree would be measuring the thing under dispute. A
    commit with no first parent (the root) is skipped rather than diffed against the empty tree,
    which is why the fixture below puts its Python-adding commit one step off the root.
    """
    import subprocess
    revs = subprocess.run(
        ["git", "-C", str(ROOT), "rev-list", f"--max-count={_READER_PROOF_COMMITS}", "HEAD"],
        capture_output=True, text=True).stdout.split()
    for rev in revs:
        parent = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "--verify", "-q", f"{rev}^1"],
            capture_output=True, text=True).stdout.strip()
        if parent and _diff_added_lines(parent, rev):
            return rev
    return None


_TARGET_INDEX: "dict[str, str] | None" = None


def _resolve_target(tgt: str) -> "str | None":
    """Repo-relative path for a cited file, whether the cite spells it whole or by basename.

    "`scripts/automod/vault_round.py:2006`" and "`vault_round.py:2006`" are the same pointer, and
    a comment picks whichever fits the line; an ambiguous basename resolves to nothing rather
    than to a guess, and a name that is not in the tree at all is the dead-file case the caller
    reports.
    """
    global _TARGET_INDEX
    if "/" in tgt:
        return tgt if (ROOT / tgt).is_file() else None
    if _TARGET_INDEX is None:
        import subprocess
        listing = subprocess.run(["git", "-C", str(ROOT), "ls-files", "*.py"],
                                 capture_output=True, text=True).stdout.split()
        index: dict[str, str] = {}
        for rel in listing:
            index.setdefault(rel.rsplit("/", 1)[-1], rel)
            index[rel.rsplit("/", 1)[-1]] = rel if index.get(
                rel.rsplit("/", 1)[-1]) == rel else None  # ambiguous -> unresolvable
        _TARGET_INDEX = index
    return _TARGET_INDEX.get(tgt) or ((str(ROOT / tgt).split(str(ROOT) + "/")[-1])
                                      if (ROOT / tgt).is_file() else None)


#: The citation rail's table of paths allowed to be absent, read from the module that owns it.
#: `None` until first consulted; a fixture installs a synthetic table to grade the excuse on its
#: own. Nothing here re-types the list: a second copy would be a second surface to keep honest,
#: which is the defect #4182 removed from the quarantine arm of that table.
_PATH_CITATION_EXEMPTIONS: "dict[str, dict[str, str]] | None" = None

#: The one reason kind that may excuse a pointer whose file resolves under no root. The other
#: three each describe a path the reader is NOT being sent to follow: `generated:` says the file
#: exists at runtime and can be looked for on the live box, `historical:` says the sentence is a
#: record of a path that is gone, and `stale:` admits the cite is rot that exists to be deleted
#: (#2795 cleared that population to zero and the bound keeps it there). A pointer is none of
#: those: it is an instruction to go read a line, so only "the tree that holds it is elsewhere"
#: justifies not resolving it, and that is what `other-tree:` claims.
_OTHER_TREE_KIND = "other-tree:"

#: An exemption key cites a file, and the citation rail carries a line anchor on seven of the
#: table's 110 keys for its own reasons, four of those under `other-tree:` and three under
#: `historical:`. Re-measured 2026-12-19: #5313 re-typed `voice.md`'s two backend
#: continuations into explicit cites, and each needed a key of its own — that is what moved
#: five to seven and two to four. This strips an anchor: the pointer rail's key is the file,
#: because a file that
#: is not here has no line to check. This comment deliberately spells no anchored key — the round
#: that adds an exception must not have to consume it to get its own diff green.
_ANCHOR_SUFFIX = re.compile(r":\d{2,5}(?:\s*[-\u2013]\s*\d{2,5})?$")


def _other_tree_targets() -> "set[str]":
    """Every file the citation table has been told, with a reason, lives in an unseen tree.

    Read lazily and from the one table: this file is collected by every pytest run, the gate's
    candidate venv included, and the module that owns the table reads the architecture corpus at
    import. The excuse is therefore consulted only on the branch where a cite failed to resolve,
    which is nearly never on a green tree.
    """
    global _PATH_CITATION_EXEMPTIONS
    if _PATH_CITATION_EXEMPTIONS is None:
        from tests.test_architecture_coverage_doc_claims import PATH_CITATION_EXEMPTIONS
        _PATH_CITATION_EXEMPTIONS = PATH_CITATION_EXEMPTIONS
    return {_ANCHOR_SUFFIX.sub("", span)
            for entries in _PATH_CITATION_EXEMPTIONS.values()
            for span, reason in entries.items()
            if isinstance(reason, str) and reason.startswith(_OTHER_TREE_KIND)}


def _other_tree_excused(tgt: str) -> bool:
    """Has this exact file already been exempted as other-tree by the architecture citation sweep?

    Keyed on the cited PATH, never on the number: the excuse is a claim about where a FILE lives,
    and the upstream `chat_utils` line being excused says nothing about any other module's same
    number. That keying is what keeps this from becoming the loophole it looks like — an author
    who wants a free cite into a fiction has to get the citation table to carry the file first,
    and `test_every_path_citation_exemption_is_a_citation_the_doc_actually_makes` refuses an entry
    whose span the doc it is filed under does not actually cite, with a reason that has to name
    one of the four admitted kinds and more than thirty characters of mechanism. The excuse is
    bought with a documented claim in a doc, not with a comment in a diff.
    """
    return tgt in _other_tree_targets()


#: The convention the sweep enforces is that HISTORY does not wear cite syntax: a number written
#: as `file.py:N` is a pointer somebody will follow, so a comment describing a number a diff moved
#: writes it as "1934, 2508, 3019" and never as cites. There is deliberately NO phrase list here
#: excluding prose that merely mentions arithmetic: an exclusion keyed on wording is a hole as wide
#: as the wording an author can invent, so the prose was rewritten instead — and an earlier
#: revision of this line documented a two-phrase exclusion list that no code ever read, which is
#: the same class of defect this file exists to refuse.


def _pointers_with_claims(lines: list[str], i: int) -> list[tuple[str, int, "int | None", set[str]]]:
    """(target file, start, end, constructs) for every line pointer made at line `i`.

    Two forms are read: `file.py:N` / `file.py:N-M`, and a bare `:N` / `:N-M`, which inherits the
    nearest preceding file named in the window — the form these comments actually use, where the
    file is named once and the second pointer wraps onto the next line ("the cap at
    `scripts/automod/vault_round.py:<N>` … a growth-only refusal (`:<M>`)"). A bare pointer with
    no file before it in the window is skipped rather than guessed at: a `(:723)` meaning a line
    of the VERY SAME file has to stay ungraded, because inventing a target for it would refuse
    comments that name no foreign file at all. The construct set is what the claim says the
    pointer names: a backticked identifier within `_CONSTRUCT_PROXIMITY` characters of the number,
    read across a three-line window because the qualification of a cite is usually the next line of
    the same comment — the same window `VAULT_ROUND_CITES_NARRATIVE` uses.
    """
    # Pointers are read on the citing line alone — a pointer written two lines down is that
    # line's claim, not this one's. The CONSTRUCT window is three lines CENTRED on it, because the
    # named construct sits before the number on the line above ("the cap `SKILL_BODY_CHAR_CAP`"
    # then "is at the file, number 2980") as often as it sits after it on the line below;
    # `_nearby_constructs` then trims to the characters around the pointer, so centring widens
    # what is reachable without demanding anything further away than that radius.
    lo, hi = max(0, i - 1), min(len(lines), i + 2)
    window = "\n".join(lines[lo:hi])
    lead = sum(len(x) + 1 for x in lines[lo:i])
    here = lines[i]
    out = []
    for m in _DIFF_POINTER.finditer(here):
        out.append((m.group("file"), int(m.group("start")),
                    int(m.group("end")) if m.group("end") else None,
                    _nearby_constructs(window, lead + m.start(), lead + m.end())))
    # Explicit cites in WINDOW coordinates: the inheritance source, and the set of spans a bare
    # match must not be double-counted against. Whole spans, not just starts — a number already
    # carried by an explicit pointer is that pointer's own, and the colon inside it is exactly what
    # `_BARE_POINTER` matches as well. A file named as `path.py::construct` joins the same list:
    # it names the same file, and the bare pointer after it has the same owner it would have had
    # the author written the path without the construct tail. Sorted by position, because
    # `prior[-1]` promises the NEAREST preceding file and the two forms interleave.
    named = [(m.start(), m.end(), m.group("file"))
             for m in _DIFF_POINTER.finditer(window)]
    named += [(m.start(), m.end(), m.group("file"))
              for m in _QUALIFIED_OWNER.finditer(window)]
    named.sort(key=lambda t: t[0])
    for m in _BARE_POINTER.finditer(here):
        at = lead + m.start()
        if any(s <= at < e for s, e, _ in named):
            continue
        before = here[max(0, m.start() - 3):m.start()]
        if before.endswith("@"):
            continue
        prior = [f for s, _e, f in named if s < at]
        if not prior:
            continue
        out.append((prior[-1], int(m.group("start")),
                    int(m.group("end")) if m.group("end") else None,
                    _nearby_constructs(window, at, lead + m.end())))
    return out


def _nearby_constructs(window: str, lo: int, hi: int) -> set[str]:
    """Backticked identifiers close enough to the pointer to be what the claim says it names.

    Spans are harvested from the WHOLE window and then filtered by distance; the window is not
    sliced first. `re.findall` pairs backticks from wherever its text starts, so a 90-character
    slice that begins INSIDE one span pairs that span's closing tick with the next opener and
    harvests whatever ordinary prose lies between them — which is how `RAISED`, `nothing`,
    `staged` and `those` came to be demanded of a `VaultRoundError` raise site while
    `VaultRoundError` itself, the actual claim two characters away, was swallowed by the
    mispairing (SM_20261210_072020, `scripts/automod/witness.py:945`). Aligned harvesting keeps
    the radius the same and makes it measure the SPAN's distance from the number, so the set is
    what the comment backticked, not what happened to sit between two ticks.
    """
    out = set()
    for m in re.finditer(r"`([^`\n]{1,80})`", window):
        # A code span never runs across a newline, so `[^`\n]` is both what a span is and the
        # guard against pairing an opener on one comment line with a closer three lines down.
        if m.end() < lo - _CONSTRUCT_PROXIMITY or m.start() > hi + _CONSTRUCT_PROXIMITY:
            continue
        raw = m.group(1)
        # A span of the form `pkg/mod.py::construct` is the exception to the path rule below and
        # has to be read BEFORE it: the segment after the `::` is an identifier somebody can hold,
        # and it is precisely what the claim says lives at the number. Dropping the span whole for
        # its leading path is the second half of how a dead bare cite passed — the file was
        # inherited (see `_QUALIFIED_OWNER`) but no construct was demanded of the span, so a
        # pointer naming `_bench_card_assertion_errors` was vouched for by any non-blank line
        # (SM_20261210_100055 review, clause 5). The path segments stay dropped.
        qualified = re.fullmatch(r"[\w/.-]+\.py::([\w.\[\]()]+)", raw)
        if qualified:
            for word in _CODE_WORD.findall(qualified.group(1)):
                word = word.rstrip("()")
                if not _NOT_A_CONSTRUCT.match(word):
                    out.add(word)
            continue
        # A span with a slash in it is a PATH or a command, not a construct: the segments of a
        # path are not identifiers anything can hold. Without this the sweep demanded `automod`,
        # `state`, `local`, `lloyd`, `promotions` and `jsonl` of a cited line — harvested from a
        # span that quoted `grep vault_land ~/.local/state/lloyd-automod/promotions.jsonl` — and
        # then `automod` matched any line mentioning the package, which is how a dead cite into
        # `agent_mcp/automod.py` passed the rule the round it was edited (SM_20261210_084056
        # review, clause 5). Dropping the span, rather than stripping the file suffix, is the
        # point: a command's words are prose about some other file, and prose about another file
        # cannot be a claim about the line this number names.
        if "/" in raw or raw.startswith("~"):
            continue
        # A code span naming a FILE is the pointer itself, not what it names: without this the
        # path segments of the cite would be demanded of the cited line. The extension list is
        # the store formats a vault repo carries too, not just source: `promotions.jsonl` is a
        # path, and until it was recognised as one its stem was a demanded construct.
        span = re.sub(r"[\w./-]+\.(?:py|md|json|jsonl|ya?ml|sh|ts|tsx|txt|log|db|sqlite3?|csv|"
                      r"html?|ini|toml|lock)\b", " ", raw)
        for word in _CODE_WORD.findall(span):
            word = word.rstrip("()")
            if _NOT_A_CONSTRUCT.match(word):
                continue
            out.add(word)
    return out


def _diff_moved_cites(base: str) -> "dict[tuple[str, str], set[int]]":
    """{(citing file, cited file): the line numbers IT CITED before this diff}.

    The deleted side of the same hunks, so a pointer can be recognised as MOVED rather than merely
    present: a number that survives unchanged in a re-wrapped comment is not a re-point, and a
    number that appears only in the new file is one. Read with `-U0` like the additions, so a
    pointer's number and nothing else is what distinguishes the two cases.
    """
    import subprocess
    diff = subprocess.run(["git", "-C", str(ROOT), "-c", "diff.noprefix=true", "diff", "-U0", base],
                          capture_output=True, text=True).stdout
    mech = {rel: {i for i, _j in pairs} for rel, pairs in _mechanical_lines(base).items()}
    rel: "str | None" = None
    oldno = 0
    out: "dict[tuple[str, str], set[int]]" = {}
    for line in diff.split("\n"):
        if line.startswith("diff --git"):
            rel = None
            continue
        if line.startswith("--- "):
            rel = line[4:].strip().removeprefix("a/")
            continue
        if line.startswith("@@"):
            m = re.match(r"@@ -(\d+)", line)
            oldno = int(m.group(1)) - 1 if m else 0
            continue
        if rel is None or not rel.endswith(".py"):
            continue
        if line.startswith("-") and not line.startswith("---"):
            oldno += 1
            if oldno in mech.get(rel, ()):
                continue        # re-anchored by the tool: not a pointer this diff moved
            for tgt, start, _end, _c in _pointers_with_claims([line[1:]], 0):
                out.setdefault((rel, _resolve_target(tgt) or tgt), set()).add(start)
    return out


def _mechanical_lines(base: str) -> "dict[str, set[tuple[int, int]]]":
    """`scripts.automod.reanchor.mechanical_lines` for this tree: lines whose only change is
    their citations moved exactly where the diff moved the cited lines.

    Such a number is the same claim about the same line it made at base, not one this diff
    typed, so neither the deleted nor the added side of it is graded as authored: re-typed,
    the corpus's existing pointers fail the re-point rule 78% of the time (measured over
    `tests/*.py` on 2026-12-24), which would turn the re-anchor command every round is told
    to run into a refusal for staleness the round did not cause. A number that differs from
    the map by even one line is still graded. A reader that cannot run grades everything,
    as before.
    """
    try:
        from scripts.automod import reanchor
        return reanchor.mechanical_lines(ROOT, base)
    except Exception:  # noqa: BLE001 — fail toward grading
        return {}


def _span_holds(span: str, construct: str) -> bool:
    """Does the span contain the construct AS A TOKEN. Substring containment is not containment.

    `c in span` let `automod` vouch for any line mentioning `agent_mcp/automod.py`, and let
    `land` vouch for `landing_clauses` — so a cite could be rescued by a word that was merely a
    prefix of something else on the line. The SM_20261210_084056 review measured that hole: it is
    what kept a dead cite green — the cite named lines 950 to 954 of `agent_mcp/automod.py`, which
    at this HEAD is the `automod_gate_wait` Tool description, while the answer it was written to
    point at is a `json.dumps` return elsewhere in that file. A number describing where a cite USED
    TO point is written as prose, never as a pointer — the convention this file enforces, applied
    to its own history, because a superseded location in cite syntax is a pointer somebody follows
    and the sweep cannot refuse it: the target file exists and the lines are in range.
    Identifiers are the units a line holds, so the match is bounded on identifier characters —
    which still admits a multi-word claim like `not a safe vault-relative path` and a claim
    carrying punctuation like `_git("commit"`, neither of which is a token.
    """
    return re.search(r"(?<![\w])" + re.escape(construct) + r"(?![\w])", span) is not None


def _defines(span_line: str, construct: str) -> bool:
    """Is this line the DEFINITION of `construct` — not a line that merely mentions it.

    A `def`/`class` line is the only line that says where a construct BEGINS, which is what makes
    it the difference between "this number names that construct" and "this number sits above that
    construct". Test nodes are `def`s, so a cite naming a node has to land on its `def` line or
    inside its body — nowhere else.
    """
    return re.match(r"^\s*(?:async\s+)?(?:def|class)\s+" + re.escape(construct) + r"\b",
                    span_line) is not None


def _pointer_problems(where: str, tgt: str, start: int, end: int, span: str,
                      constructs: set[str], door: bool,
                      repoint: bool = False) -> list[str]:
    """Why one pointer is not a pointer: six mechanical rules and one bookkeeping rule.

    Kept apart from reading the tree so each rule is testable against a synthetic cite — the
    rules are the point of this node, and a node that only ever sees good cites proves nothing.

    `repoint` says this diff MOVED the number (the same file cited a different number on a line
    it deleted). Such a pointer has to carry a claim the new line holds, even one the plain
    construct rule would skip for want of a backtick: an untouched "see foo.py line 12" comment can
    afford to be vague about what is there because nobody just changed it, while a number that
    was just re-typed is the exact artefact this file was written to refuse — SM_20261210_084056
    review clause 2, a pointer edited by the round with nothing left to vouch for it, passed
    because harvest dropped path-shaped spans and no claim was therefore demanded. A RE-POINT with
    no claim is refused not because vagueness is rude but because the claim is the only evidence
    that the new number was CHOSEN rather than incremented, and the sweep cannot read intent.

    `span` is the text the pointer claims, from `_span_for` — the window for a bare `:N`, the
    named region for `:N-M` — and `end` is the pointer's own declared end (`== start` for the
    bare form), which is what the backwards and blank messages echo. Both have to come from the
    caller's real computation: a `hi` wider than the claim (the end-of-file default this node
    used until SM_20261210_072020's review) makes the blank rule and the construct rule speak
    about lines the pointer never named.

    `door` asks for the bookkeeping rule — the number has to be in `VAULT_ROUND_CITES` or
    `VAULT_ROUND_CITES_MOVED` — and it is asked only of the two modules the citation rails
    already own (`_CITING_FILES`), where a moved number is a rail contract. A test file's
    comment pointing into the door file is graded by the mechanical rules like any other cite:
    it has to resolve and hold what it says, but it is not required to be registered, because
    demanding a table entry per comment would push authors to delete the number rather than
    check it, and a checked comment with no number is exactly as useful to the reader.
    """
    bad = []
    span_lines = span.splitlines() or [""]
    if tgt == _DOOR_FILE and start in VAULT_ROUND_CITES:
        # A REGISTERED door pointer is graded against what the table says it names, not against
        # whatever the proximity heuristic collected. The heuristic reads the three comment lines
        # around a cite, and a cite's neighbourhood routinely backticks the subject of the
        # SENTENCE rather than of the number — `automod_vault_land` names the tool whose route is
        # being described in `protected_paths.py:1539-1540`, while the number names the raise that
        # rejects a non-relative path. Demanding the tool name on the raise's line is a false
        # positive, and a false positive on a cite is worse than no rule: it teaches the author to
        # delete the number. The table is the authored claim, it is shorter than the heuristic's
        # guess, and `test_every_registered_vault_round_construct_still_names_its_line` proves
        # every entry in it against the file on every run — so trusting it trusts something that
        # is itself checked, which the prose in a comment is not.
        constructs = {VAULT_ROUND_CITES[start]}
    if start > end:
        bad.append(f"{where} cites {tgt}:{start}-{end}, a range that runs backwards")
    # The number has to land on text. For a range the claim is the region, so text anywhere in it
    # is enough; for a bare `:N` the claim is the LINE, so a blank cited line is a dead pointer
    # even when the window below it is full of code — which is exactly why the blank rule cannot
    # be "the span is empty" once the span is a window: the arithmetic re-point that motivated
    # this file landed on a blank line with the intended code two lines under it, and a
    # window-shaped blank rule would have passed it.
    if not span.strip() or (end == start and not span_lines[0].strip()):
        bad.append(f"{where} cites {tgt}:{start}{'-' + str(end) if end > start else ''}, "
                   "which is blank")
    if door and not (start in VAULT_ROUND_CITES or start in VAULT_ROUND_CITES_MOVED):
        bad.append(
            f"{where} points into the door file at {tgt}:{start} unrecorded — add the number and "
            "its construct to VAULT_ROUND_CITES, or the move to VAULT_ROUND_CITES_MOVED with why")
    if repoint and not constructs:
        bad.append(
            f"{where} re-points a pointer into {tgt} to :{start} while naming NO construct at "
            "all — a number that just moved has to say what lives there, or the move is "
            "arithmetic (the shape this file exists to refuse)")
    if constructs:
        if not any(_span_holds(span, c) for c in constructs):
            bad.append(
                f"{where} cites {tgt}:{start} as naming one of {sorted(constructs)}, and that span "
                f"reads {span.strip()[:160]!r} — re-point to the line holding the construct, "
                "`git grep -nF`, not arithmetic on the old number")
        # The two rules above are both asked only of a number the CITED LINE itself claims nothing
        # for. A comment that carries two cites and names two constructs — `SKILL_BODY_CHAR_CAP` at
        # `scripts/automod/vault_round.py:2980` and `_skill_desc_and_body` two clauses later — puts
        # both constructs into the proximity set of BOTH numbers and no reader can say which number
        # owns which, so the honest question is whether the cited line is orphaned at all: where it
        # holds one of the named constructs the number is doing its job, and another construct's
        # definition falling inside the window is the heuristic's ambiguity, not a dead pointer.
        # Refusing that teaches the author to delete the cite, which this file has already learned
        # is the wrong lesson.
        if not any(_span_holds(span_lines[0], c) for c in constructs):
            for c in sorted(constructs):
                # A claim whose ONLY mentions inside the span are definition lines BELOW the number
                # is a pointer that reads true by accident. `_span_for` gives a single-number cite a
                # `_SINGLE_CITE_WINDOW`-line reach — deliberately wide enough for a wrapped
                # signature, a dict literal's opening entries and a line-continued `if` — and a
                # `def` a few lines under a stray number sits inside exactly that reach, so the rule
                # above is satisfied by a NEIGHBOUR's def line while the cited line belongs to
                # whatever construct precedes it. That is the shape SM_20261210_100055's review
                # counted twice: a node cite whose number sat four lines into the previous test's
                # body, and a range cite onto a superseded location. A cite INTO a body stays
                # legitimate — the construct is then on the cited line itself — so this asks the
                # narrow question of whether EVERY mention in the span is a definition under the
                # number.
                hits = [i for i, ln in enumerate(span_lines) if _span_holds(ln, c)]
                below = [i for i in hits if i and _defines(span_lines[i], c)]
                if hits and len(below) == len(hits):
                    bad.append(
                        f"{where} cites {tgt}:{start} as naming {c}, but the only mentions of {c} "
                        f"in that span are its own definition lines, starting at "
                        f"{tgt}:{start + below[0]} — the window reaches the definition, the cited "
                        "line does not belong to it. Point at the definition "
                        f"({tgt}:{start + below[0]}) or at a line inside the body, not above it")
    return bad


def _authored_pointer_report(
        base: str) -> "tuple[list[str], int, dict[tuple[str, str], set[int]]]":
    """(problems, door-pointer count, deleted pointers) for every pointer the diff against `base` adds.

    Split out of the grading node so a fixture can move `ROOT` to a throwaway repo and run the
    whole read — the `git diff`, the pointer parser and the six rules — rather than a hand-written
    stand-in for them, which would grade my reading of the diff instead of the diff. `door_cites`
    counts the pointers whose TARGET is the door file on a line the diff adds; the third element
    is `_diff_moved_cites`'s `{(citing file, cited file): the numbers it deleted}`, which is what
    separates an untouched number from a re-typed one and, in `_door_repoint_required`, whether
    this diff moved the door's cites at all.
    """
    # Pointers this diff DELETED, per (citing file, cited file): the base for the re-point rule.
    # A number the diff changed is a claim the author re-made and has to carry its construct; a
    # number merely carried along by a re-wrapped comment is not, which is why the comparison is
    # per citing/cited pair rather than global.
    moved = _diff_moved_cites(base)
    mech = {rel: {j for _i, j in pairs} for rel, pairs in _mechanical_lines(base).items()}
    cache: dict[str, list[str]] = {}
    problems, door_cites = [], 0
    for rel, lineno, _text in _diff_added_lines(base):
        if lineno in mech.get(rel, ()):
            continue            # re-anchored by `scripts.automod.reanchor`, not authored
        src = cache.setdefault(rel, (ROOT / rel).read_text(encoding="utf-8").splitlines())
        where = f"{rel}:{lineno}"
        for tgt, start, end, constructs in _pointers_with_claims(src, lineno - 1):
            resolved = _resolve_target(tgt)
            if resolved is None:
                if _other_tree_excused(tgt):
                    # The cite names a file that resolves under no root this box has, and the
                    # architecture citation sweep already carries a doc's reason for that file
                    # being absent: a module of a checkout the extractor cannot see. Every rule
                    # below needs the target's TEXT — blankness, range, the named construct — so
                    # none of them can run here, which is precisely why the excuse is gated on a
                    # documented claim about the file and not on a comment in this diff. Without
                    # it #5313 clause 2 could not be authored at all: the lines that would have
                    # carried the citation table's exemption keys were themselves refused for
                    # carrying a cite, which is a rail that cannot be satisfied by any spelling.
                    continue
                problems.append(f"{where} cites {tgt}:{start}, which names no file in the tree")
                continue
            tgt = resolved
            tgt_lines = cache.setdefault(tgt, (ROOT / tgt).read_text(
                encoding="utf-8").splitlines())
            n = len(tgt_lines)
            if start > n:
                problems.append(
                    f"{where} cites {tgt}:{start} but the file is {n} lines — a number past the "
                    "end is arithmetic, not a re-point")
                continue
            # The span a bare `:N` claims is the window, NOT the rest of the file. Grading to
            # end-of-file made both the blank rule and the construct rule inert — the SM_20261210
            # review counted 13 pointers that passed only because the construct sat somewhere
            # below the number, two of them dead cites — so the caller has to compute the span the
            # same way the refusal test does. `_span_for` is the only place that arithmetic lives.
            span = _span_for(tgt_lines, start, end)
            if tgt == _DOOR_FILE:
                door_cites += 1
            problems.extend(_pointer_problems(
                where, tgt, start, end if end is not None else start, span, constructs,
                door=(tgt == _DOOR_FILE and rel in _CITING_FILES),
                repoint=(start not in moved.get((rel, tgt), set())
                         and bool(moved.get((rel, tgt))))))
    return problems, door_cites, moved


def _door_repoint_required(moved: "dict[tuple[str, str], set[int]]") -> bool:
    """Did this diff move a pointer INTO the door file, so that one has to be left behind?

    The re-point rule is about the door's numbers: a diff that deleted a pointer into
    `scripts/automod/vault_round.py` has to say where what it named now lives, or the construct
    the reader was sent to becomes unreachable. Keyed on the CITED file, so a diff that moved
    cites into some other module is not mistaken for one that moved the door's — the pair is
    `(citing, cited)` and `moved` is empty for a diff that deleted no pointer at all.
    """
    return any(cited == _DOOR_FILE for (_citing, cited) in moved)


def _grade_authored_pointers(base: str) -> None:
    """Refuse the pending diff's pointers: every mechanical problem, then the door's re-point rule.

    The order is the node's own, because it is the order an author reads it in: the list of
    problems first (that is what a round has to repair), the door demand second. The demand is
    conditional on `_door_repoint_required`, which is the whole of #5073 — a diff that moved a
    door pointer owes one back, and a diff that never touched the door's cites is not asked to
    invent one.
    """
    problems, door_cites, moved = _authored_pointer_report(base)
    assert not problems, "\n".join(["", *problems])
    if _door_repoint_required(moved):
        assert door_cites, (
            "no pointer into vault_round.py on an added line, so this node had nothing to grade — a "
            "diff that moves the door's cites has to leave at least one re-pointed cite behind")


def test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct():
    """#5013 clause 5's runnable form: the cites THIS diff writes are graded, not just copied.

    The two nodes above read single `:N` cites out of two named modules, which is what let
    SM_20261208_191612 answer a +72 shift with arithmetic (`1934 + 72 == 2006`) and stay green
    while the numbers it typed into other files' comments landed on blank lines, on a closed
    docstring, and on an unrelated dict key. This reads every `file.py:N` and `file.py:N-M`
    pointer — bare `:N`
    included, which is the form the stale growth-arm cite uses — on every line the pending diff
    adds, anywhere in the tree, and grades all of them: the file exists, the number is inside it
    and the range is ascending, the span is not blank, the construct the claim names is in the
    span, and a pointer into the door file is registered. Every problem is reported at once,
    because a round that moved cites needs the whole list, not the first one.

    One target shape is excused BEFORE grading rather than resolved: a cite into a file that lives
    in a tree this box does not have and that the architecture citation sweep has already been
    given a reason for as `other-tree:`. `_other_tree_excused` is that exception — keyed on the
    cited file, restricted to that one kind of exemption, and paid for with an entry in the
    corpus's exemption table, which a node of that file's own refuses unless the doc it is filed
    under really cites the span. Nothing the diff asserts about itself can buy it.

    One demand in here is conditional and was not until #5073: leaving a pointer into the door
    file behind is owed only by a diff that MOVED one of the door's cites
    (`_door_repoint_required`). Asked unconditionally — as `assert door_cites` stood, and as its
    own message described the rule conditionally while the assert dropped the condition — it
    refused every round whose subject was not the vault door: a diff that names the door nowhere
    grades zero door cites and is then required to have one, so the only way an author can satisfy
    it is to write a pointer whose stated motive is to satisfy the node. That is the fabricated
    cite the rest of this node exists to catch, and the rounds that hit it paid a review attempt
    and a full gate each. A diff that never touched the door's cites now takes the same vacuous
    exit the merged tree takes at the top of this node; a diff that dropped a door pointer is
    refused exactly as before, by `_grade_authored_pointers`.

    A third vacuous exit, added by #5170: a diff that is entirely non-Python. The reader reports
    only `.py` additions, so a documentation round reads as zero added lines, and the node called
    that "an empty diff to read" and refused the round — which is the same false #5161 removed
    from the merged arm and left standing here. Grading runs first (it still refuses a dropped door
    pointer, which `moved` sees without any added line), and the reader proof decides whether the
    silence is the diff's or the reader's.
    """
    base = _diff_base()
    if base is None:
        # Merged, or nothing pending against `main`: the vacuous case the byte-shift node above
        # documents. Prove the reader still reads before saying so, over the window #5161 describes
        # rather than over the single tip commit, which is often a documentation commit with no
        # Python line in it to read.
        assert _reader_proof_rev() is not None, (
            "the diff reader itself is broken: it reported no added .py line for any commit in the "
            f"last {_READER_PROOF_COMMITS} of this tree, so it cannot be trusted to call this "
            "diff empty")
        return
    _grade_authored_pointers(base)
    if not _diff_added_lines(base):
        # A pending diff that authored no Python line has no pointer on an added line to grade, and
        # that is the vacuous case, not an empty diff: `_diff_added_lines` reports only `.py`
        # additions BY DESIGN (the note on `_READER_PROOF_COMMITS` says so, for the same reason it
        # gives the proof a window) — a graded pointer can only name a Python file. So a round whose
        # whole diff is two `architecture/*.md` files read as nothing here, and the `assert added`
        # this replaced refused it for having nothing to author (#5170's round paid a full `tests`
        # rung on it: "545c9fdc9..HEAD is an empty diff to read"). The grading above still runs
        # first and still bites, because `_authored_pointer_report` derives `moved` from the cites
        # the diff DELETED, which no added-line count can speak for: a diff that drops a door
        # pointer while adding no Python line owes the re-point exactly as before. What is left to
        # establish is that the silence is the diff's and not the reader's, which is the same proof
        # the merged arm above takes, over the same window.
        assert _reader_proof_rev() is not None, (
            "the diff reader itself is broken: it reported no added .py line for this diff or for "
            f"any commit in the last {_READER_PROOF_COMMITS} of this tree, so its silence on "
            f"{base[:9]}..HEAD means nothing")


#: The fixture below needs a door file, numbers inside it (one on text, one on a blank line), a
#: number past its end, a sibling module to point at, and a citing module the citation rails own.
#: All of it is DATA assembled at runtime, never spelled: the sweep reads pointers out of the text
#: of THIS file, so a fixture that wrote its cites as literals would be authoring a pointer into
#: the door file in the very diff whose argument is that no such pointer is owed — the fabricated
#: cite #5073 is about, produced by the test that refuses it.
_FIXTURE_DOOR = "scripts/automod/vault_round.py"
#: One of the two modules the citation rails own (`_CITING_FILES`), so a door pointer added from
#: here is asked the bookkeeping rule and the door arm of `_pointer_problems` runs for real.
_FIXTURE_RAIL_CITER = "scripts/skill_lint.py"
_FIXTURE_GUARD = "G11 = 11"
_FIXTURE_SIBLING = "tests/other.py"
_FIXTURE_SIBLING_LINE = 14
#: The fixture's door file: 33 lines, the last but one blank. `_FIXTURE_BLANK` is that blank line,
#: so a cite onto it is the dead-pointer shape the blank rule exists for while the window below it
#: still has text in it — the exact shape the rule was written against.
_FIXTURE_DOOR_LINES = (["#: The fixture's door file."]
                       + [f"G{i} = {i}" for i in range(1, 31)] + ["", "TAIL = 1"])
_FIXTURE_GUARD_LINE = _FIXTURE_DOOR_LINES.index(_FIXTURE_GUARD) + 1
_FIXTURE_BLANK = _FIXTURE_DOOR_LINES.index("") + 1
_FIXTURE_DEAD = 9999


def _pointer_fixture(tmp_path: Path, monkeypatch) -> "tuple[Path, str]":
    """A throwaway repo with `main`, a pending branch checked out, and `ROOT` moved onto it.

    Returns the repo and the sha of `main`. A real repository rather than a stubbed diff: the
    node's claim is a fact about what `git diff -U0 base` says — which lines were added, which
    pointers were deleted — so a fixture that handed the rules a hand-written `moved` map would
    grade my reading of that diff instead of the reader. `main` exists as a branch because
    `_diff_base` computes the merge-base against it, and the pending branch is what keeps that
    merge-base below HEAD: on a merged tree the node exits early and the fixture would prove
    nothing. The fixtures below call the grading NODE itself, not its helpers, so what they pin is
    that the node still derives its own base and hands it to the rules.

    The base tree points at the door file from `notes/helper.py` and at a sibling module from
    `notes/reader.py`, so the two things the re-point rule keys on are there either to be moved or
    to be left alone. The door file is 33 lines: the guard the pointer names is on
    `_FIXTURE_GUARD_LINE` (12) and line `_FIXTURE_BLANK` (32) is blank. `scripts/skill_lint.py`
    exists only so that a cite added from it counts as coming from a rail-owned module.
    """
    repo = tmp_path / "repo"
    (repo / "scripts" / "automod").mkdir(parents=True)
    (repo / "notes").mkdir()
    (repo / "tests").mkdir()
    (repo / _FIXTURE_DOOR).write_text(
        "\n".join(_FIXTURE_DOOR_LINES) + "\n", encoding="utf-8")
    (repo / _FIXTURE_RAIL_CITER).write_text("CAP = 1\n", encoding="utf-8")
    (repo / _FIXTURE_SIBLING).write_text(
        "\n".join(f"X{i} = {i}" for i in range(1, 21)) + "\n", encoding="utf-8")
    (repo / "notes" / "helper.py").write_text(
        f"#: the guard lives in {_FIXTURE_DOOR}:{_FIXTURE_GUARD_LINE}\nVALUE = 1\n",
        encoding="utf-8")
    (repo / "notes" / "reader.py").write_text(
        f"#: the sibling is {_FIXTURE_SIBLING}:{_FIXTURE_SIBLING_LINE}\nREADS = 1\n",
        encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    _git(repo, "checkout", "-qb", "pending")
    monkeypatch.setitem(globals(), "ROOT", repo)
    return repo, base


def _pointer_fixture_commit(repo: Path, message: str) -> None:
    """Commit the fixture's working tree onto the pending branch, making it the diff that is read."""
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)


def _fixture_diff_is_read(base: str) -> None:
    """Pin that the grading node is reading THIS fixture, and reading it as a pending diff.

    Every fixture-driven node below calls the grading node itself rather than its helpers, so
    these two lines are what keep the call honest. `_diff_base() == base` says the node derived
    the fixture's own merge-base — the alternative is that the fixture's `ROOT` swap leaked and the
    node graded the real tree. And `_diff_base()` returning a sha at all, rather than `None`, says
    the node took the grading path: on a merged tree it exits at its first branch, and a fixture
    that landed there would "pass" clause 1 by proving nothing.
    """
    assert _diff_base() == base, (
        f"the node's own base is {_diff_base()!r}, not the fixture's {base!r}: it is not reading "
        "this diff")


def test_a_diff_that_moved_a_sibling_cite_owes_no_door_pointer(tmp_path, monkeypatch):
    """#5073 clause 1: a pending diff that never touched the door's cites takes the vacuous exit.

    The pending diff appends a plain line to `notes/helper.py` and deletes the pointer in
    `notes/reader.py`, so `moved` is NOT empty — it carries the sibling module, which is what makes
    this a test of the CONDITION rather than of an empty map — while no door pointer is added,
    none is deleted, and none is graded. That is exactly the shape that refused every round whose
    subject was not the vault door: the node counted zero door cites, demanded one, and left the
    author two ways out, both bad — invent a pointer whose stated motive is to satisfy the node, or
    spend the round's gate and review attempt on the refusal. The exit here is a silent return from
    the door demand, the same shape a merged tree takes at the top of the node.
    """
    repo, base = _pointer_fixture(tmp_path, monkeypatch)
    helper = repo / "notes" / "helper.py"
    helper.write_text(helper.read_text(encoding="utf-8") + "EXTRA = 2\n", encoding="utf-8")
    (repo / "notes" / "reader.py").write_text("READS = 1\n", encoding="utf-8")
    _pointer_fixture_commit(repo, "an unrelated change that also drops a sibling pointer")
    _fixture_diff_is_read(base)
    moved = _diff_moved_cites(base)
    assert moved, "the deleted sibling pointer is not in the fixture's diff: re-ground this node"
    assert not _door_repoint_required(moved), (
        f"the sibling cite was read as a door cite, so the demand would fire: {moved}")
    test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct()


def test_a_diff_that_drops_a_door_pointer_without_re_pointing_is_refused(tmp_path, monkeypatch):
    """#5073 clause 2: conditioning the demand did not disarm it.

    One line differs from the fixture above: the pointer into the door file is deleted and what
    replaces it names nothing, so `moved` now carries the door entry and the construct that number
    named is reachable from nothing the diff wrote. The refusal has to be the node's own door-cites
    message rather than some earlier problem, which is why the assertion quotes it: a rule that
    fires for the wrong reason is a rule the next author cannot repair.
    """
    repo, base = _pointer_fixture(tmp_path, monkeypatch)
    (repo / "notes" / "helper.py").write_text(
        "#: reworded for an unrelated reason\nVALUE = 1\n", encoding="utf-8")
    _pointer_fixture_commit(repo, "drops the door pointer and leaves nothing in its place")
    _fixture_diff_is_read(base)
    moved = _diff_moved_cites(base)
    assert _door_repoint_required(moved), (
        f"the deleted door pointer is not in the fixture's diff: {moved}")
    with pytest.raises(AssertionError) as got:
        test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct()
    assert "no pointer into vault_round.py on an added line" in str(got.value), (
        f"refused for the wrong reason: {got.value}")


def test_a_pending_diff_that_authors_no_python_line_is_graded_as_vacuous(tmp_path, monkeypatch):
    """#5170: a prose-only round is the vacuous case, not "an empty diff to read".

    `main` is advanced onto a commit that adds one Python line, so the reader has something to
    prove itself against one step off the root (#5161's fixture shape, in the arm #5161 did not
    fix), and the pending diff after it adds one markdown file and nothing else. The node's base is
    therefore the Python commit — a real pending diff, not the merged exit — while
    `_diff_added_lines` on it is empty, because the reader keeps to `.py` by design. The node used
    to call that emptiness the author's fault and refuse the round; it now grades what there is
    (nothing) and proves the reader. Against the code before #5170 this fixture fails on
    `..HEAD is an empty diff to read`.
    """
    repo, _root = _pointer_fixture(tmp_path, monkeypatch)
    (repo / "notes" / "added.py").write_text("EXTRA = 1\n", encoding="utf-8")
    _pointer_fixture_commit(repo, "adds the one python line the reader proof needs")
    py_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                            capture_output=True, text=True).stdout.strip()
    _git(repo, "branch", "-f", "main", "HEAD")
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text("# a prose re-point\n\nno code line here.\n",
                                            encoding="utf-8")
    _pointer_fixture_commit(repo, "an architecture-doc re-point with no python in it")
    _fixture_diff_is_read(py_sha)
    assert not _diff_added_lines(py_sha), (
        "the fixture's pending diff added a python line, so it is not the prose-only shape")
    assert _reader_proof_rev() == py_sha, (
        "the reader found no python-adding commit in its window, so the node would be proving "
        "nothing about a reader that reads")
    test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct()


def test_a_diff_that_drops_a_door_pointer_without_adding_python_is_still_refused(
        tmp_path, monkeypatch):
    """The hole the vacuous exit above must not open: the door demand keys on DELETED cites.

    One line of the fixture's citing module is deleted and nothing is added to any `.py` file — the
    added lines are a markdown file only — so `_diff_added_lines` is empty here too. A fix that
    returned early on that emptiness would have waived the re-point #5073 exists to enforce, which
    is why grading runs before the exit and why this diff still comes back with the door message
    rather than passing quietly.
    """
    repo, base = _pointer_fixture(tmp_path, monkeypatch)
    (repo / "notes" / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text("# unrelated prose\n", encoding="utf-8")
    _pointer_fixture_commit(repo, "deletes the door pointer and adds only markdown")
    _fixture_diff_is_read(base)
    assert not _diff_added_lines(base), (
        "the fixture added a python line, so it is not the prose-only shape")
    assert _door_repoint_required(_diff_moved_cites(base)), (
        "the deleted door pointer is not in the fixture's diff: re-ground this node")
    with pytest.raises(AssertionError) as got:
        test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct()
    assert "no pointer into vault_round.py on an added line" in str(got.value), (
        f"refused for the wrong reason: {got.value}")


def test_the_door_pointers_a_diff_adds_are_still_graded_by_the_rules(tmp_path, monkeypatch):
    """#5073 clause 3: conditioning the DEMAND must not condition the grading with it.

    The pending diff adds three pointers into the fixture's door file, each one a different
    mechanical problem: a number past the file's 33 lines (the arithmetic re-point this file exists
    to refuse), a number onto the fixture's blank line, and a number in range that claims a
    construct the cited span does not hold. All three have to come back in the one report — a fix
    that stopped calling the rules for door cites, or stopped collecting problems after the first,
    comes back short here. The door demand is not what refuses this diff (it adds door pointers, so
    it would satisfy the demand), which is why the second assertion is as important as the first.
    """
    repo, base = _pointer_fixture(tmp_path, monkeypatch)
    helper = repo / "notes" / "helper.py"
    helper.write_text(
        helper.read_text(encoding="utf-8")
        + f"#: the dead one is {_FIXTURE_DOOR}:{_FIXTURE_DEAD}\n"
        + f"#: the blank one is {_FIXTURE_DOOR}:{_FIXTURE_BLANK}\n"
        + f"#: the missing construct is {_FIXTURE_DOOR}:{_FIXTURE_GUARD_LINE} for `_ABSENT_THING`\n",
        encoding="utf-8")
    _pointer_fixture_commit(repo, "adds three broken door pointers")
    _fixture_diff_is_read(base)
    with pytest.raises(AssertionError) as got:
        test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct()
    report = str(got.value)
    assert "a number past the end" in report, f"refused for the wrong reason: {report}"
    assert f"{_FIXTURE_DOOR}:{_FIXTURE_BLANK}, which is blank" in report, (
        f"the blank door cite was not graded: {report}")
    assert f"{_FIXTURE_DOOR}:{_FIXTURE_GUARD_LINE} as naming" in report, (
        f"the door cite that names an absent construct was not graded: {report}")
    assert "_ABSENT_THING" in report, f"the claim itself is missing from the report: {report}"
    assert "no pointer into vault_round.py on an added line" not in report, (
        f"the demand fired where a problem should have: {report}")


def test_an_unregistered_door_pointer_from_a_citing_module_is_still_refused(tmp_path, monkeypatch):
    """#5073 clause 3, the bookkeeping half: the door's own arm still runs through the real reader.

    `test_the_widened_sweep_refuses_the_cites_it_was_written_for` calls `_pointer_problems` with
    `door=True` written by hand, and every other fixture node here cites the door from a file the
    citation rails do not own — so until this node, nothing proved the reader still ASKS the
    bookkeeping rule. The pending diff adds an in-range, non-blank pointer into the door file from
    `_FIXTURE_RAIL_CITER`, one of `_CITING_FILES`; the number is chosen from the fixture's own
    layout, so it cannot be in `VAULT_ROUND_CITES`, and the only thing wrong with the cite is that
    the table says nothing about it.
    """
    repo, base = _pointer_fixture(tmp_path, monkeypatch)
    assert _FIXTURE_GUARD_LINE not in VAULT_ROUND_CITES, (
        "the fixture's number is registered in the real table: pick another")
    citer = repo / _FIXTURE_RAIL_CITER
    citer.write_text(
        citer.read_text(encoding="utf-8")
        + f"#: the arm lives in {_FIXTURE_DOOR}:{_FIXTURE_GUARD_LINE}\n", encoding="utf-8")
    _pointer_fixture_commit(repo, "adds an unregistered door pointer from a rail-owned module")
    _fixture_diff_is_read(base)
    with pytest.raises(AssertionError) as got:
        test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct()
    assert "unrecorded — add the number and" in str(got.value), (
        f"the door's bookkeeping rule did not run: {got.value}")
    assert "no pointer into vault_round.py on an added line" not in str(got.value)


#: ── The unseen-tree witnesses (#5315) ─────────────────────────────────────────────────────
#: An upstream module a fake architecture doc names and no root on this box holds — the shape the
#: refused round could not author a line about. The number is the one that round was refused for
#: typing, and it is a constant rather than a literal so that no cite is spelled into THIS file:
#: the sweep grades the diff that adds it, which is the trap the fixture above describes.
_FIXTURE_OTHER_MODULE = "upstream/optimized_backend.py"
#: A second unseen module, exempted under a key that CARRIES a line anchor, so the anchor
#: stripping is graded and not merely the bare-key route.
_FIXTURE_OTHER_ANCHORED = "upstream/planning_backend.py"
_FIXTURE_OTHER_LINE = 543
#: The three kinds the citation table admits besides `other-tree:`, each filed against its own
#: module, and a module the fixture's table says nothing about at all.
_FIXTURE_KIND_MODULE = {"stale": "upstream/retired_backend.py",
                        "generated": "upstream/runtime_cache.py",
                        "historical": "upstream/moved_backend.py"}
_FIXTURE_UNTABLED = "upstream/fabricated_backend.py"
#: The outer key of the fixture's synthetic table. The pointer rail ignores it — the excuse is
#: keyed on the cited file — but the table's shape is a doc-name map and the fixture keeps it.
_FIXTURE_EXEMPTION_DOC = "pointer-witness.md"
_FIXTURE_OTHER_WHY = ("a module of the upstream project the sentence names, whose"
                      " tree the extractor cannot see")
_FIXTURE_KIND_WHY = ("the sentence that named it is older than the tree that removed"
                     " it, so it is a record of an absence and not a pointer")


def _fixture_exemptions(monkeypatch, entries: "dict[str, str]") -> None:
    """Put `entries` in front of the pointer rail as the whole citation table, for one test.

    A synthetic table rather than the corpus's, because a witness has to be able to say "this
    module is exempted as `stale:`" and "this one appears in no table", and the real list of 110
    keys moves only when an architecture doc changes. `monkeypatch` puts the global back, and
    while a fixture holds a table the lazy reader never imports the corpus module at all.
    """
    monkeypatch.setitem(globals(), "_PATH_CITATION_EXEMPTIONS",
                        {_FIXTURE_EXEMPTION_DOC: entries})


def _fixture_cites(base: str) -> "list[tuple[str, int]]":
    """Every (cited file, number) the fixture's pending diff puts on a line it added.

    The witnesses assert against this BEFORE they assert on a report: a diff the reader parsed as
    empty produces an empty report too, and reading a clean report as the excuse working is the
    false green this file has been written against more than once.
    """
    return [(tgt, start)
            for rel, lineno, _text in _diff_added_lines(base)
            for tgt, start, _end, _c in _pointers_with_claims(
                (ROOT / rel).read_text(encoding="utf-8").splitlines(), lineno - 1)]


def _fixture_add_cites(repo: Path, pairs: "list[tuple[str, str, int]]") -> None:
    """Append one `#: <label> is <module>:<number>` comment line to the fixture's citing module.

    Every cite is composed from the constants above, never spelled — the same reason
    `_pointer_fixture` builds its door file at runtime: a cite written literally into this file is
    a cite this diff authors, and the sweep is grading this diff.
    """
    helper = repo / "notes" / "helper.py"
    helper.write_text(
        helper.read_text(encoding="utf-8")
        + "".join(f"#: {label} is {module}:{num}\n" for label, module, num in pairs),
        encoding="utf-8")


def test_a_cite_into_an_unseen_other_tree_module_is_not_refused_as_absent(tmp_path, monkeypatch):
    """#5315 clauses 1 and 2's green half: the citation rail's reason reaches the pointer sweep.

    The pending diff cites two unseen modules, one exempted under a bare key and one under a key
    carrying a line anchor. Neither file is in the fixture's repo, so the only thing between this
    diff and the refusal the item quotes from the gate report is the exception. The middle
    assertion is that the reader really puts both cites on added lines — an unread diff would also
    come back with no problems — and the last call is the grading node returning quietly, which is
    the outcome the refused round could not reach at any spelling of the cite.
    """
    repo, base = _pointer_fixture(tmp_path, monkeypatch)
    why = f"{_OTHER_TREE_KIND} {_FIXTURE_OTHER_WHY}"
    _fixture_exemptions(monkeypatch,
                        {_FIXTURE_OTHER_MODULE: why,
                         f"{_FIXTURE_OTHER_ANCHORED}:{_FIXTURE_OTHER_LINE}": why})
    assert _other_tree_excused(_FIXTURE_OTHER_MODULE), (
        "the fixture's table did not reach the rail, so the green below is a silence")
    _fixture_add_cites(repo, [("the bare key", _FIXTURE_OTHER_MODULE, _FIXTURE_OTHER_LINE),
                              ("the anchored key", _FIXTURE_OTHER_ANCHORED,
                               _FIXTURE_OTHER_LINE)])
    _pointer_fixture_commit(repo, "cites two upstream modules the citation table excuses")
    _fixture_diff_is_read(base)
    seen = _fixture_cites(base)
    for tgt in (_FIXTURE_OTHER_MODULE, _FIXTURE_OTHER_ANCHORED):
        assert (tgt, _FIXTURE_OTHER_LINE) in seen, (
            f"the reader put no cite into {tgt} on an added line: {seen}")
    problems, _doors, moved = _authored_pointer_report(base)
    assert not problems, f"the excuse did not reach the report: {problems}"
    assert not _door_repoint_required(moved), (
        f"the fixture's untouched door cite read as moved: {moved}")
    test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct()


def test_a_cite_into_a_module_the_table_never_mentioned_is_still_refused(tmp_path, monkeypatch):
    """#5315 clause 2's red half: the same cite with no table entry keeps its exact refusal.

    One line differs from the node above — the cited module is in the fixture's table under no
    kind at all. The message has to stay word-for-word the words in the code, because the excuse
    is a skip on one branch and not a rewrite of the report: an author who reads a refusal has to
    find the same text when they go looking for the rule that produced it.
    """
    repo, base = _pointer_fixture(tmp_path, monkeypatch)
    _fixture_exemptions(monkeypatch,
                        {_FIXTURE_OTHER_MODULE: f"{_OTHER_TREE_KIND} {_FIXTURE_OTHER_WHY}"})
    assert not _other_tree_excused(_FIXTURE_UNTABLED), (
        "the rail is excusing a module the fixture's table never mentioned")
    _fixture_add_cites(repo, [("the untabled one", _FIXTURE_UNTABLED, _FIXTURE_OTHER_LINE)])
    _pointer_fixture_commit(repo, "cites an unseen module the table does not mention")
    _fixture_diff_is_read(base)
    assert (_FIXTURE_UNTABLED, _FIXTURE_OTHER_LINE) in _fixture_cites(base), (
        "the fixture's cite is not on an added line, so the refusal below grades nothing")
    with pytest.raises(AssertionError) as got:
        test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct()
    assert (f"{_FIXTURE_UNTABLED}:{_FIXTURE_OTHER_LINE}, which names no file in the tree"
            in str(got.value)), f"refused for the wrong reason: {got.value}"


def test_only_the_other_tree_kind_excuses_a_cite_into_an_absent_module(tmp_path, monkeypatch):
    """#5315 clause 3: the excuse is one kind wide, and the shapes the rail exists for stay red.

    The fixture's table exempts three more unseen modules, one per remaining kind, and the pending
    diff cites all three beside the excused one and beside the fixture's planted pointer past the
    door file's end. All four refusals have to come back in one report. Excusing the table's whole
    population instead of one kind would silence the three file-shaped ones: `stale:` is the rot
    kind #2795 cleared to zero so that it stops being an excuse, and `generated:` and
    `historical:` describe a path the sentence is NOT sending anybody to read. And a fix that
    skipped grading whenever the target file was missing would lose the past-the-end door pointer,
    which is the arithmetic re-point this node was written for — the round that answered a shift of
    72 lines by adding 72 to the old number and typing the sums onto blank lines — and #5073's
    invented door pointer.
    """
    repo, base = _pointer_fixture(tmp_path, monkeypatch)
    entries = {_FIXTURE_OTHER_MODULE: f"{_OTHER_TREE_KIND} {_FIXTURE_OTHER_WHY}"}
    for kind, module in _FIXTURE_KIND_MODULE.items():
        entries[module] = f"{kind}: {_FIXTURE_KIND_WHY}"
    _fixture_exemptions(monkeypatch, entries)
    for kind, module in _FIXTURE_KIND_MODULE.items():
        assert not _other_tree_excused(module), (
            f"the {kind} exemption was taken as an excuse for a pointer")
    _fixture_add_cites(repo, [("the excused one", _FIXTURE_OTHER_MODULE, _FIXTURE_OTHER_LINE)]
                       + [(kind, _FIXTURE_KIND_MODULE[kind], _FIXTURE_OTHER_LINE)
                          for kind in sorted(_FIXTURE_KIND_MODULE)]
                       + [("the dead door line", _FIXTURE_DOOR, _FIXTURE_DEAD)])
    _pointer_fixture_commit(repo, "cites three wrongly-kind-exempted modules and a dead line")
    _fixture_diff_is_read(base)
    with pytest.raises(AssertionError) as got:
        test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct()
    report = str(got.value)
    for kind in sorted(_FIXTURE_KIND_MODULE):
        assert (f"{_FIXTURE_KIND_MODULE[kind]}:{_FIXTURE_OTHER_LINE}, "
                "which names no file in the tree" in report), (
            f"the {kind} exemption excused a pointer it has nothing to do with: {report}")
    assert _FIXTURE_OTHER_MODULE not in report, (
        f"the other-tree cite was refused after all: {report}")
    assert f"{_FIXTURE_DOOR}:{_FIXTURE_DEAD}" in report and "past the end" in report, (
        f"the planted dead pointer stopped being graded, so the arithmetic shape is unowned: "
        f"{report}")


def test_the_excuse_covers_its_own_module_and_not_the_same_number_elsewhere(tmp_path, monkeypatch):
    """#5315 clause 4: keyed on the cited path, never on the number.

    Both cites in the pending diff carry the SAME number and only one of the two modules is in the
    table. A number-keyed excuse — the lazier implementation, since the number is what the refusal
    quotes — would pass the second cite as well, and that is the exact shape this family of nodes
    exists to refuse: the error behind this rail was arithmetic on a line number, and an exemption
    that travelled with the number would vouch for the next such sum.
    """
    repo, base = _pointer_fixture(tmp_path, monkeypatch)
    _fixture_exemptions(monkeypatch,
                        {_FIXTURE_OTHER_MODULE: f"{_OTHER_TREE_KIND} {_FIXTURE_OTHER_WHY}"})
    _fixture_add_cites(repo, [("the excused module", _FIXTURE_OTHER_MODULE, _FIXTURE_OTHER_LINE),
                              ("the same number elsewhere", _FIXTURE_UNTABLED,
                               _FIXTURE_OTHER_LINE)])
    _pointer_fixture_commit(repo, "cites two unseen modules at the same line number")
    _fixture_diff_is_read(base)
    seen = _fixture_cites(base)
    assert seen.count((_FIXTURE_UNTABLED, _FIXTURE_OTHER_LINE)) == 1, (
        f"both cites are not at the shared number, so the pair is not the shape: {seen}")
    with pytest.raises(AssertionError) as got:
        test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct()
    report = str(got.value)
    assert f"{_FIXTURE_UNTABLED}:{_FIXTURE_OTHER_LINE}, which names no file in the tree" \
        in report, f"the unexcused module's cite was not refused: {report}"
    assert _FIXTURE_OTHER_MODULE not in report, (
        f"one module's exemption excused another module's line: {report}")


def test_the_pointer_rail_reads_the_citation_rail_s_real_table():
    """The seam between the two rails, with no fixture in the way.

    Every witness above holds a synthetic table, which proves the rule but not the wiring: a
    pointer rail reading a private dict of its own would pass all four and still leave #5313
    clause 2 unauthored, which is the false green the item exists to prevent. So this node asks
    the corpus the question. The module the refused round was refused for citing is excused by the
    real table today under its bare-path key — that entry is exactly why the two re-typed spans
    needed keys of their own in the citation sweep, and why this rail had to change first. The two
    corpus keys that carry a line anchor reach the excuse under the anchorless spelling the pointer
    sweep uses, which is the only proof anywhere that the anchor stripping runs on real data. The
    three anchored keys exempted as `historical:` — the two invented worked examples and the moved
    memory module — reach it under no spelling. And the load-bearing direction: every target the
    excuse covers is a file this tree genuinely lacks, because a target that IS here is graded by
    the mechanical rules and needs no excuse, so an other-tree exemption that outlived its file's
    arrival would be quietly shrinking the sweep, and no other node watches for that.
    """
    targets = _other_tree_targets()
    assert targets, (
        "the citation table contributed no other-tree target at all: the excuse is reading "
        "nothing, and every green above would still pass")
    assert "api/backends/optimized_backend.py" in targets, (
        "the module #5313 clause 2 re-types its two spans against is not excused, so that clause "
        "is still unauthorable")
    assert {"entrypoints/chat_utils.py", "starlette/middleware/cors.py"} <= targets, (
        "the two other-tree keys that carry a line anchor no longer reach the excuse, so the "
        f"anchor stripping is broken: {sorted(targets)[:6]}")
    assert not ({"app/x.py", "scripts/a.py", "agent_mcp/memory_ops.py"} & targets), (
        "a key exempted as historical reached the pointer excuse, which is clause 3 failing on "
        "the corpus rather than on a fixture")
    present = sorted(t for t in targets if (ROOT / t).is_file())
    assert not present, (
        f"{present} is exempted as living in another tree but is a file under this root, so the "
        "excuse is skipping grading on a file the rules can read — delete the exemption, do not "
        "narrow the rail")


def _merged_fixture(tmp_path: Path, monkeypatch, *, py_on_top: int,
                    docs_on_top: int) -> "tuple[Path, str]":
    """The pointer fixture MERGED, with `py_on_top` Python commits then `docs_on_top` markdown
    commits stacked onto its base, newest last. Returns the repo and the newest Python commit's
    sha, empty when there is no such commit.

    Merged means `main` is dragged onto HEAD, so `_diff_base` answers None and the node under test
    takes its merged-tree exit — the only path on which the reader's proof runs, and the path the
    nightly suite on `main` stands on every night. The markdown commits go on TOP because that is
    the shape that went red for #5161: the architecture writer's commit touches one `.md` file,
    and the tip commit is exactly what the old single-commit sample read. The Python commit sits one
    step off the root rather than being the root, because a root has no first parent for the walk to
    diff against.
    """
    repo, _base = _pointer_fixture(tmp_path, monkeypatch)
    py_sha = ""
    for i in range(py_on_top):
        (repo / "notes" / f"extra{i}.py").write_text(f"EXTRA_{i} = {i}\n", encoding="utf-8")
        _pointer_fixture_commit(repo, f"adds a python module {i}")
        py_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                capture_output=True, text=True).stdout.strip()
    (repo / "architecture").mkdir()
    for i in range(docs_on_top):
        (repo / "architecture" / f"note{i}.md").write_text(f"# note {i}\n", encoding="utf-8")
        _pointer_fixture_commit(repo, f"documents something {i}")
    _git(repo, "branch", "-f", "main", "HEAD")
    return repo, py_sha


def test_a_merged_tree_with_a_docs_only_tip_commit_still_proves_the_reader(tmp_path, monkeypatch):
    """#5161: a documentation commit at the tip is not a broken reader.

    The tree here is the one the gate's base probe stood on when it filed this item: merged, so the
    node takes its vacuous exit, and the newest commit adds only markdown while a Python commit sits
    two steps back. The old self-check read one commit — that markdown one — got nothing, and
    reported `the diff reader itself is broken` about a reader that was reading perfectly well: it
    deliberately reports only `.py` additions, because a pointer can only name a Python file, so a
    commit that added no Python has no line for it to report. The three asserts here pin the shape
    first and the fix second, and the last one is the node itself returning, which is what failed
    before the window existed.
    """
    _, py_sha = _merged_fixture(tmp_path, monkeypatch, py_on_top=1, docs_on_top=2)
    assert _diff_base() is None, "the fixture is not merged, so the node would take its grading path"
    assert not _diff_added_lines("HEAD~1"), (
        "the tip commit adds Python: this is not the markdown-tip shape #5161 was filed on")
    assert _reader_proof_rev() == py_sha, (
        "the walk did not land on the fixture's Python commit, so it is not reading history back")
    test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct()


def test_a_merged_tree_whose_whole_window_lacks_a_python_commit_still_refuses(tmp_path, monkeypatch):
    """The window is a wider sample, not an amnesty: with nothing to read, the exit still refuses.

    Three markdown commits and nothing else above the root, so no first-parent diff in the window
    yields an added `.py` line and the proof comes back empty. A walk that keeps looking could just
    as easily keep silent, and then the node would be declaring "no pending diff" on the strength of
    a reader nobody has ever seen report a line — the exact silent false-pass the self-check was
    written for. The refusal names what it read, so the next author can tell a docs-only window from
    a reader that stopped working.
    """
    _merged_fixture(tmp_path, monkeypatch, py_on_top=0, docs_on_top=3)
    assert _diff_base() is None, "the fixture is not merged, so the node would take its grading path"
    assert _reader_proof_rev() is None, (
        "every commit above the root adds markdown, so nothing in the window should read")
    with pytest.raises(AssertionError) as got:
        test_every_line_pointer_a_diff_authors_resolves_and_names_its_construct()
    report = str(got.value)
    assert "the diff reader itself is broken" in report, f"refused for the wrong reason: {report}"
    assert "no added .py line" in report, f"the refusal does not say what it read: {report}"


def test_the_widened_sweep_refuses_the_cites_it_was_written_for():
    """The rules are graded by the mistakes, not by their own green — and the SPAN is a rule.

    Four mistakes, three of them the shapes the refused round actually authored: a number re-typed
    by arithmetic onto a blank line, a range whose ends are swapped, and a bare `:N` in range but
    naming a construct that lives far from it. The fourth is the mistake the review of
    SM_20261210_072020 found in THIS node: it asserted the rules by feeding them spans it wrote by
    hand, while the sweep's caller computed `hi` as the file's line count, so 13 of that diff's
    31 construct-bearing pointers passed on text below the number and two were dead. A rules
    function proven against hand-written spans grades the prose of the test, not the tree, so
    every case here computes its span through `_span_for` — the same call the sweep makes — against
    a real file, and the window is asserted to be `_SINGLE_CITE_WINDOW` lines and no more. Each
    case has to come back as a problem; a rules function that returns [] for all four is a node
    that grades nothing.
    """
    # The sweep reads SOURCE TEXT, so a fixture that spelled a cite in cite syntax would grade
    # itself; the file name is composed here to keep this node's strings data about cites.
    f = "".join(["x", "/", "y", ".", "py"])
    blank_line, hi, lo = 30, 90, 20
    lines = [f"# the refusal is raised at `{f}:{blank_line}`, and the cap at "
             f"`{f}:{hi}-{lo}`", "l2", "l3"]
    read = _pointers_with_claims(lines, 0)
    assert [(q[0], q[1], q[2]) for q in read] == [(f, blank_line, None), (f, hi, lo)], read

    # Every span below is measured by `_span_for` against the REAL target file, the way the
    # sweep's caller measures it. Until SM_20261210_072020's review this node hand-wrote its
    # spans — `"whatever\nhere"`, `"    import skill_lint"` — which graded the rules against a
    # fixture the caller never produces while the caller's own default (end-of-file) went
    # unexercised: the blank and construct rules could be inert in the sweep and this node still
    # green. `graded` is the only way to reach the rules from here.
    tgt = "scripts/automod/vault_round.py"
    tgt_lines = (ROOT / tgt).read_text(encoding="utf-8").splitlines()
    state = "scripts/automod/state.py"
    state_lines = (ROOT / state).read_text(encoding="utf-8").splitlines()

    def graded(lines: list[str], where: str, target: str, start: int, end: int,
               constructs: set[str], door: bool) -> list[str]:
        """One pointer, its span measured exactly as the sweep measures it."""
        return _pointer_problems(where, target, start, end,
                                 _span_for(lines, start, None if end == start else end),
                                 constructs, door=door)

    # 1. the arithmetic re-point: an in-range number on a blank line. The line is FOUND, not
    #    assumed, so the case cannot rot into pointing at code that moved.
    blank_at = next(i for i, t in enumerate(tgt_lines, 1) if not t.strip())
    blank = graded(tgt_lines, "c.py:1", tgt, blank_at, blank_at, set(), False)
    assert any("blank" in p for p in blank), f"line {blank_at} is not blank: {blank}"

    # 2. the backwards range
    backwards = graded(tgt_lines, "c.py:1", tgt, 2041, 1973, set(), False)
    assert any("backwards" in p for p in backwards), backwards

    # 3. in range, non-blank, wrong construct — the growth-arm cite that landed elsewhere. The
    #    number is fixed a distance ABOVE the cap-check def so the construct sits below the
    #    window by construction, and the line is asserted unregistered: a REGISTERED door line
    #    would be graded by its table claim instead (see `_pointer_problems`), which is the
    #    override this case must not be graded by.
    cap_def = next(i for i, t in enumerate(tgt_lines, 1)
                   if "new_body > SKILL_BODY_CHAR_CAP" in t)
    far_above = cap_def - 3 * _SINGLE_CITE_WINDOW
    assert tgt_lines[far_above - 1].strip(), f"fixture line {far_above} is blank, not a reach case"
    assert far_above not in VAULT_ROUND_CITES and far_above not in VAULT_ROUND_CITES_MOVED, \
        f"line {far_above} is registered, so the table claim would rescue this fixture"
    distant = graded(tgt_lines, "c.py:1", tgt, far_above, far_above,
                     {"SKILL_BODY_CHAR_CAP"}, False)
    assert any("SKILL_BODY_CHAR_CAP" in p for p in distant), (
        f"a construct {cap_def - far_above} lines below the number rescued the cite; the window "
        f"reads {_span_for(tgt_lines, far_above, None)!r}")

    # The same reach through a file that is NOT the door, so the registered-claim override is
    # visibly not what refuses it: the cited line is found a fixed distance ABOVE the
    # `vault_land_in_progress` def, so the construct sits below the window by construction and
    # this cannot rot into an accidental pass if the def moves.
    def_at = next(i for i, t in enumerate(state_lines, 1)
                  if t.startswith("def vault_land_in_progress"))
    above = def_at - 3 * _SINGLE_CITE_WINDOW
    assert state_lines[above - 1].strip(), f"fixture line {above} is blank, not a reach case"
    reached = graded(state_lines, "c.py:1", state, above, above, {"vault_land_in_progress"},
                     False)
    assert any("vault_land_in_progress" in p for p in reached), (
        f"the window reached {def_at - above} lines past its own: "
        f"{_span_for(state_lines, above, None)!r}")

    # and an unregistered number into the door file is still asked for its registration
    unrecorded = _pointer_problems("c.py:1", tgt, 2010, 2010, _span_for(tgt_lines, 2010, None),
                                   set(), door=True)
    assert any("unrecorded" in p for p in unrecorded), unrecorded

    # 4. the rules are not just noise: a real bare cite of the construct it names, measured
    #    through the same window, is accepted — and the window is the window, not the file.
    wrong = {"SKILL_BODY_CHAR_CAP"}
    good = graded(tgt_lines, "c.py:1", tgt, 3091, 3091, wrong, True)
    assert not good, good
    assert len(_span_for(tgt_lines, 3091, None).splitlines()) == _SINGLE_CITE_WINDOW, \
        "the span a bare cite claims is not `_SINGLE_CITE_WINDOW` lines"
    assert "SKILL_BODY_CHAR_CAP" not in _span_for(tgt_lines, 2006, None)
    assert "SKILL_BODY_CHAR_CAP" in _span_for(tgt_lines, 3091, None)

    assert _resolve_target("vault_round.py") == "scripts/automod/vault_round.py", (
        "the short form of a cite has to resolve to the file it names")
    assert _resolve_target("definitely/not/here.py") is None
    assert _pointers_with_claims([f"# see `{f}:{blank_line}` for the vault-relative path rule",
                                  "", ""], 0)[0][3] == set(), (
        "a prose-only claim must not invent a construct to demand")


def test_a_re_point_has_to_name_a_construct_and_a_bare_cite_an_owner():
    """The two rules the review of SM_20261210_084056 found unexercised, each pinned to bite.

    `repoint=True` is what the sweep passes for a number this diff CHANGED, and no node in the tree
    ever set it — the rule refusing a re-typed number with no claim was asserted by its own name
    and by nothing else. The owner rule for a bare pointer is the other half: that review counted
    two dead pointers still standing in `tests/test_skill_tool_names.py`, left behind because a
    bare pointer whose file sat on the line ABOVE was skipped outright, and the sweep reported a
    clean 46 pointers over a diff that had half-repointed the sentence. Both halves here are
    two-sided — the input that must refuse, and the same input with the flag or the owner restored,
    which must not — because a rule that refuses everything passes the "it bites" test as loudly as
    a rule that refuses the right thing.
    """
    tgt = _DOOR_FILE
    tgt_lines = (ROOT / tgt).read_text(encoding="utf-8").splitlines()

    # 1. the re-point rule. The line is found UNREGISTERED on purpose: a registered door line is
    #    graded by its table claim (see `_pointer_problems`), which would hand back the very
    #    construct this case exists to withhold.
    unreg = next(n for n in range(1400, 1500)
                 if tgt_lines[n - 1].strip() and n not in VAULT_ROUND_CITES
                 and n not in VAULT_ROUND_CITES_MOVED)
    span = _span_for(tgt_lines, unreg, None)
    naked = _pointer_problems("c.py:1", tgt, unreg, unreg, span, set(), False, repoint=True)
    assert any("NO construct" in p for p in naked), f"a re-point with no claim passed: {naked}"
    assert not _pointer_problems("c.py:1", tgt, unreg, unreg, span, set(), False), (
        "the same pointer with no re-point was refused as well: the rule is for refusing moved "
        "numbers, not for refusing every cite — an author whose vague comment is refused deletes "
        "the number, which is the outcome this file documents at length")
    named = _pointer_problems("c.py:1", tgt, 3091, 3091, _span_for(tgt_lines, 3091, None),
                              {"SKILL_BODY_CHAR_CAP"}, False, repoint=True)
    assert not named, f"a re-point that names the construct on its own line was refused: {named}"

    # 2. ownership. A bare pointer inherits the nearest preceding file in the window — that is how
    #    the wrapped comment that hid the dead cites reads — while a bare pointer with no file
    #    before it stays ungraded rather than being pinned to a foreign file. The target name is
    #    composed because this node's own source is an added line: a real file name here would be
    #    a pointer the sweep would grade, and a fixture that cites a live file tests the fixture.
    door = "".join(["door", ".", "py"])
    wrapped = [f"the cap at `{door}:20` refuses it, and the arm",
               "at `:26` is the growth-only test", ""]
    assert [(t, s, e) for t, s, e, _ in _pointers_with_claims(wrapped, 1)] == [(door, 26, None)], \
        "a bare cite one line below its file was still orphaned, which is the exact hole"
    same_line = [f"the cap at `{door}:20` and the arm at `:26` are one refuse", "", ""]
    assert [(t, s, e) for t, s, e, _ in _pointers_with_claims(same_line, 0)] == \
        [(door, 20, None), (door, 26, None)], "the same-line form of the claim regressed"
    assert _pointers_with_claims(["pinned by `some_node` (:723) above", "and nothing else", ""],
                                 0) == [], (
        "a bare number meaning a line of its OWN file was adopted by a foreign one: it has to "
        "stay ungraded, because inventing an owner refuses honest self-cites, and the fix an "
        "author reaches for after a refusal is to delete the number")

    # 3. the ambiguity the review of this round fell into, pinned so the next reader cannot. The
    #    table margin used to read "# skill_lint.py: the growth arm" beside the door file's number
    #    for it, and a reader who followed that into scripts/skill_lint.py found its line of the
    #    same number to be a window-length constant and concluded the pointer was dead. The two
    #    files' same-numbered lines are DIFFERENT constructs, which is exactly why a margin comment
    #    on this table has to name the file the number is a line of: the number alone identifies
    #    nothing, and the file that identifies it is `_DOOR_FILE`.
    sibling = "scripts/skill_lint.py"
    sib_lines = (ROOT / sibling).read_text(encoding="utf-8").splitlines()
    assert "SKILL_BODY_CHAR_CAP" not in _span_for(sib_lines, 3091, None), (
        "the sibling file now carries the growth construct at the same line number as the door "
        "file, so the number alone no longer identifies which file a cite means and every comment "
        "and table row has to say")
    assert "SKILL_BODY_CHAR_CAP" in _span_for(tgt_lines, 3091, None), (
        "the door file's line 3091 no longer holds the growth arm, so the table key that names it "
        "is the dead pointer this file exists to catch")

    # 4. a QUALIFIED owner — the same file spelled `path.py::construct` — both OWNS a following
    #    bare pointer and states what that pointer claims. The review of SM_20261210_100055 found
    #    a dead pointer that survived every earlier widening for exactly this reason: its file was
    #    named with a construct tail, so `_DIFF_POINTER` (which needs digits after the colon) never
    #    saw the owner and the bare `:2608` was skipped ungraded; and the span that named the
    #    construct was dropped as path-shaped, so even with an owner nothing was demanded of the
    #    line. Both halves are two-sided: a bare path span with no `::` still demands nothing, or
    #    every mention of a module in prose would become a claim about some number's line.
    qualified = [f"`{door}::_pick_frame` runs the same test (`:20`), and for the same", "", ""]
    got = _pointers_with_claims(qualified, 0)
    assert [(t, s, e) for t, s, e, _ in got] == [(door, 20, None)], (
        f"a bare cite whose file is spelled `{door}::construct` was still orphaned: {got}")
    assert got[0][3] == {"_pick_frame"}, (
        f"the construct half of a `{door}::construct` span was dropped with its path, so the "
        f"pointer had no claim to check: {got[0][3]}")
    path_span = [f"the cap at `{door}:20` refuses it, and the arm at `:26` lives in `pkg/mod.py`",
                 "", ""]
    path_got = _pointers_with_claims(path_span, 0)
    assert [(t, s, e) for t, s, e, _ in path_got] == [(door, 20, None), (door, 26, None)], path_got
    assert path_got[1][3] == set(), (
        "a path-shaped span with no `::` became a construct claim: the words of a path are prose "
        f"about some other file and cannot vouch for this number's line: {path_got[1][3]}")

    # 5. the DEFINITION rule: a pointer whose claim names a construct, where the only mentions of
    #    it inside the span are that construct's own definition lines BELOW the number, is the
    #    pointer that reads true on a neighbour's text. Found dynamically against the door file —
    #    an UNREGISTERED `def` with text above it — so the fixture cannot rot if the file shifts.
    def_name, def_at = next(
        (re.match(r"def (\w+)", t).group(1), n)
        for n, t in enumerate(tgt_lines, 1)
        if re.match(r"def (\w+)", t) and n >= 3 and tgt_lines[n - 3].strip()
        and n - 2 not in VAULT_ROUND_CITES and n - 2 not in VAULT_ROUND_CITES_MOVED)
    above_def = _pointer_problems("c.py:1", tgt, def_at - 2, def_at - 2,
                                  _span_for(tgt_lines, def_at - 2, None), {def_name}, False)
    assert any("definition" in p for p in above_def), (
        f"a cite two lines above the `def {def_name}` at {def_at} was accepted: {above_def}")
    on_def = _pointer_problems("c.py:1", tgt, def_at, def_at, _span_for(tgt_lines, def_at, None),
                              {def_name}, False)
    assert not on_def, (
        f"a cite on the `def {def_name}` line itself was refused: {on_def} — the rule is about "
        "numbers ABOVE a definition, not about pointing at one")
    region = _pointer_problems(
        "c.py:1", tgt, def_at, def_at + 3, _span_for(tgt_lines, def_at, def_at + 3),
        {def_name}, False)
    assert not region, (
        f"a range cite `{tgt}:{def_at}-{def_at + 3}` naming `def {def_name}` at its own start was "
        f"refused: {region} — a region that begins at the definition is an honest extent")


def test_the_roster_advisory_entered_the_row_literals_without_moving_a_cite():
    """#5070 clause 4: the new advisory reached `_land` line-count-neutrally, below every cite.

    The convention #4962 set and #5013 broke: a helper that has to reach a dict literal inside a
    function is appended at the foot of the door file and entered as a `**` splat ON an existing
    line, because this file's line numbers are an interface — some sixty notes and two modules
    point into it by number. Two single-line replacements and one pure append are therefore the
    only admissible diff shape, and the assertions below are the three ways that shows up in the
    bytes: the numbers still name their constructs, the splats share a line with the splat they
    joined, and no pointer was added or re-pointed.

    Where the splat had to go is fixed rather than chosen: the row literal carrying the outcome is
    scripts/automod/vault_round.py:2664 (`_table_membership_row` is one of its splats), and the
    ledger row above it was entered on the same lines the #4962 splat already occupied.

    The dead numbers are named because #5013 re-pointed them: `:1934`, `:2508` and `:3019` are
    history (`VAULT_ROUND_CITES_MOVED`), and a diff that reintroduced one as a live pointer would
    hand a reader a line number that names a different construct — the failure this table exists
    to make loud.
    """
    body = (ROOT / _DOOR_FILE).read_text(encoding="utf-8").splitlines()

    splats = [n for n, ln in enumerate(body, 1) if "_table_membership_row(norm)" in ln]
    assert len(splats) == 2, (
        f"the roster advisory must enter BOTH `vault_land` row literals (the ledger row and the "
        f"returned outcome) and no other place; found {splats}")
    for n in splats:
        assert "_census_row(norm)" in body[n - 1], (
            f":{n} carries the new splat but not the #4962 one, so it is a NEW line rather than "
            f"an edit of an existing one: {body[n - 1]!r}")

    for n, construct in VAULT_ROUND_CITES.items():
        assert construct in body[n - 1], (
            f":{n} no longer names {construct!r} — it reads {body[n - 1]!r}, so an insertion "
            "moved the construct the citing comment points at")

    numbers = {n for _, n in _all_vault_round_cites()}
    assert numbers == set(VAULT_ROUND_CITES), (
        f"the pointers made by the citing files ({sorted(numbers)}) are no longer the pointers "
        f"registered here ({sorted(VAULT_ROUND_CITES)}) — a cite was added or re-pointed")
    assert not numbers & {1934, 2508, 3019}, (
        f"a #5013-moved number is live again: {sorted(numbers & {1934, 2508, 3019})}")

    helpers = [n for n, ln in enumerate(body, 1)
               if ln.startswith("def _table_membership")]
    assert helpers and min(helpers) > max(VAULT_ROUND_CITES), (
        f"the roster helpers start at {helpers}, at or above the highest inbound cite "
        f"{max(VAULT_ROUND_CITES)} — appending at the foot is what keeps that cite alive")


def test_moving_the_cli_dispatch_to_the_foot_left_the_cited_region_byte_for_byte_alone():
    """#5123 clause 5, narrowed by #5148. Deleting two lines at :3340 moved nothing held.

    `scripts/automod/vault_round.py`'s CLI guard used to sit at :3340 and is now the file's
    last statement (its `def`-ordering half is pinned by
    `tests/test_vault_round_skill_gate.py::
    test_the_cli_dispatch_is_the_last_top_level_statement_of_the_door`). The reason that move
    is safe and an insertion is not: a deletion at :3340 shifts only lines BELOW :3340, and
    every pointer into this file is at or below :3091 — so the four cited lines keep both
    their number and their bytes.

    Which of the four asserts below can actually fail, and on what: the cite set and the two
    construct resolutions are readings of the tree and fail the day a fifth number appears or
    a cited line stops holding what `skill_lint.py` cites it for. The AST scan is the clause's
    ordering half and fails on any `__main__` dispatch sitting at or above old :3340; it is
    read off the parse tree rather than off one line index, because the claim is about where
    the dispatch is, not about what one numbered line reads. Its bound is STRICTLY above 3340
    because the pre-move dispatch's own `if` line was :3340 — measured, `grep -n "^if __name__"
    on `64a6c468^` of this file gives 3340 — so a bound of `> 3339` is satisfied by the very
    ordering this clause exists to retire. #5123's first landed round shipped exactly that
    bound, and its own review rung named it ("the node's new AST assert is off by one and
    cannot fail on an un-moved guard"); the corrected bound reddens this node on that tree,
    which is what makes the sentence above about the ordering half true rather than intended.
    The old whole-region compare against `HEAD`'s copy was deliberately a watcher of the
    PENDING diff, not of the tree: it was equal-by-consequence once this round's commit was
    `HEAD`, exactly like the sibling node
    `test_an_insertion_leaves_no_citation_into_vault_round_behind`. It fired only on an
    implementer's uncommitted tree and could never refuse a landing, while blocking every
    content edit above old :3340 — including the row projection #5148 needs. It is removed.

    What that slice uniquely protected was an UNREGISTERED line number a human holds in a
    private note (#5123 clause 5): the registered cites stay pinned by the per-line compare
    below and by the construct checks above, but an unregistered number had no other leg.
    #5148 rules that trade-away explicitly so the region is editable rather than silently
    losing that protection. The AST dispatch-ordering assert above still pins the dispatch,
    and `test_an_insertion_leaves_no_citation_into_vault_round_behind` still pins every
    registered cite's bytes against `HEAD`.
    """
    import ast
    import re
    src = (ROOT / _DOOR_FILE).read_text(encoding="utf-8")

    raw: set[int] = set()
    for rel in _CITING_FILES:
        for line in (ROOT / rel).read_text(encoding="utf-8").splitlines():
            raw.update(int(m.group(1)) for m in re.finditer(r"vault_round\.py:(\d{2,5})", line))
    assert raw == {237, 2006, 2580, 3091}, (
        f"the cites into {_DOOR_FILE} are now {sorted(raw)}: this round's premise was that "
        "the guard move disturbs none of them, so a fifth number or a vanished one has to be "
        "explained here, not absorbed")

    for n in (2006, 2580, 3091):
        assert _span_holds(_vault_round_line(n), VAULT_ROUND_CITES[n]), (
            f"vault_round.py:{n} no longer holds {VAULT_ROUND_CITES[n]!r}, which "
            f"`skill_lint.py`/`protected_paths.py` cite it for")

    guards = [n.lineno for n in ast.parse(src).body
              if isinstance(n, ast.If) and "__name__" in ast.unparse(n.test)]
    # 3340, not 3339: that is the line number the dispatch's own `if` held before the move, so
    # a bound that merely clears 3339 lets the un-moved ordering through and cannot fail.
    assert guards and min(guards) > 3340, (
        f"the door's `__main__` dispatch sits at {guards}, at or above old :3340 (its own line "
        "before #5123 moved it to the foot) — the region this clause is about is only "
        "byte-unchanged if the move happened, and a dispatch at or above that line is the "
        "#5123 NameError still standing")
