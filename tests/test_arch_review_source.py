"""arch-review — a production doc edits itself, and what keeps that safe.

Every review in this source writes to `~/lloyd`, which is the running tree.
The tests that matter are therefore not about the verdict; they are about the
four rails that decide what survives a turn:

  * the picklist never offers a retired doc, and a group resolves to its own
    lines through the decorated headings the two jobs docs actually use;
  * the scheduler rests a reviewed unit and parks a failing one, and counts a
    failure only when the failure was the unit's;
  * every write but the one doc is reverted, in this repo and in the vault;
  * the doc's own diff is thrown away when it breaks a bound — too large, too
    much deleted, front matter gone, or (for a group) a hunk in somebody
    else's section — and only what survives all of that is committed.

The fixtures build a real git repo and a real vault, because every one of
those rails is `git` behaviour and a mock of it would pin the mock.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from workers.queue import QueueItem
from workers.sources import arch_review as A
from workers.sources._common import DrainActive, TurnTimeout, WORKER_AUTOMOD_BAN


# ── fixtures ─────────────────────────────────────────────────────────────────


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True).stdout


def _init(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")


DOC = """\
---
segment: architecture
type: reference
date: 2026-01-01
---

# The worker jobs

Intro prose that belongs to no section.

## 3. Dispatch — one door onto the autonomy fleet

Dispatch body line one.
Dispatch body line two.

### A subheading inside dispatch

---

Still dispatch, after a horizontal rule.

## 4. Self-modification — the loop that changes Lloyd's own code

Self-mod body.

## 6. Mining — Lloyd's own exhaust back out

Mining body one.
Mining body two.
"""

SOLO = """\
---
segment: architecture
type: reference
date: 2026-01-01
---

# Memory

Body line 1.
Body line 2.
Body line 3.
Body line 4.
Body line 5.
"""


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """A tmp `~/lloyd` and a tmp vault, both git repos, both wired into the
    module and into every collaborator it reaches through."""
    from scripts.automod import backlog as B, state as S

    repo = tmp_path / "lloyd"
    _init(repo)
    arch = repo / "architecture"
    arch.mkdir()
    (arch / "workers-jobs.md").write_text(DOC)
    (arch / "memory.md").write_text(SOLO)
    (arch / "voice.md").write_text(SOLO.replace("# Memory", "# Voice"))
    archive = arch / ".archive"
    archive.mkdir()
    (archive / "groundskeeper.md").write_text("# retired\n")
    (repo / "README.md").write_text("hello\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "seed")

    vault = tmp_path / "obsidian"
    _init(vault)
    for sub in ("backlog", "skills", "autonomy"):
        (vault / sub).mkdir()
        (vault / sub / ".keep").write_text("")
    _git(vault, "add", "-A")
    _git(vault, "commit", "-qm", "seed")

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(A, "LLOYD_HOME", repo)
    monkeypatch.setattr(A, "VAULT_ROOT", vault)
    monkeypatch.setattr(S, "STATE_DIR", state)
    monkeypatch.setattr(S, "LEDGER_PATH", state / "promotions.jsonl")
    monkeypatch.setattr(S, "LOCK_PATH", state / "lock")
    # A doc commit now waits for a round whose gate runs or passed unlanded
    # (`S.round_gates_unlanded`); its evidence is read from here, never from
    # production's round directories.
    monkeypatch.setattr(S, "ROUNDS_DIR", state / "rounds")
    monkeypatch.setattr(B, "BACKLOG_DIR", vault / "backlog")
    # The per-turn change ledger the live-write revert reads (#1462): a tmp
    # root and an empty in-memory cache, so no test reads another's turns.
    from agent_mcp import _change_ledger as CL
    monkeypatch.setattr(CL, "CHANGES_ROOT", tmp_path / "sessions")
    CL.reset()
    return {"repo": repo, "vault": vault, "state": state, "arch": arch,
            "backlog": vault / "backlog", "ledger": state / "promotions.jsonl"}


def await_sync(coro):
    """Drive one coroutine from a sync test."""
    return asyncio.run(coro)


def _item(payload: dict, item_id: int = 1) -> QueueItem:
    return QueueItem(id=item_id, source=A.NAME, kind="unit", priority=62, payload=payload,
                     dedup_key=None, state="running", attempts=1, enqueued_at="",
                     claimed_at=None, claimed_by=None, completed_at=None, error=None)


def _payload(unit: str, kind: str, doc: str, name: str = "", **over) -> dict:
    p = {"unit": unit, "kind": kind, "doc": doc, "name": name, "max_turns": 5,
         "spawn_cap": 5, "max_delta_lines": 400, "max_shrink_pct": 30}
    p.update(over)
    return p


BLOCK = """\
Reviewed it.

DOC_STATUS: {status}
DOC_UPDATED: {updated}
GROUPING: {grouping}
SUMMARY: Checked every path and the two counts.
FILED: {filed}
APPENDED_TO: {appended}
"""


def _block(status="current", updated="yes", grouping="none", filed="none", appended="none"):
    return BLOCK.format(status=status, updated=updated, grouping=grouping,
                        filed=filed, appended=appended)


def _snapshot(repo: Path) -> dict[str, bytes]:
    """Every file under `repo` except `.git`, by repo-relative path."""
    return {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(repo).parts}


def _move_into_checkout(live: Path, wt: Path, before: dict[str, bytes]) -> None:
    """Carry what `edits()` wrote under `live` over to the checkout `wt`, and
    put `live` back as it was.

    The stand-in edits are written against `tree["repo"]` paths because that is
    where the fixtures' `Path`s point; a model is handed the checkout as its
    `Repository:` (#1462), and this is the move that makes the stand-in edit
    where the model does. `live_edits` bypass it — a write that stays on
    production is the case the live watch exists for.
    """
    after = _snapshot(live)
    for rel in sorted(set(before) | set(after)):
        if before.get(rel) == after.get(rel):
            continue
        dst = wt / rel
        if rel in after:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(after[rel])
        else:
            dst.unlink(missing_ok=True)
        src = live / rel
        if rel in before:
            src.write_bytes(before[rel])
        else:
            src.unlink()


def _turn(text: str, *, edits=None, raises: Exception | None = None,
          stop_reason: str = "stop", structured=None, live_edits=None):
    """A stand-in session that really writes, so the git rails see real files.

    `edits` land in the scratch checkout the prompt names (see
    `_move_into_checkout`); `live_edits` land on the live tree, as a human's or
    a landing's write during the turn would."""
    async def run(prompt, **kwargs):
        import re as _re
        run.prompt = prompt
        run.kwargs = kwargs
        m = _re.search(r"^Repository: (\S+)", prompt, _re.M)
        run.worktree = Path(m.group(1)) if m else None
        live = A.repo_root()
        run.live_status_during_turn = None
        if edits is not None:
            before = _snapshot(live)
            edits()
            if run.worktree is not None and run.worktree != live:
                _move_into_checkout(live, run.worktree, before)
        if live_edits is not None:
            live_edits()
        run.live_status_during_turn = _git(live, "status", "--porcelain")
        if raises is not None:
            raise raises
        return {"text": text, "session_id": "20260911_archrevi_ab12",
                "stop_reason": stop_reason, "num_turns": 7, "errors": [],
                "structured": structured, "structured_error": "",
                "finalizer_tokens": 120}
    run.prompt = ""
    run.kwargs = {}
    return run


def _write_item(backlog: Path, item_id: int, *, slug: str, name: str = "",
                tags=("arch-review", "spawned-by-review"), status="draft",
                title="A finding", provenance: str | None = None) -> Path:
    line = A.provenance_line(slug, name) if provenance is None else provenance
    p = backlog / f"{item_id}-{title.lower().replace(' ', '-')}.md"
    p.write_text(
        "---\n"
        f"id: {item_id}\nboard: lloyd\nstatus: {status}\n"
        "tags:\n" + "".join(f"  - {t}\n" for t in tags) +
        "---\n\n"
        f"# {title}\n\n{line}\n\nDetail.\n")
    return p


# ── 1. the interface ─────────────────────────────────────────────────────────


def test_the_source_has_the_interface_the_pool_calls():
    assert A.NAME == "arch-review"
    assert isinstance(A.DEFAULT_PRIORITY, int)
    assert A.LONG_LIVED is True, "an hour-long doc review must be held by the KV gate"
    assert inspect.iscoroutinefunction(A.execute)
    assert inspect.iscoroutinefunction(A.enqueue_if_due)


def test_neither_coroutine_blocks_the_event_loop():
    """The same rule `tests/test_workers_pool.py` applies to every source, and
    applied here to `enqueue_if_due` too — this one shells out to git on the
    tick as well as in the turn."""
    blocking = ("subprocess.run", "subprocess.check_output", "subprocess.call",
                "time.sleep(", "urlopen(")
    for fn in (A.execute, A.enqueue_if_due):
        src = inspect.getsource(fn)
        for pattern in blocking:
            assert pattern not in src, f"{fn.__name__} calls {pattern} on the event loop"


def test_the_toolbox_denies_what_a_doc_review_must_not_do():
    """`Write` is denied because the doc exists: a new file is either a finding
    to file or a stray write. `Task` is denied because a subagent's writes land
    on the parent's turn and would arrive after the diff was measured."""
    for name in WORKER_AUTOMOD_BAN:
        assert name in A.DISALLOWED
    for name in ("Task", "Write", "vault_write", "autonomy_write_task",
                 "research_propose", "graph_refresh", "http_request",
                 # #1326: the scheduler-config write is its own tool now, so the
                 # old name in `DISALLOWED` alone would no longer block a write.
                 "autonomy_config", "autonomy_config_set"):
        assert name in A.DISALLOWED
    for name in ("Bash", "Edit", "Read", "Grep", "Glob", "backlog_write_task",
                 "graph_explain", "graph_affected"):
        assert name not in A.DISALLOWED, f"{name} is how the review does its job"


async def test_inner_voice_is_never_passed_as_a_literal(tree, monkeypatch):
    """`run_prompt_in_session` resolves it from config. A caller that passes a
    literal makes the per-source switch read as broken the one time somebody
    uses it — which is what `deep-research` did."""
    run = _turn(_block())
    monkeypatch.setattr(A, "run_prompt_in_session", run)
    await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert "inner_voice" not in run.kwargs
    assert run.kwargs["source"] == A.NAME
    assert set(A.DISALLOWED) <= set(run.kwargs["extra_disallowed"])
    assert run.kwargs["final_schema"] is A.ARCH_REVIEW_SCHEMA


# ── 2. the picklist ──────────────────────────────────────────────────────────


def test_only_top_level_docs_are_offered(tree):
    slugs = A.doc_slugs(tree["repo"])
    assert slugs == ["memory", "voice", "workers-jobs"]
    assert "groundskeeper" not in slugs, "a doc retired for being wrong is never reviewed"


def test_a_tracked_archive_doc_is_still_not_offered(tree):
    """Five archived docs were tracked when this landed, so "it is gitignored"
    was never the reason they are excluded — the path is."""
    tracked = _git(tree["repo"], "ls-files", "architecture/.archive/")
    assert "groundskeeper.md" in tracked, "the fixture tracks it, as the live tree did"
    assert "groundskeeper" not in A.doc_slugs(tree["repo"])


def test_a_group_names_a_doc_and_a_section(tree):
    cfg = {"groups": ["workers-jobs:Dispatch", "memory:Nope", "bad-entry", "gone:Thing"]}
    units = A.all_units(cfg, tree["repo"])
    ids = [u["unit"] for u in units]
    assert ids[:3] == ["doc:memory", "doc:voice", "doc:workers-jobs"], "docs first, then groups"
    assert "group:workers-jobs:Dispatch" in ids
    assert "group:memory:Nope" in ids, "a bad section is offered and fails at execute time"
    assert "group:gone:Thing" not in ids, "a group whose doc is gone is dropped on the picklist"
    assert not any("bad-entry" in i for i in ids)


# Both jobs docs declare a group's members in the heading line itself —
# `## Watch the machinery: #91 #92 …` — and every member then owns a `| #N |` row
# inside that section. So the expected row set is derived from the heading, never
# typed here: #2806 wrote a literal `range` over its own seven ids into this file,
# and the three members that joined §Watch the machinery months later walked
# straight past it while the check stayed green. One formula, shared by every
# check below, so no membership number is written down twice.
_MEMBER_IDS_IN_HEADING = re.compile(r"#(\d+)")
_MEMBER_ROW = re.compile(r"^\|\s*#(\d+)\s*\|", re.MULTILINE)


def _heading_members(text: str, name: str) -> list[str]:
    """The member ids a group's own `## <Name>: <ids>` heading declares.

    Empty for a heading that names none, which is normal: all four `workers-jobs`
    groups are decorated in prose (`## 3. Dispatch — one door onto the autonomy
    fleet`), so an id-less group contributes no expectation rather than a failing
    one.
    """
    span = A.find_section(text, name)
    if not span:
        return []
    heading = text.splitlines()[span[0] - 1]
    return [f"#{n}" for n in _MEMBER_IDS_IN_HEADING.findall(heading)]


def _assert_rows_cover_the_heading(text: str, name: str, where: str) -> list[str]:
    """Assert each id the heading declares owns a `| #N |` row inside its span.

    `find_section`'s span is what a reviewer is handed, so a declared member whose
    row falls outside it is a member nobody reads. Returns the derived ids so a
    caller can report how many it checked without typing a number.
    """
    span = A.find_section(text, name)
    assert span, (
        f"{where}: no `## ` heading `find_section` resolves for §{name}, so the turn "
        f"would record `section_missing` and file nothing")
    declared = _heading_members(text, name)
    body = "\n".join(text.splitlines()[span[0] - 1:span[1]])
    rows = {f"#{n}" for n in _MEMBER_ROW.findall(body)}
    absent = [i for i in declared if i not in rows]
    assert not absent, (
        f"{where}: §{name} declares {len(declared)} members in its heading and {len(absent)} "
        f"of them ({', '.join(absent)}) have no `| #N |` row inside the span a reviewer is "
        f"shown (lines {span[0]}–{span[1]}) — the group would be reviewed with its "
        f"members' rows outside the lines it can read")
    return declared


def test_the_live_group_list_offers_every_group_the_jobs_doc_declares():
    """#2806, and #2990 after it. The picklist is built from `config.yaml`, and
    until #2806 nothing asked whether `config.yaml` had everything in it.

    `test_a_group_names_a_doc_and_a_section` covers `all_units` over a fixture list,
    so it says what the function does with the names it is handed and nothing about
    whether the real list names the real doc's sections. That gap is how
    §Watch the machinery — `architecture/autonomy-jobs.md`'s eighth group, added at
    `b221481c` with its members' rows already in the doc — sat for four days with no
    unit that could be picked: `find_section` resolved it, so the one direction that
    gets reported (`section_missing`, for a name with no heading) stayed green. Read
    through the production lookup rather than a fixture tree, as
    `test_autonomy_jobs_doc_claims.py::test_every_configured_group_still_resolves_to_a_heading_in_the_doc`
    does, because the pair under test is this checkout's config and this checkout's
    doc. No line numbers are asserted: the membership that matters is the rows the
    heading itself declares, inside the section a reviewer would be handed — and the
    count is derived per group, because the range #2806 typed here over the ids that
    existed then never once asked about the members added after it.
    """
    from workers.sources import get_sources_config

    root = Path(__file__).resolve().parent.parent
    cfg = get_sources_config().get(A.NAME, {}) or {}
    units = A.all_units(cfg, root)
    by_id = {u["unit"]: u for u in units}
    group_ids = [i for i in by_id if i.startswith("group:autonomy-jobs:")]
    mine = [n for slug, n in A.parse_groups(cfg.get("groups")) if slug == "autonomy-jobs"]
    assert len(group_ids) == len(mine), (
        f"config.yaml names {len(mine)} autonomy-jobs groups and `all_units` offered "
        f"{len(group_ids)} ({sorted(group_ids)}) — a configured group that reaches no "
        f"picklist is a group nobody reviews")

    want = "group:autonomy-jobs:Watch the machinery"
    jobs_doc = (root / "architecture" / "autonomy-jobs.md").read_text()
    declared = _heading_members(jobs_doc, "Watch the machinery")
    assert want in by_id, (
        f"{want} is not on the picklist, so the {len(declared)} members §Watch the "
        f"machinery declares in its heading have no unit that can ever be picked. "
        f"Offered groups: {sorted(group_ids)}")
    assert (by_id[want]["kind"], by_id[want]["doc"], by_id[want]["name"]) == (
        "group", "autonomy-jobs", "Watch the machinery")

    checked = _assert_rows_cover_the_heading(jobs_doc, "Watch the machinery",
                                             where="architecture/autonomy-jobs.md")
    assert checked, (
        "§Watch the machinery's heading declares no member id at all, so the row check "
        "just now was handed an empty expectation and proved nothing")

    # The same rule over every configured group, each against its own doc, so a
    # regroup is caught by the heading that changed rather than by a number typed
    # here. A group whose heading names no ids contributes no expectation and is
    # skipped, never failed: the four workers-jobs headings are prose.
    covered, id_less = [], []
    for slug, name in A.parse_groups(cfg.get("groups")):
        text = (root / "architecture" / f"{slug}.md").read_text()
        if not _heading_members(text, name):
            id_less.append(f"{slug}:{name}")
            continue
        _assert_rows_cover_the_heading(text, name, where=f"architecture/{slug}.md")
        covered.append(f"{slug}:{name}")
    assert covered, (
        f"no configured group's heading declared a member id, so the row check proved "
        f"nothing about coverage; skipped as id-less: {id_less}")
    assert [c for c in covered if c.startswith("autonomy-jobs:")], (
        f"every autonomy-jobs group lists its members both in its own heading and in "
        f"§The functions, and not one of them did — covered: {covered}, skipped as "
        f"id-less: {id_less}")


def test_a_seeded_missing_row_breaks_the_group_list_offers_check(tmp_path):
    """The derived rule has to be able to fail, and has to say who went missing.

    Dropping one member's row while its id stays in the heading is the way a
    hand-kept doc goes wrong, and nothing else in either doc contradicts it. The
    live doc passes the very call the seeded copy raises on, so the failure is a
    property of the rule and not of the fixture.
    """
    root = Path(__file__).resolve().parent.parent
    live = (root / "architecture" / "autonomy-jobs.md").read_text()
    name = "Watch the machinery"
    declared = _heading_members(live, name)
    assert declared, (
        f"§{name}'s heading declares no members, so there is nothing here to seed")

    _assert_rows_cover_the_heading(live, name, where="the live architecture/autonomy-jobs.md")

    victim = declared[-1]
    lines = live.splitlines()
    kept = [l for l in lines if not re.match(rf"^\|\s*{re.escape(victim)}\s*\|", l)]
    assert len(kept) == len(lines) - 1, (
        f"seeding was to remove exactly the {victim} row and removed "
        f"{len(lines) - len(kept)} lines, so the copy would prove nothing")
    copy = tmp_path / "autonomy-jobs.md"
    copy.write_text("\n".join(kept) + "\n")

    with pytest.raises(AssertionError) as ei:
        _assert_rows_cover_the_heading(copy.read_text(), name,
                                       where=f"the seeded copy {copy.name}")
    assert victim in str(ei.value), (
        f"the check failed but never named the member it missed: {ei.value}")


@pytest.mark.parametrize("heading,want", [
    ("## Distil: #38 #42 #39", "distil"),
    ("## 6. Mining — Lloyd's own exhaust back out", "mining"),
    ("## 3. Dispatch — one door onto the autonomy fleet", "dispatch"),
    ("## Build the graph: #24, #51", "build the graph"),
    ("## Plain", "plain"),
])
def test_a_decorated_heading_still_matches_its_name(heading, want):
    """Both jobs docs list their members in the heading, and that list changes
    whenever a member does. Matching the whole line would make every regroup a
    `section_missing`."""
    assert A.heading_key(heading.removeprefix("## ")) == want


def test_a_section_runs_to_the_next_level_two_heading(tree):
    text = (tree["arch"] / "workers-jobs.md").read_text()
    start, end = A.find_section(text, "Dispatch")
    lines = text.splitlines()
    assert lines[start - 1].startswith("## 3. Dispatch")
    assert lines[end].startswith("## 4."), "it ends on the line before the next `## `"
    body = "\n".join(lines[start:end])
    assert body.rstrip().endswith("Still dispatch, after a horizontal rule.")
    assert "### A subheading inside dispatch" in body, "a ### belongs to its section"
    assert "---" in body, "a horizontal rule does not end a section"
    assert "Self-modification" not in body


def test_the_last_section_runs_to_end_of_file(tree):
    text = (tree["arch"] / "workers-jobs.md").read_text()
    start, end = A.find_section(text, "Mining")
    assert end == len(text.splitlines())


def test_a_missing_heading_is_none(tree):
    assert A.find_section((tree["arch"] / "workers-jobs.md").read_text(), "Nope") is None


# ── 3. the scheduler ─────────────────────────────────────────────────────────


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")


def test_never_reviewed_comes_first_then_oldest(tree):
    units = [{"unit": f"doc:{s}", "kind": "doc", "doc": s, "name": ""}
             for s in ("a", "b", "c")]
    state = {"doc:a": {"last_reviewed_at": _iso(40)}, "doc:b": {"last_reviewed_at": _iso(90)}}
    got = A.pending_units(units, state, now=time.time(), interval_days=30,
                          retry_spacing=1, max_attempts=3)
    assert [u["unit"] for u in got] == ["doc:c", "doc:b", "doc:a"]


def test_a_recently_reviewed_unit_rests(tree):
    row = {"last_reviewed_at": _iso(5)}
    assert not A.is_pending(row, now=time.time(), interval_days=30,
                            retry_spacing=1, max_attempts=3)
    assert A.is_pending(row, now=time.time(), interval_days=1,
                        retry_spacing=1, max_attempts=3)


def test_three_failures_park_a_unit_until_the_spacing_elapses():
    now = time.time()
    row = {"attempts": 3, "last_attempt_at": _iso(0.01)}
    assert not A.is_pending(row, now=now, interval_days=30, retry_spacing=21600, max_attempts=3)
    old = {"attempts": 3, "last_attempt_at": _iso(1)}
    assert A.is_pending(old, now=now, interval_days=30, retry_spacing=21600, max_attempts=3)


def test_daily_max_is_counted_from_the_ledger(tree):
    """From the ledger, not a counter in the state file: the ledger is what
    survives the state file being deleted, and `daily_max` bounds how much of
    the board one day may rewrite."""
    from scripts.automod import state as S
    for age in (0.1, 0.5, 2.0):  # hours ago... the third is 2 days
        S.append_event({"event": "arch_review", "unit": "doc:x",
                        "ts": time.time() - age * 86400})
    S.append_event({"event": "gate", "round_id": "SM_x"})
    assert A.reviews_today(tree["ledger"]) == 2


# ── 4. the prompt ────────────────────────────────────────────────────────────


def _prompt_for(tree, unit, kind, name="", **kw):
    text = (tree["arch"] / f"{unit}.md").read_text()
    section = A.find_section(text, name) if kind == "group" else None
    heading = (text.splitlines()[section[0] - 1].removeprefix("## ") if section else "")
    return A.build_prompt(
        {"kind": kind, "doc": unit, "name": name}, head="abc1234",
        last_reviewed=kw.get("last_reviewed", ""), doc_lines=len(text.splitlines()),
        section=section, heading=heading, already_filed=kw.get("already_filed", []),
        groups_config=kw.get("groups_config"), spawn_cap=5, max_delta_lines=400,
        max_shrink_pct=30, today="2026-09-11", root=tree["repo"])


def test_a_doc_prompt_carries_its_slug_tags_and_provenance_rule(tree):
    p = _prompt_for(tree, "memory", "doc",
                    already_filed=[{"id": 41, "title": "Fix the memory doc"}])
    assert "architecture/memory.md" in p
    assert "`arch-review`, `spawned-by-review`, `memory`" in p
    assert "Found reviewing architecture/memory.md" in p
    assert "#41 Fix the memory doc" in p
    assert "never" in p and "git commit" in p
    assert "DOC_STATUS: <current|stale|superseded|aspirational>" in p
    assert "GROUPING: <none>" in p, "a whole doc has no grouping question"
    assert "Review log" in p


def test_the_prompt_makes_the_reviewer_read_the_window_clamp_before_quoting(tree):
    """A `days=90` answer over a 10.8-day store is not a 90-day measurement.

    Step 1 tells the reviewer to check a doc's stated numbers against the live
    health routes. Measured 2026-10-03, `/api/workers/health?days=90` named no
    clamp at all (`['days', 'initialized', 'sources']`) over a `workers.db`
    whose oldest run row was 10.8 days old — so any `fail_rate` or `gpu_hours`
    it copied into an architecture doc was a ~11-day figure carrying a 90-day
    label, and the doc became the durable record of the wrong span. #2127 put
    the pair on that route; this pins the half that makes it useful: the step
    reading the route is told to read the clamp FIRST.
    """
    p = _prompt_for(tree, "memory", "doc")
    curl = p.index("curl -s 'localhost:8080/api/workers/health?days=7'")
    named = p.index("window_clamped_to_hours")
    assert named > curl, "the clamp is named where the route is being curled"
    assert named < p.index("Then check the unit **against itself**"), (
        "the rule belongs to step 1's accuracy pass, where the curl lives")
    assert ("BEFORE quoting any per-source or per-task figure from those routes "
            "as an N-day number") in p
    assert "under `fleet` on `/api/autonomy/health`" in p, (
        "the two routes carry the pair at different depths — top level here, "
        "under `fleet` there — and naming only one path lets the reviewer read "
        "one route's field as the other's absence")


#: The two spellings step 4 has to teach, written as the SAME claim about the same
#: constant so the directory is the only difference a reviewer can see between them.
#: The slash-bearing one resolves against a real file and the architecture suite's span
#: rule grades it; the bare-basename one is the shape that reddened the suite twice
#: under #5164, because `cited_citations` skips any span whose path has no "/" in it.
GRADED_ANCHOR_EXAMPLE = "`RECORDED_SESSION_SLUG` at `scripts/autoresearch/bench_runner_sdk.py:356`"
UNGRADED_ANCHOR_EXAMPLE = "`RECORDED_SESSION_SLUG` at `bench_runner_sdk.py:356`"


@pytest.mark.parametrize("shape", ["doc", "group", "big_doc"])
def test_the_fix_step_says_what_a_re_pointed_line_number_must_be_spelled_as(tree, shape):
    """#5164: a re-pointed number is only an improvement if a rail can read the new one.

    Step 1 names a line number as a claim to check and step 4 is the step that edits the
    doc, but nothing in the prompt ever said what a CORRECTED number has to be spelled
    as. So the pass that found a stale number wrote the replacement in whatever shape fit
    the line, and `doc:background-runs` and `doc:backlog` each landed a number on a bare
    basename (7f17366db, 5875dd132): `cited_citations` skips any span whose path carries
    no directory, so neither number was graded by the resolution node, the span rule or
    the line-count check — the doc read as verified and never was, and
    `test_the_corpus_writes_no_line_citation_a_rail_cannot_read` reddened the suite on
    the commit this job's own runner makes. Patching the doc cannot hold: the next
    refresh re-points the next number the same way, which is exactly what happened
    between the two commits. The writer is the only durable place to fix it.

    Four things are pinned, all inside the fix step and for every unit shape, since a
    group review re-points citations too. BOTH admissible spellings are exemplified
    rather than merely named — a rule that only named the good form left the reviewer to
    invent the bad one. The graded example comes BEFORE the refused one, or a skimming
    reviewer copies the second spelling it just read. The rule says WHY the basename form
    is unread, or it reads as house style and the next reviewer re-points anyway. And the
    root-level case is named, because `config.yaml` has no slash-bearing spelling at all
    and a rule that implies otherwise gives no way to comply for the very file that
    motivated it.
    """
    if shape == "big_doc":
        (tree["arch"] / "memory.md").write_text(SOLO + "filler\n" * 800)
        p = _prompt_for(tree, "memory", "doc")
    elif shape == "group":
        p = _prompt_for(tree, "workers-jobs", "group", "Dispatch")
    else:
        p = _prompt_for(tree, "memory", "doc")
    flat = _joined(p)
    fix = flat.index("**4. Fix the doc.**")
    end = flat.index("**5. End your final message")
    graded = flat.index(GRADED_ANCHOR_EXAMPLE)
    refused = flat.index(UNGRADED_ANCHOR_EXAMPLE)
    key_path = flat.index("`workers.sources.board-steward.apply`")
    assert fix < graded < end, (
        "the slash-bearing example is not inside the step that edits the doc, so the "
        "reviewer meets it outside the place the edit is actually made")
    assert fix < refused < end, (
        "the refused spelling is named outside the fix step: a reviewer told only in the "
        "accuracy pass what not to write is left with nothing to write instead")
    assert fix < key_path < end, (
        "the key-path form is not inside the fix step, so a root-level file has no "
        "admissible spelling at the moment the number is being re-typed")
    assert graded < refused, (
        "the admissible spelling has to be on the page before the shape it replaces, or a "
        "reviewer skimming the bullet copies the second spelling into the doc")
    assert "no directory to resolve" in flat[fix:end], (
        "the rule has to say WHY the basename form is unread, or it reads as house style "
        "and the next refresh re-points the next number the same way")
    assert "root-level file" in flat[fix:end], (
        "a root-level path can never take the slash-bearing form, so a rule that does not "
        "say so leaves the reviewer no way to satisfy it for such a file")


def test_a_group_prompt_carries_the_three_lenses_and_its_own_lines(tree):
    p = _prompt_for(tree, "workers-jobs", "group", "Dispatch")
    start, end = A.find_section((tree["arch"] / "workers-jobs.md").read_text(), "Dispatch")
    assert f"lines {start}-{end}" in p
    assert f"only inside lines {start + 1}-{end}" in p, "the heading line is never editable"
    assert "(a) **Architecture**" in p and "(b) **Code**" in p and "(c) **Drift**" in p
    assert "GROUPING: <holds|split|merge|move>" in p
    assert "Found reviewing architecture/workers-jobs.md §Dispatch" in p
    assert "Review log" not in p, "a group must not add a log section to a shared doc"


#: The one sentence of the shared prompt a group can never obey. `check_doc_bound`
#: throws a group's whole doc edit away on any hunk outside its section, and the
#: front matter sits above every section — so the group that refreshed the date
#: line lost its in-section corrections with it. Measured live 2026-09-27: 2 of 9
#: group runs died on exactly `hunk @@ -6,1 falls outside section lines …`.
DOC_DATE_RULE = ("Keep the front matter block intact and refresh its date field "
                 "(`date:` or `updated:`, whichever the doc uses) to 2026-09-11")


def test_a_group_prompt_leaves_the_front_matter_to_the_doc_unit(tree):
    """#1686: the shared prompt told *every* unit to refresh the doc's `date:`
    field, while a group's bound discards any hunk outside its own section and
    the front matter sits at lines 1-5, far above any `## ` section. The two
    instructions are mutually exclusive and the rail wins, so obeying the prompt
    threw the whole correction pass away. A group prompt must now say the front
    matter is another unit's text and must not ask for a date edit."""
    p = _joined(_prompt_for(tree, "workers-jobs", "group", "Dispatch"))
    assert DOC_DATE_RULE not in p, \
        "a group cannot land a front-matter hunk, so it must not be asked to make one"
    assert "refresh its date field" not in p
    assert "Leave the front matter block" in p
    assert "another unit's text" in p, "clause 1: it must name the block as not the group's"
    assert "falls outside your lines" in p, \
        "and name the consequence, or the next edit re-adds the instruction"


def test_the_whole_doc_prompt_still_owns_the_front_matter_date(tree):
    """The date refresh has to survive somewhere, or `architecture/*.md` goes
    stale for good: #1686 moved the instruction out of the shared prompt into
    the whole-doc shape, which is the only unit whose lines include the front
    matter — the whole-doc unit is what has ever written that line."""
    p = _joined(_prompt_for(tree, "memory", "doc"))
    assert DOC_DATE_RULE in p, "clause 2: the doc unit still refreshes the date to today"
    assert "you are the only one whose lines include the front matter" in p, \
        "and says why only this shape may edit the block"


#: The shrink half of the same bug #1686 fixed one bullet over. `check_doc_bound`
#: divides a group's deletions by its own SECTION (#913); the shared prompt told
#: every unit it was the FILE. Measured in the automod ledger over the 50
#: `arch_review` rows from 2026-09-12 to 2026-10-12: 11 group runs, 7 rejected, 5
#: of them by that section cap — `group:workers-jobs:Dispatch` "deleted 22 of 43
#: lines of its section (51%), cap 30%" on 2026-09-27T21:45, plus
#: `autonomy-jobs:Build the graph` 14 of 28, `Queue the work` 16 of 31, `Bound
#: entropy` 15 of 44 and `Measure` 83 of 232. 22 lines of that 824-line doc is
#: 2.7%, so a turn that had stayed inside the number it was told was still over
#: the rail, and the whole correction pass — its in-section edits included — went
#: away. `_prompt_for` and `_payload` both pass 30, which is `config.yaml`'s
#: `max_shrink_pct`, so the pct these nodes assert on is the shipped one.
SHRINK_PCT = 30

#: Read back out of a built group prompt rather than restated here: the point of
#: #2603 is that the number in the prose and the number in the rail are one
#: number, and a test that hardcoded it could stay green while they diverged.
_SECTION_BASE = re.compile(r"your section is lines (\d+)-(\d+), (\d+) lines")


def _quoted_section_base(p: str) -> tuple[int, int, int]:
    """The `(start, end, count)` a group prompt quotes as its shrink base."""
    m = _SECTION_BASE.search(" ".join(p.split()))
    assert m is not None, (
        "the group prompt quotes no section base, so the turn has no number to "
        "budget its deletions against")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def test_a_group_prompt_states_the_shrink_cap_against_its_own_section(tree):
    """Clause 1: a group is told the cap against the unit the rail measures."""
    p = _joined(_prompt_for(tree, "workers-jobs", "group", "Dispatch"))
    start, end = _section(tree)
    quoted = _quoted_section_base(p)
    assert quoted == (start, end, end - start + 1), (
        f"the prompt quotes {quoted} but the group's section is lines "
        f"{start}-{end} ({end - start + 1} lines)")
    assert f"{SHRINK_PCT}% of your section deleted" in p, (
        "the percent has to be attached to the section, not merely near it")


def test_a_group_prompt_never_gives_the_file_as_the_shrink_denominator(tree):
    """Clause 2: the phrase that cost those five passes must not survive in a
    group prompt at all, not merely outside the bound sentence — a second copy
    elsewhere in the prompt would be the same wrong number read from a
    different place."""
    p = _joined(_prompt_for(tree, "workers-jobs", "group", "Dispatch"))
    assert "of the doc" not in p, (
        "a group prompt naming the doc as the denominator is the sentence that "
        "told `Dispatch` 30% of 824 lines was its budget")


def test_the_whole_doc_prompt_keeps_the_file_as_the_shrink_denominator(tree):
    """Clause 3: the doc unit's bound really is the file — `check_doc_bound`
    divides by `_head_line_count` when it has no section — so its wording must
    not be moved to a section, and must not name a range it cannot edit."""
    p = _joined(_prompt_for(tree, "memory", "doc"))
    assert f"more than {SHRINK_PCT}% of the doc deleted" in p, (
        "a whole-doc unit's cap is the file, and the doc wording is the only "
        "true statement of it")
    assert "of your section deleted" not in p
    assert _SECTION_BASE.search(p) is None, (
        "a doc unit has no section, so quoting a line range here would put the "
        "wrong unit back into the sentence")


async def test_the_section_count_a_group_is_told_is_the_base_the_rail_divides_by(
        tree, monkeypatch):
    """Clause 4: the two numbers are one number, checked across the seam.

    Built through `build_prompt`, then the same group guts its section and the
    rail's rejection is read back. This is the pair that was wrong: a turn reads
    a count in prose, deletes a third of it, and the runner divides by something
    else entirely.
    """
    doc = tree["arch"] / "workers-jobs.md"
    _, _, quoted_count = _quoted_section_base(
        _prompt_for(tree, "workers-jobs", "group", "Dispatch"))
    start, end = _section(tree)
    lines = doc.read_text().splitlines(keepends=True)
    gutted = "".join(lines[:start] + lines[end:])   # heading kept, body removed
    out = await _run_group(tree, monkeypatch, lambda: doc.write_text(gutted))
    rejected = out["meta"]["doc_update_rejected"]
    assert f"of {quoted_count} lines of its section" in rejected, (
        f"the prompt told the turn its section is {quoted_count} lines; the rail "
        f"divided by something else: {rejected!r}")


def test_provenance_keys_on_the_configured_name_not_the_decorated_heading(tree):
    """The heading lists the group's members and changes whenever one does —
    which is exactly what `heading_key` exists to ignore. Keying the
    provenance line on it would make every prior finding invisible to the next
    review of that group and re-file the lot, which is the one failure
    `<already_filed>` exists to prevent."""
    assert A.provenance_line("workers-jobs", "Dispatch") == \
        "Found reviewing architecture/workers-jobs.md §Dispatch"
    doc = tree["arch"] / "workers-jobs.md"
    doc.write_text(doc.read_text().replace(
        "## 3. Dispatch — one door onto the autonomy fleet",
        "## 3. Dispatch: #12, #13 — one door onto the autonomy fleet"))
    p = _prompt_for(tree, "workers-jobs", "group", "Dispatch")
    assert "Found reviewing architecture/workers-jobs.md §Dispatch" in p, \
        "the same line survives a heading the doc has re-decorated"


async def test_a_prior_finding_survives_a_redecorated_heading(tree, monkeypatch):
    _write_item(tree["backlog"], 900, slug="workers-jobs", name="Dispatch", title="Old find")
    doc = tree["arch"] / "workers-jobs.md"
    doc.write_text(doc.read_text().replace("## 3. Dispatch — one door",
                                           "## 3. Dispatch: #12, #13 — one door"))
    _git(tree["repo"], "commit", "-qam", "regroup")
    run = _turn(_block(grouping="holds"))
    monkeypatch.setattr(A, "run_prompt_in_session", run)
    await A.execute(_item(_payload("group:workers-jobs:Dispatch", "group",
                                   "workers-jobs", "Dispatch")))
    assert "#900 Old find" in run.prompt


def test_a_jobs_doc_review_is_shown_the_configured_group_list(tree):
    p = _prompt_for(tree, "workers-jobs", "doc",
                    groups_config=["workers-jobs:Dispatch", "workers-jobs:Mining"])
    assert "<groups_config>" in p
    assert "workers-jobs:Dispatch" in p
    assert "that is a finding: file it" in p


def test_a_big_doc_is_told_to_read_in_sections(tree):
    big = tree["arch"] / "memory.md"
    big.write_text(SOLO + "filler\n" * 800)
    p = _prompt_for(tree, "memory", "doc")
    assert "offset/limit" in p


SELF_CHECK = "check the unit **against itself**"
SELF_CHECK_CONSEQUENCE = "An internal disagreement you do not reconcile means the unit is **not** `current`"


def _joined(p: str) -> str:
    return " ".join(p.split())


@pytest.mark.parametrize("shape", ["doc", "group", "big_doc"])
def test_every_unit_is_checked_against_itself_before_it_is_classified(tree, shape):
    """#1007: automod.md armed and disarmed the same seven metrics 31 lines
    apart and an arch-review pass graded it `current`, because the accuracy
    step only ever asked the tree. The within-document check sits in the
    accuracy step, before classification, for every unit shape — a big doc's
    sectioned-read hint does not displace it."""
    if shape == "big_doc":
        (tree["arch"] / "memory.md").write_text(SOLO + "filler\n" * 800)
        p = _prompt_for(tree, "memory", "doc")
        assert "offset/limit" in p
    elif shape == "group":
        p = _prompt_for(tree, "workers-jobs", "group", "Dispatch")
    else:
        p = _prompt_for(tree, "memory", "doc")
    flat = _joined(p)
    assert SELF_CHECK in flat
    assert "grep the unit for every other statement of the same thing" in flat
    assert _joined(SELF_CHECK_CONSEQUENCE) in flat
    assert "classify it `stale`, or file it" in flat
    accuracy, classify = flat.index("**1. Accuracy.**"), flat.index("Classify the unit as")
    assert accuracy < flat.index(SELF_CHECK) < classify


# ── 5. the verdict ───────────────────────────────────────────────────────────


def test_the_structured_object_wins_when_it_is_usable():
    parsed = A.parse_result(_block(status="stale"),
                            {"doc_status": "current", "doc_updated": True,
                             "grouping": "none", "summary": "s", "filed": [7],
                             "appended_to": []}, "doc")
    assert parsed["doc_status"] == "current" and parsed["source"] == "structured"
    assert parsed["filed"] == [7]


def test_an_unusable_object_falls_back_to_the_block():
    parsed = A.parse_result(_block(status="stale", filed="#12, #13"),
                            {"doc_status": "nonsense"}, "doc")
    assert parsed["doc_status"] == "stale" and parsed["source"] == "regex"
    assert parsed["filed"] == [12, 13]


def test_the_last_block_wins():
    """A model that states an outcome, reconsiders and restates would otherwise
    have its first verdict paired with its last evidence."""
    text = _block(status="current") + "\nOn reflection:\n\n" + _block(status="stale", filed="#9")
    parsed = A.parse_result(text, None, "doc")
    assert parsed["doc_status"] == "stale" and parsed["filed"] == [9]


def test_a_status_outside_the_vocabulary_is_not_a_verdict():
    assert A.parse_result(_block(status="mostly-fine"), None, "doc") is None
    assert A.parse_result("no block here at all", None, "doc") is None


def test_a_group_clamps_a_whole_doc_verdict_and_defaults_its_grouping():
    """A section cannot be superseded on its own — the doc it lives in holds
    that verdict — and a section describing something gone is `stale`."""
    parsed = A.parse_result(_block(status="superseded", grouping="split"), None, "group")
    assert parsed["doc_status"] == "stale" and parsed["grouping"] == "split"
    assert A.parse_result(_block(status="current", grouping="none"), None,
                          "group")["grouping"] == "holds"


def test_a_doc_never_reports_a_grouping():
    assert A.parse_result(_block(grouping="split"), None, "doc")["grouping"] is None


def test_the_schema_is_built_from_the_vocabularies():
    props = A.ARCH_REVIEW_SCHEMA["properties"]
    assert props["doc_status"]["enum"] == list(A.DOC_STATUSES)
    assert props["grouping"]["enum"] == [*A.GROUPINGS, A.GROUPING_NONE]
    assert A.ARCH_REVIEW_SCHEMA["additionalProperties"] is False
    # Reversed (#2444): the loop below used to require that NO property carry a
    # `maxLength`. `summary` now carries ARCH_REVIEW_MAX (900), which sits above the
    # one cut `parse_result` applies — `raw["summary"][:600]` — so the reader stays
    # what decides what is stored, while a runaway field is stopped inside
    # harness.finalizer.max_tokens (8192) and reported as a divergence rather than a
    # budget problem (#1706). The 800-char raw-turn ceiling an earlier copy of this
    # comment cited names a constant that exists nowhere in the tree (#2444 review),
    # so only the two real figures are claimed here.
    from app.harness.finalizer import _node_is_bounded, _schema_is_bounded
    assert _schema_is_bounded(A.ARCH_REVIEW_SCHEMA), "an open leaf is back in the schema"
    assert props["summary"]["maxLength"] == A.ARCH_REVIEW_MAX == 900, props["summary"]
    for name, prop in props.items():
        assert _node_is_bounded(prop), (
            f"{name} is an open string again: the ban that used to sit here is the "
            "sentence #1706 showed was the bug — an uncapped leaf makes a degenerate "
            "page pass read as a budget to raise")


# ── 6. execute: the rails ────────────────────────────────────────────────────


def _events(tree) -> list[dict]:
    if not tree["ledger"].exists():
        return []
    return [json.loads(l) for l in tree["ledger"].read_text().splitlines() if l.strip()]


def _arch_events(tree) -> list[dict]:
    return [e for e in _events(tree) if e.get("event") == "arch_review"]


def _doc(tree, slug="memory") -> Path:
    return tree["arch"] / f"{slug}.md"


def _edit(path: Path, old: str, new: str):
    def go():
        path.write_text(path.read_text().replace(old, new))
    return go


async def test_a_clean_doc_edit_is_committed_and_nothing_else_is(tree, monkeypatch):
    doc = _doc(tree)
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(), edits=_edit(doc, "Body line 1.", "Body line one.")))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["status"] == "success"
    assert _git(tree["repo"], "status", "--porcelain") == "", "the tree is left clean"
    subject = _git(tree["repo"], "log", "-1", "--format=%s").strip()
    assert subject == "arch-review: doc:memory — current"
    files = _git(tree["repo"], "show", "--name-only", "--format=", "HEAD").split()
    assert files == ["architecture/memory.md"], "exactly one file in the commit"
    ev = _arch_events(tree)[0]
    assert ev["doc_updated"] is True and ev["commit"] and not ev["doc_update_rejected"]
    state = A.load_state()
    assert state["doc:memory"]["attempts"] == 0
    assert state["doc:memory"]["last_reviewed_at"]
    assert state["doc:memory"]["verdict"] == "current"


async def test_an_unchanged_doc_is_not_committed(tree, monkeypatch):
    monkeypatch.setattr(A, "run_prompt_in_session", _turn(_block(updated="no")))
    before = _git(tree["repo"], "rev-parse", "HEAD")
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["status"] == "success"
    assert _git(tree["repo"], "rev-parse", "HEAD") == before
    assert _arch_events(tree)[0]["doc_updated"] is False


async def test_a_stray_write_in_the_repo_is_reverted(tree, monkeypatch):
    doc, other = _doc(tree), tree["repo"] / "README.md"

    def edits():
        doc.write_text(doc.read_text().replace("Body line 1.", "Body line one."))
        other.write_text("the model rewrote production\n")
        (tree["repo"] / "sneaky.py").write_text("print('new file')\n")
    monkeypatch.setattr(A, "run_prompt_in_session", _turn(_block(), edits=edits))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert other.read_text() == "hello\n", "a tracked stray write goes back to HEAD"
    assert not (tree["repo"] / "sneaky.py").exists(), "an untracked stray write is unlinked"
    assert "architecture/memory.md" in _git(tree["repo"], "show", "--name-only",
                                            "--format=", "HEAD")
    actions = {s["path"]: s["action"] for s in out["meta"]["stray_writes"]}
    assert actions == {"README.md": "checkout", "sneaky.py": "unlink"}
    assert _arch_events(tree)[0]["stray_writes"], "the strays are on the ledger event"


async def test_a_stray_write_in_the_vault_is_reported_not_undone(tree, monkeypatch):
    """#5168 flipped this node, which used to assert `not skill.exists()` and to
    call the deletion of an untracked vault file correct.

    That assertion was the rail that destroyed the thing #5168 files: a path-diff
    cannot tell this unit's write from another writer's, so every untracked vault
    path that appeared during a unit was unlinked at its end — three research
    notes the worker had settled minutes earlier on 2026-12-13, one of them 6 min
    54 s after it settled and all three still `never_tracked`, plus two
    `knowledge/youtube/AI_Engineer/` digests with no snapshot store behind them.
    The unit's OWN vault writes are still reverted, off its change ledger, by
    `test_the_units_own_ledgered_vault_write_is_reverted_and_its_neighbours_are_`
    `not`; what moved from reverted to reported is a write the ledger cannot
    name, and the named cost is that a skill 'fix' the turn was told not to make
    now survives on disk. `Write` and `vault_write` are denied and filing is the
    prompt's job — the stray row is what shows the trade was paid.
    """
    skill = tree["vault"] / "skills" / "some-skill.md"
    kept = tree["backlog"] / "900-a-finding.md"

    def edits():
        skill.write_text("the model fixed a skill instead of filing it\n")
        kept.write_text("---\nid: 900\n---\n# filed\n")
    monkeypatch.setattr(A, "run_prompt_in_session", _turn(_block(), edits=edits))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert skill.exists(), "an untracked vault path is left on disk, never unlinked"
    assert kept.exists(), "the backlog item it filed survives"
    assert [s["path"] for s in out["meta"]["stray_writes"]] == ["skills/some-skill.md"]
    assert out["meta"]["stray_writes"][0]["action"].startswith("reported"), (
        "leaving it is only a rail if the row says so: ",
        out["meta"]["stray_writes"][0]["action"])


TASK_AT_NIGHT_BEFORE = """\
---
id: 82
name: Nightly Retrieval Eval
last_run: '2026-09-19T13:07:31.589361+00:00'
next_run: '2026-09-20T13:07:31.589361+00:00'
---

# Nightly Retrieval Eval

## Activity Log

- **2026-09-19T13:07:31Z** — run run_82_20260919_130010 — success (251s)
"""

#: The completion stamp `autonomy.run_task` writes on a success: front matter
#: plus one Activity Log line, from the 09-20 run of task #82.
TASK_AFTER_SUCCESS = """\
---
id: 82
name: Nightly Retrieval Eval
last_run: '2026-09-20T13:07:04.862230+00:00'
next_run: '2026-09-21T13:07:04.862230+00:00'
---

# Nightly Retrieval Eval

## Activity Log

- **2026-09-19T13:07:31Z** — run run_82_20260919_130010 — success (251s)
- **2026-09-20T13:07:04Z** — run run_82_20260920_130244 — success (260s)
"""


def _committed_task_file(tree):
    """An `autonomy/82-*.md` task file tracked and CLEAN at turn start.

    That is the normal state: the nightly `autonomy-data-pipeline` pre-flight
    commits the task file before the review unit can start, which is exactly
    why the scheduler's mid-turn stamp falls into `after - before`.
    """
    task = tree["vault"] / "autonomy" / "82-nightly-retrieval-eval.md"
    task.write_text(TASK_AT_NIGHT_BEFORE)
    _git(tree["vault"], "add", "-A")
    _git(tree["vault"], "commit", "-qm", "pre-flight commit of the task file")
    assert "82-nightly-retrieval-eval.md" not in A.vault_dirty(tree["vault"])
    return task


async def test_the_schedulers_completion_stamp_survives_the_sweep(tree, monkeypatch):
    """An `autonomy/*.md` file clean at turn start and dirty at turn end is left
    on disk with the scheduler's bytes, not `git checkout --`'d back to HEAD.

    The sweep is a set-diff of dirty paths, so a path that was clean at turn
    start is a stray by construction however it came to be dirty — and a task
    file is clean at turn start on every normal run. Task #82 completed at
    13:07:04Z on 2026-09-20 and the `doc:skills` turn that opened at 12:55:25Z
    closed 48 s later and reverted its front matter to the previous night's
    `last_run`; `next_run` then fell due 27 s after the run finished and the
    task dispatched again.
    """
    task = _committed_task_file(tree)

    def edits():
        task.write_text(TASK_AFTER_SUCCESS)
    monkeypatch.setattr(A, "run_prompt_in_session", _turn(_block(), edits=edits))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["status"] == "success"
    assert task.read_text() == TASK_AFTER_SUCCESS, (
        "the scheduler's stamp was reverted: last_run must still read the "
        "2026-09-20 completion, not the 09-19 one the fixture committed")
    assert "run_82_20260920_130244" in task.read_text(), (
        "the Activity Log line the run appended must survive too")


async def test_a_spared_task_file_is_still_named_in_the_stray_list(tree, monkeypatch):
    """Sparing the scheduler is not the same as not seeing the write.

    A worker that really did edit a task file — #724's unattended edit with no
    provenance — has to leave a trace somewhere a person reads, so the spared
    path is named in the run's stray list and on the ledger event, with an
    action that is not `checkout`.
    """
    task = _committed_task_file(tree)

    def edits():
        task.write_text(TASK_AFTER_SUCCESS)
    monkeypatch.setattr(A, "run_prompt_in_session", _turn(_block(), edits=edits))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))

    path = "autonomy/82-nightly-retrieval-eval.md"
    actions = {s["path"]: s["action"] for s in out["meta"]["stray_writes"]}
    assert path in actions, f"the spared write is not surfaced: {actions}"
    assert actions[path] != "checkout", "it must be reported, not undone"
    ledger = {s["path"]: s["action"]
              for s in _arch_events(tree)[0]["stray_writes"]}
    assert path in ledger and ledger[path] != "checkout", (
        "promotions.jsonl is what a person checks after landing")


async def test_a_pre_existing_dirty_path_is_not_reverted(tree, monkeypatch):
    """A diff against a baseline, never a snapshot: a human with an editor open
    in `~/lloyd` must not have their work thrown away by a doc review."""
    human = tree["repo"] / "README.md"
    human.write_text("a human is mid-edit\n")
    monkeypatch.setattr(A, "run_prompt_in_session", _turn(_block(updated="no")))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert human.read_text() == "a human is mid-edit\n"
    assert out["meta"]["stray_writes"] == []


async def test_a_doc_a_human_is_editing_is_skipped_without_an_attempt(tree, monkeypatch):
    doc = _doc(tree)
    doc.write_text(doc.read_text() + "\nsomeone is mid-edit\n")
    called = {"n": 0}

    async def never(*a, **k):
        called["n"] += 1
        return {}
    monkeypatch.setattr(A, "run_prompt_in_session", never)
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["status"] == "skipped" and out["meta"]["doc_dirty"] is True
    assert called["n"] == 0, "no session is spent"
    assert A.load_state() == {}, "and no attempt is counted against the unit"


# ── 6b. the doc bound ────────────────────────────────────────────────────────


async def test_an_oversized_diff_is_thrown_away_but_the_filings_survive(tree, monkeypatch):
    doc = _doc(tree)
    original = doc.read_text()

    def edits():
        _write_item(tree["backlog"], 900, slug="memory")
        doc.write_text("---\nsegment: architecture\n---\n\n# Memory\n" + "rewritten\n" * 60)
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(filed="#900"), edits=edits))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory", max_delta_lines=20)))
    assert doc.read_text() == original, "the doc is back to HEAD"
    assert out["status"] == "success"
    assert "cap 20" in out["meta"]["doc_update_rejected"]
    assert out["meta"]["filed"] == [900], "a rejected doc edit does not unfile the findings"
    assert _arch_events(tree)[0]["doc_update_rejected"]


async def test_gutting_a_doc_is_refused_unless_it_is_being_retired(tree, monkeypatch):
    doc = _doc(tree)
    keep = "---\nsegment: architecture\ntype: reference\ndate: 2026-09-11\n---\n\n# Memory\n"
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(status="current"), edits=lambda: doc.write_text(keep)))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert "cap 30%" in out["meta"]["doc_update_rejected"]
    assert "Body line 1." in doc.read_text()

    # The same deletion, with a status that says the body should not be trusted.
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(status="superseded"), edits=lambda: doc.write_text(keep)))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["meta"]["doc_update_rejected"] == ""
    assert doc.read_text() == keep


async def test_a_destroyed_front_matter_block_is_refused(tree, monkeypatch):
    doc = _doc(tree)
    monkeypatch.setattr(
        A, "run_prompt_in_session",
        # One line changed, so the size bounds pass and only this rule can fire.
        _turn(_block(), edits=lambda: doc.write_text(
            "+++" + doc.read_text().removeprefix("---"))))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert "front matter" in out["meta"]["doc_update_rejected"]
    assert doc.read_text().startswith("---")


# ── 6c. a group edits only its own section ───────────────────────────────────


def _section(tree, name="Dispatch"):
    return A.find_section((tree["arch"] / "workers-jobs.md").read_text(), name)


async def _run_group(tree, monkeypatch, edits, name="Dispatch", **over):
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(grouping="holds"), edits=edits))
    return await A.execute(_item(_payload(
        f"group:workers-jobs:{name}", "group", "workers-jobs", name, **over)))


async def test_a_group_edit_inside_its_section_lands(tree, monkeypatch):
    doc = tree["arch"] / "workers-jobs.md"
    out = await _run_group(tree, monkeypatch,
                           _edit(doc, "Dispatch body line one.", "Dispatch body line ONE."))
    assert out["meta"]["doc_update_rejected"] == ""
    assert out["meta"]["commit"], "and is committed"
    assert "Dispatch body line ONE." in doc.read_text()


async def test_an_edit_in_another_groups_section_is_thrown_away(tree, monkeypatch):
    """Seven groups share `autonomy-jobs.md` and four share `workers-jobs.md`.
    Without this they re-open each other's text a month apart."""
    doc = tree["arch"] / "workers-jobs.md"
    before = doc.read_text()
    out = await _run_group(tree, monkeypatch, _edit(doc, "Mining body one.", "Mining body ONE."))
    assert "outside section" in out["meta"]["doc_update_rejected"]
    assert doc.read_text() == before


async def test_editing_the_heading_line_itself_is_thrown_away(tree, monkeypatch):
    doc = tree["arch"] / "workers-jobs.md"
    out = await _run_group(tree, monkeypatch,
                           _edit(doc, "## 3. Dispatch — one door", "## 3. Dispatch — THE door"))
    assert "outside section" in out["meta"]["doc_update_rejected"]
    assert "one door" in doc.read_text()


async def test_a_front_matter_hunk_still_throws_the_group_edit_away(tree, monkeypatch):
    """#1686 resolved the contradiction by changing the prompt, not this rail. A
    group that touches the `date:` line anyway must still lose the entire doc
    edit: the front matter is shared text, and the bound that protects it is the
    same one that stops the groups sharing one file from re-opening each
    other's sections. The filings survive, as under every other bound."""
    doc = tree["arch"] / "workers-jobs.md"
    before = doc.read_text()

    def edits():
        _write_item(tree["backlog"], 900, slug="workers-jobs", name="Dispatch")
        _edit(doc, "date: 2026-01-01", "date: 2026-09-28")()
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(grouping="holds", filed="#900"), edits=edits))
    out = await A.execute(_item(_payload("group:workers-jobs:Dispatch", "group",
                                        "workers-jobs", "Dispatch")))
    assert "falls outside section" in out["meta"]["doc_update_rejected"]
    assert doc.read_text() == before, "the bound is unrelaxed: the edit is reverted whole"
    assert out["meta"]["filed"] == [900], "and the finding still stands"


async def test_an_insertion_at_either_end_of_the_section_is_inside_it(tree, monkeypatch):
    doc = tree["arch"] / "workers-jobs.md"
    start, end = _section(tree)

    # Immediately after the heading (old-side line == start).
    out = await _run_group(tree, monkeypatch,
                           _edit(doc, "\nDispatch body line one.", "\nA new opening line.\n\nDispatch body line one."))
    assert out["meta"]["doc_update_rejected"] == "", "an insertion at the section head is inside"
    # And at the tail (old-side line == end).
    out = await _run_group(
        tree, monkeypatch,
        _edit(doc, "Still dispatch, after a horizontal rule.",
              "Still dispatch, after a horizontal rule.\nA new closing line."))
    assert out["meta"]["doc_update_rejected"] == "", "an insertion at the section tail is inside"


def test_the_hunk_arithmetic_directly():
    """`@@ -L,0` means 'after old line L' and `@@ -L,n` covers `L..L+n-1`;
    indexing them the same way is how a legal edit gets rejected."""
    s, e = 10, 20
    assert A.hunk_inside((10, 0), s, e) and A.hunk_inside((20, 0), s, e)
    assert not A.hunk_inside((9, 0), s, e) and not A.hunk_inside((21, 0), s, e)
    assert A.hunk_inside((11, 1), s, e) and A.hunk_inside((20, 1), s, e)
    assert not A.hunk_inside((10, 1), s, e), "the heading line is never editable"
    assert not A.hunk_inside((20, 2), s, e), "a change may not run past the section"


# ── 6d. what it claims it filed ──────────────────────────────────────────────


async def test_a_filed_id_is_verified_on_disk(tree, monkeypatch):
    def edits():
        _write_item(tree["backlog"], 900, slug="memory")   # really filed, for this unit
        _write_item(tree["backlog"], 901, slug="voice")    # on disk, but another unit's
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(filed="#900, #901, #902"), edits=edits))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["meta"]["filed"] == [900]
    assert out["meta"]["filed_unverified"] == [901, 902]


async def test_an_id_below_the_floor_is_a_merge_not_a_spawn(tree, monkeypatch):
    """`backlog_write_task` answers `merged_into: #n` for a finding an open
    item already covers. That is a filing, and it is not a new item."""
    _write_item(tree["backlog"], 500, slug="memory", title="Pre existing")
    monkeypatch.setattr(A, "run_prompt_in_session", _turn(_block(filed="#500")))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["meta"]["merged"] == [500] and out["meta"]["filed"] == []
    assert _arch_events(tree)[0]["id_floor"] == 500


async def test_appended_ids_are_recorded(tree, monkeypatch):
    monkeypatch.setattr(A, "run_prompt_in_session", _turn(_block(appended="#41, #42")))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["meta"]["appended_to"] == [41, 42]


# ── 6e. how a turn can end ───────────────────────────────────────────────────


async def test_a_drain_skips_without_touching_anything(tree, monkeypatch):
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn("", raises=DrainActive("landing in progress")))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["status"] == "skipped" and out["meta"]["drain_active"] is True
    assert A.load_state() == {}, "a drain is not the unit's failure"


async def test_a_timeout_still_runs_the_cleanup_and_counts_the_attempt(tree, monkeypatch):
    """The turn is gone; its writes are not. This is the path that most needs
    the sweep, and returning early from the exception handler would skip it."""
    doc = _doc(tree)

    def edits():
        doc.write_text(doc.read_text().replace("Body line 1.", "half an edit"))
        (tree["repo"] / "leftover.py").write_text("x = 1\n")
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn("", edits=edits, raises=TurnTimeout("exceeded 3540s")))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["status"] == "failed" and out["meta"]["turn_timeout"] is True
    assert not (tree["repo"] / "leftover.py").exists(), "the stray write is still reverted"
    assert _git(tree["repo"], "status", "--porcelain") == "", "and the half edit is not committed"
    assert A.load_state()["doc:memory"]["attempts"] == 1
    assert _arch_events(tree)[0]["timed_out"] is True


async def test_an_infra_shaped_turn_costs_no_attempt(tree, monkeypatch):
    """No text and no stop reason means the harness never got a completion —
    engine unreachable, aggregator restarting. Not the unit's fault, so the
    unit stays due rather than being parked after three of them."""
    monkeypatch.setattr(A, "run_prompt_in_session", _turn("", stop_reason=None))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["status"] == "failed" and out["meta"]["infra"] is True
    assert A.load_state() == {}
    assert _arch_events(tree) == [], "an infra failure is not a review"


async def test_a_missing_section_fails_and_counts_an_attempt(tree, monkeypatch):
    """A hand-kept group list is the cost of not parsing the docs' tables, and
    this is the tell that Alan regrouped and config did not follow."""
    async def never(*a, **k):
        raise AssertionError("no session should be spent")
    monkeypatch.setattr(A, "run_prompt_in_session", never)
    out = await A.execute(_item(_payload(
        "group:workers-jobs:Gone", "group", "workers-jobs", "Gone")))
    assert out["status"] == "failed" and "section_missing" in out["summary"]
    assert A.load_state()["group:workers-jobs:Gone"]["attempts"] == 1


async def test_a_turn_with_no_parseable_verdict_still_reverts_and_records(tree, monkeypatch):
    doc = _doc(tree)
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn("I ran out of room.", stop_reason="max_turns",
                              edits=_edit(doc, "Body line 1.", "Body line one.")))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["status"] == "success" and out["meta"]["parsed"] is False
    ev = _arch_events(tree)[0]
    assert ev["verdict"] is None and ev["stop_reason"] == "max_turns"


# ── 6f. committing under the loop's own locks ────────────────────────────────


async def test_a_held_automod_lock_defers_the_commit_to_the_next_tick(tree, monkeypatch):
    from scripts.automod import state as S
    doc = _doc(tree)
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(), edits=_edit(doc, "Body line 1.", "Body line one.")))
    with S.Lock(owner="a round"):
        out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["meta"]["commit"] == "" and out["meta"]["commit_deferred"]
    # #1462: the reviewed content waits in the state dir, not as dirt on live.
    assert "Body line one." not in doc.read_text()
    assert _git(tree["repo"], "status", "--porcelain") == "", "live is left clean"
    pending = A.load_state()["doc:memory"]["pending_commit"]
    assert pending["rel"] == "architecture/memory.md"
    assert "Body line one." in Path(pending["content_path"]).read_text()
    assert pending["content_path"].startswith(str(tree["state"]))

    # The lock is gone; the next tick owes the commit and pays it.
    state = A.load_state()
    done = A.commit_pending(state, tree["repo"])
    A.save_state(state)
    assert [d["unit"] for d in done] == ["doc:memory"]
    assert _git(tree["repo"], "log", "-1", "--format=%s").strip().startswith("arch-review:")
    assert "Body line one." in doc.read_text(), "committed from the stored content"
    assert _git(tree["repo"], "status", "--porcelain") == ""
    assert "pending_commit" not in A.load_state()["doc:memory"]
    assert not Path(pending["content_path"]).exists(), "the stored content is spent"


async def test_a_landing_drain_defers_the_commit(tree, monkeypatch):
    """A commit into the promoter's idle window moves HEAD under a round that
    is mid-merge."""
    import app.routers.automod as automod_router
    doc = _doc(tree)
    monkeypatch.setattr(automod_router, "drain_active", lambda: True)
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(), edits=_edit(doc, "Body line 1.", "Body line one.")))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert "draining" in out["meta"]["commit_deferred"]
    assert A.load_state()["doc:memory"]["pending_commit"]


def test_a_legacy_deferred_commit_someone_else_resolved_is_dropped(tree):
    """A `pending_commit` from before #1462 names only `rel` (its doc was left
    dirty on live) and is still paid — or dropped — by `commit_doc`."""
    state = {"doc:memory": {"pending_commit": {"rel": "architecture/memory.md",
                                               "message": "arch-review: doc:memory — current"}}}
    done = A.commit_pending(state, tree["repo"])
    assert done and done[0]["note"] == "nothing to commit"
    assert "pending_commit" not in state["doc:memory"]


# ── 6g. a refused doc edit is kept, and the unit comes back (#3338) ──────────
#
# A bound refusing a doc edit is the rail working. Discarding the correction it
# had already derived, and advancing the review stamp as though the doc had been
# fixed, was the hole: the Ingest group's edit of 2026-09-25 was refused for one
# hunk, nothing of it survived the deleted worktree, and the unit next ran
# 2026-10-25 — exactly the 30-day gate. The four tests below are #3338's four
# clauses, in order.


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


async def test_a_refused_doc_edit_is_kept_and_named_by_the_row_and_meta(tree, monkeypatch):
    """Clause 1: content on disk under `arch-review-rejected/<unit>-<date>.md`,
    reason and path verbatim in the run meta and the unit's row, and a later
    committing pass clears the reason from the row."""
    doc = tree["arch"] / "workers-jobs.md"
    out = await _run_group(tree, monkeypatch,
                           _edit(doc, "Mining body one.", "Mining body ONE."))
    reason = out["meta"]["doc_update_rejected"]
    assert "falls outside section" in reason
    kept = out["meta"]["doc_update_kept"]
    assert kept == str(tree["state"] / "arch-review-rejected"
                       / f"group-workers-jobs-Dispatch-{_today()}.md"), kept
    assert "Mining body ONE." in Path(kept).read_text(), "the correction itself survives"

    row = A.load_state()["group:workers-jobs:Dispatch"]
    assert row["doc_rejected"]["reason"] == reason, "the row carries the bound verbatim"
    assert row["doc_rejected"]["kept"] == kept
    assert _arch_events(tree)[0]["doc_update_kept"] == kept, "and so does the ledger event"
    assert out["summary"].count("doc edit rejected") == 1
    assert kept in out["summary"], "and the runs table names the file too"

    # A pass of the same unit that commits ends the matter: a kept file is
    # evidence of a lost correction, not a permanent annotation on the row.
    out2 = await _run_group(tree, monkeypatch,
                            _edit(doc, "Dispatch body line one.", "Dispatch body line ONE."))
    assert out2["meta"]["commit"], "and this one commits"
    row2 = A.load_state()["group:workers-jobs:Dispatch"]
    assert "doc_rejected" not in row2 and "due_again_at" not in row2
    assert row2["reject_streak"] == 0


async def test_a_refused_pass_leaves_the_unit_due_again_in_four_days(tree, monkeypatch):
    """Clause 2, the refused half: `is_pending` says yes at refusal + 4 days
    under the live `interval_days: 30`, and no an hour later — the rest is
    shortened, not removed."""
    doc = tree["arch"] / "workers-jobs.md"
    await _run_group(tree, monkeypatch, _edit(doc, "Mining body one.", "Mining body ONE."))
    row = A.load_state()["group:workers-jobs:Dispatch"]
    refusal = A._parse_ts(row["last_reviewed_at"])
    assert row["due_again_at"], "the row carries the re-offer, not a rolled-back stamp"
    assert A._parse_ts(row["due_again_at"]) == refusal + 4 * 86400
    assert A.is_pending(row, now=refusal + 4 * 86400, interval_days=30,
                        retry_spacing=21600, max_attempts=3) is True
    assert A.is_pending(row, now=refusal + 86400, interval_days=30,
                        retry_spacing=21600, max_attempts=3) is False
    assert A.is_pending(row, now=refusal + 3 * 86400, interval_days=30,
                        retry_spacing=21600, max_attempts=3) is False, "and it is 4 days, not 3"


async def test_a_committing_pass_leaves_the_unit_resting_the_full_interval(tree, monkeypatch):
    """Clause 2, the committed half: the same question answered of a pass whose
    edit landed is the ordinary cadence — False at +4 days, True at +30."""
    doc = _doc(tree)
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(), edits=_edit(doc, "Body line 1.", "Body line one.")))
    await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    row = A.load_state()["doc:memory"]
    stamp = A._parse_ts(row["last_reviewed_at"])
    assert "due_again_at" not in row
    assert A.is_pending(row, now=stamp + 4 * 86400, interval_days=30,
                        retry_spacing=21600, max_attempts=3) is False
    assert A.is_pending(row, now=stamp + 30 * 86400, interval_days=30,
                        retry_spacing=21600, max_attempts=3) is True


async def test_the_shortened_rest_is_capped_at_two_refusals_running(tree, monkeypatch):
    """Clause 3: 49 units against `daily_max: 4`, so a unit that can never be
    corrected inside the bound may not spend two of four daily slots on it. The
    counter lives in the row, and on the third refusal the full interval is
    back in force."""
    doc = tree["arch"] / "workers-jobs.md"
    unit = "group:workers-jobs:Dispatch"
    for want in (1, 2):
        await _run_group(tree, monkeypatch, _edit(doc, "Mining body one.", "Mining body ONE."))
        row = A.load_state()[unit]
        assert row["reject_streak"] == want
        refusal = A._parse_ts(row["last_reviewed_at"])
        assert A.is_pending(row, now=refusal + 4 * 86400, interval_days=30,
                            retry_spacing=21600, max_attempts=3) is True

    await _run_group(tree, monkeypatch, _edit(doc, "Mining body one.", "Mining body ONE."))
    row = A.load_state()[unit]
    assert row["reject_streak"] == 3
    assert "due_again_at" not in row, "the third refusal buys no shortened rest"
    refusal = A._parse_ts(row["last_reviewed_at"])
    assert A.is_pending(row, now=refusal + 4 * 86400, interval_days=30,
                        retry_spacing=21600, max_attempts=3) is False
    assert A.is_pending(row, now=refusal + 30 * 86400, interval_days=30,
                        retry_spacing=21600, max_attempts=3) is True, "the interval governs again"
    # The cap is also what takes away the queue priority: with no `due_again_at`
    # the row no longer leads `pending_units` either.
    units = [{"unit": unit, "kind": "group", "doc": "workers-jobs", "name": "Dispatch"},
             {"unit": "doc:memory", "kind": "doc", "doc": "memory", "name": ""}]
    state = dict(A.load_state())
    state.setdefault("doc:memory", {})
    got = A.pending_units(units, state, now=refusal + 30 * 86400, interval_days=30,
                          retry_spacing=21600, max_attempts=3)
    assert [u["unit"] for u in got] == ["doc:memory", unit], \
        "never-reviewed leads once the refusal priority has expired"


async def test_a_committing_pass_ends_the_refusal_streak(tree, monkeypatch):
    """Clause 3's reset: a unit that loses an edit, gets one committed, and then
    loses another is on its FIRST shortened rest again, not its third — otherwise
    a unit one bound away from correct is quietly retired."""
    doc = tree["arch"] / "workers-jobs.md"
    unit = "group:workers-jobs:Dispatch"
    await _run_group(tree, monkeypatch, _edit(doc, "Mining body one.", "Mining body ONE."))
    assert A.load_state()[unit]["reject_streak"] == 1
    await _run_group(tree, monkeypatch,
                     _edit(doc, "Dispatch body line one.", "Dispatch body line ONE."))
    assert A.load_state()[unit]["reject_streak"] == 0, "the committing pass reset the counter"
    await _run_group(tree, monkeypatch, _edit(doc, "Mining body one.", "Mining body TWO."))
    row = A.load_state()[unit]
    assert row["reject_streak"] == 1
    refusal = A._parse_ts(row["last_reviewed_at"])
    assert A.is_pending(row, now=refusal + 4 * 86400, interval_days=30,
                        retry_spacing=21600, max_attempts=3) is True


async def test_a_refused_edit_reaches_neither_live_nor_the_committer(tree, monkeypatch):
    """Clause 4: the bound stays unrelaxed, and the kept content must never be
    routed through `pending_commit` — that row is committed by the next tick, so
    doing so would land the very edit this rail exists to refuse."""
    doc = tree["arch"] / "workers-jobs.md"
    before = doc.read_text()
    head = _git(tree["repo"], "rev-parse", "HEAD")
    out = await _run_group(tree, monkeypatch, _edit(doc, "Mining body one.", "Mining body ONE."))

    assert doc.read_text() == before, "the bound is unrelaxed: the edit is reverted whole"
    assert _git(tree["repo"], "status", "--porcelain") == "", "and live is left clean"
    assert out["meta"]["commit"] == "" and out["meta"]["commit_deferred"] == ""

    state = A.load_state()
    row = state["group:workers-jobs:Dispatch"]
    assert "pending_commit" not in row
    assert not (tree["state"] / A.PENDING_DIRNAME / "group-workers-jobs-Dispatch.md").exists(), \
        "the kept content is not in the pending dir, where the next tick would commit it"
    assert A.commit_pending(state, tree["repo"]) == [], "the committer has nothing to pay"
    A.save_state(state)
    assert _git(tree["repo"], "rev-parse", "HEAD") == head
    assert doc.read_text() == before, "and still byte-identical after a tick ran"


# ── 6h. the two keepers bound themselves at the writer (#4058) ───────────────
#
# `keep_conflict` names a NEW file per event (`<unit>-<epoch>.md`, two call
# sites) and `keep_rejected` one per unit per day (`<unit>-<UTC date>.md`), and
# each holds a WHOLE copy of the doc. Nothing collected either kind: the live box
# carries `arch-review-conflicts/group-workers-jobs-Intake-1790569732.md`,
# 54,303 bytes, written 2026-09-27 and never read since. `MAX_REJECT_REQUEUES`
# caps a refusal STREAK — a month's interval starts a new one — and the conflicts
# keeper has no throttle at all while `promote` moves production's HEAD
# constantly. So the bound goes where the writes are: `MAX_KEPT_PER_UNIT` files
# per unit per keeper dir, oldest mtime first. Not a retention-sweep row, because
# both dirs live under `scripts.automod.state.STATE_DIR`, outside the sweep's
# `DATA_ROOT`, and the provenance that could age them is transient —
# `_rest_fields` drops `doc_rejected` from the row on the next pass that did not
# lose an edit, so a keeper file routinely outlives the row that named it and
# mtime is the only durable age.


def _keepers(d: Path, unit: str) -> list[str]:
    """This unit's keeper FILES in `d`, by name (a missing dir holds none). Files
    only, so a directory left standing under a keeper's name — which the prune
    must never touch — is visible to the test that seeds one rather than
    silently counting toward the bound."""
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir()
                  if p.is_file() and p.name.startswith(f"{A._safe_name(unit)}-"))


def _seed_keeper(d: Path, name: str, days_ago: float) -> Path:
    """An existing keeper file, its mtime aged so the prune's order is the
    test's and not the order the files happened to be written in."""
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(f"seeded keeper {name}\n")
    old = time.time() - days_ago * 86400
    os.utime(p, (old, old))
    return p


def _refuse_unlinks_of(dirs: list[Path], unit: str, monkeypatch) -> None:
    """Make `Path.unlink` raise for this unit's keepers in `dirs`, and ONLY
    there — so the prune meets a real `OSError` while every other cleanup the
    turn does (worktree teardown, pending-file removal) still works."""
    real = Path.unlink
    prefix = f"{A._safe_name(unit)}-"

    def boom(self, *args, **kwargs):
        if self.parent in dirs and self.name.startswith(prefix):
            raise OSError("disk refused the unlink")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", boom)


def test_keep_conflict_leaves_three_per_unit_oldest_mtime_first(tree):
    """Clause 1: four conflict keepers for one unit leave three, the file just
    written always among them, the oldest mtime the one that went."""
    unit = "group:workers-jobs:Dispatch"
    d = tree["state"] / A.CONFLICT_DIRNAME
    aged = [_seed_keeper(d, f"group-workers-jobs-Dispatch-{1700000000 + i}.md", days)
            for i, days in enumerate((40, 30, 20))]

    kept = Path(A.keep_conflict(unit, b"the review wanted this\n"))

    assert kept.parent == d and kept.exists()
    left = _keepers(d, unit)
    assert len(left) == A.MAX_KEPT_PER_UNIT == 3, left
    assert kept.name in left, "the file just written is never the one pruned"
    assert aged[0].name not in left, "40 days on: the oldest mtime is what goes"
    assert {aged[1].name, aged[2].name} <= set(left), "the two newer keepers stay"
    assert "the review wanted this" in kept.read_text()


def test_keep_rejected_leaves_three_per_unit_oldest_mtime_first(tree):
    """Clause 2, the refused-doc half: the same rule over the date-named
    keepers, which is the only thing that bounds a unit whose refusals are
    months apart — the date name already deduped within a day."""
    unit = "group:workers-jobs:Dispatch"
    d = tree["state"] / A.REJECTED_DIRNAME
    aged = [_seed_keeper(d, f"group-workers-jobs-Dispatch-2026-09-{10 + i}.md", days)
            for i, days in enumerate((60, 45, 30))]
    doc = tree["arch"] / "workers-jobs.md"
    doc.write_text(doc.read_text().replace("Mining body one.", "Mining body ONE."))

    kept = Path(A.keep_rejected(unit, tree["repo"], "architecture/workers-jobs.md"))

    assert kept.parent == d and kept.exists()
    assert kept.name == f"group-workers-jobs-Dispatch-{_today()}.md", kept.name
    left = _keepers(d, unit)
    assert len(left) == A.MAX_KEPT_PER_UNIT == 3, left
    assert aged[0].name not in left, "the 60-day-old keeper is the one that went"
    assert {aged[1].name, aged[2].name} <= set(left)
    assert "Mining body ONE." in kept.read_text(), "the correction itself survives"


def test_one_module_constant_bounds_both_keepers(tree, monkeypatch):
    """Clause 2's 'one shared constant': both keepers read `MAX_KEPT_PER_UNIT`
    when they run, so tuning it moves both stores together. Two per-keeper
    numbers would leave one dir unbounded the moment somebody tuned the other."""
    monkeypatch.setattr(A, "MAX_KEPT_PER_UNIT", 1)
    unit = "doc:memory"
    for dirname in (A.CONFLICT_DIRNAME, A.REJECTED_DIRNAME):
        _seed_keeper(tree["state"] / dirname, f"doc-memory-{1234567}.md", 5)

    kept_conflict = Path(A.keep_conflict(unit, b"c\n"))
    kept_rejected = Path(A.keep_rejected(unit, tree["repo"], "architecture/memory.md"))

    assert _keepers(tree["state"] / A.CONFLICT_DIRNAME, unit) == [kept_conflict.name]
    assert _keepers(tree["state"] / A.REJECTED_DIRNAME, unit) == [kept_rejected.name]


def test_the_prune_reaches_only_that_units_keepers_in_that_dir(tree):
    """Clause 3's scoping: the deletions are bounded to the keeper directory the
    write just went into, and to names beginning `<safe unit>-`. Another unit's
    keepers, this unit's keepers in the SIBLING keeper dir, a file that is not a
    keeper, a directory named like one, and the store root all stand."""
    unit, other = "doc:memory", "doc:voice"
    cdir = tree["state"] / A.CONFLICT_DIRNAME
    rdir = tree["state"] / A.REJECTED_DIRNAME
    mine = [_seed_keeper(cdir, f"{A._safe_name(unit)}-{3000 + i}.md", 40 - 10 * i)
            for i in range(3)]
    foreign = [_seed_keeper(cdir, f"{A._safe_name(other)}-{2000 + i}.md", i + 1)
               for i in range(4)]
    siblings = [_seed_keeper(rdir, f"{A._safe_name(unit)}-{4000 + i}.md", i + 1)
                for i in range(4)]
    stranger = _seed_keeper(cdir, "unrelated-stray.md", 9)
    not_a_file = cdir / f"{A._safe_name(unit)}-a-directory-named-like-one.md"
    not_a_file.mkdir()
    root_children = {p.name for p in tree["state"].iterdir()}

    kept = Path(A.keep_conflict(unit, b"one more whole copy\n"))

    left = _keepers(cdir, unit)
    assert len(left) == A.MAX_KEPT_PER_UNIT == 3 and kept.name in left, left
    assert mine[0].name not in left, "the oldest of this unit's four was the one that went"
    assert all(p.exists() for p in foreign), "another unit's keepers in the SAME dir survive"
    assert all(p.exists() for p in siblings), \
        "this unit's keepers in the OTHER keeper dir survive: the prune is scoped to the dir it wrote"
    assert stranger.exists(), "a name not starting with the unit's safe name survives"
    assert not_a_file.is_dir(), "a directory named like a keeper is never unlinked"
    assert len(_keepers(rdir, unit)) == 4, "and the sibling dir still holds all four"
    assert cdir.is_dir() and tree["state"].is_dir(), "the keeper dir and the store root stand"
    assert {p.name for p in tree["state"].iterdir()} == root_children, \
        "no sibling store was created or removed"


def test_a_refused_unlink_leaves_the_keep_and_its_path(tree, monkeypatch):
    """Clause 3's failure arm at the writers: an `OSError` from the prune changes
    neither keeper's return value nor what is on disk — the store goes one file
    over the bound and the run still names a file that exists, exactly as
    `keep_rejected` already treats a failed WRITE.

    The refusals are injected into the CONFLICTS dir only, so the same test
    carries its own control: the rejected keeper, whose unlinks are not injected,
    does come back down to three. Were it four as well, the four in the conflicts
    dir would be evidence of no prune at all rather than of a refused one."""
    unit = "doc:memory"
    cdir = tree["state"] / A.CONFLICT_DIRNAME
    rdir = tree["state"] / A.REJECTED_DIRNAME
    for i in range(3):
        _seed_keeper(cdir, f"doc-memory-{5000 + i}.md", 30 - i)
        _seed_keeper(rdir, f"doc-memory-2026-08-{10 + i}.md", 30 - i)
    _refuse_unlinks_of([cdir], unit, monkeypatch)

    kept = Path(A.keep_conflict(unit, b"content that must survive\n"))
    assert kept.exists() and "content that must survive" in kept.read_text()
    assert len(_keepers(cdir, unit)) == 4, "one over the bound: a failed prune is best-effort"

    kept_rejected = A.keep_rejected(unit, tree["repo"], "architecture/memory.md")
    assert kept_rejected == str(rdir / f"doc-memory-{_today()}.md"), kept_rejected
    assert Path(kept_rejected).exists(), "the refused-doc keeper keeps, prune or no prune"
    left = _keepers(rdir, unit)
    assert len(left) == 3 == A.MAX_KEPT_PER_UNIT, left
    assert f"doc-memory-{_today()}.md" in left and "doc-memory-2026-08-10.md" not in left, \
        "the control pruned: so four in the conflicts dir is a refused unlink, not an absent prune"


async def test_a_refusal_is_unmoved_by_a_refused_prune(tree, monkeypatch):
    """Clause 3's other edge, end to end: a bound that refuses an edit does not
    become a different outcome because its bookkeeping failed. The refusal never
    depended on the keeper write (#3338) and it does not depend on the prune
    either — every field §6g's first test asserts is the same here."""
    doc = tree["arch"] / "workers-jobs.md"
    rdir = tree["state"] / A.REJECTED_DIRNAME
    for i in range(3):
        _seed_keeper(rdir, f"group-workers-jobs-Dispatch-2026-09-0{i + 1}.md", 50 - i)
    _refuse_unlinks_of([rdir], "group:workers-jobs:Dispatch", monkeypatch)

    out = await _run_group(tree, monkeypatch,
                           _edit(doc, "Mining body one.", "Mining body ONE."))

    reason = out["meta"]["doc_update_rejected"]
    assert "falls outside section" in reason, "the bound still refuses, with the same words"
    kept = out["meta"]["doc_update_kept"]
    assert "Mining body ONE." in Path(kept).read_text(), "and the correction still survives"
    assert out["summary"].count("doc edit rejected") == 1, "the summary is unchanged"
    assert kept in out["summary"], "and still names the file it wrote"
    assert A.load_state()["group:workers-jobs:Dispatch"]["doc_rejected"]["kept"] == kept
    assert len(_keepers(rdir, "group:workers-jobs:Dispatch")) == 4, "over the bound, and unbothered"


def test_a_refused_unit_is_offered_first_not_last():
    """A re-queued unit that sorts last by stamp age is re-offered in name and
    starved in fact: `batch: 2` takes the head of this list, and a unit whose
    last pass is four days old is the YOUNGEST row on the board — behind every
    never-reviewed row (which keys `0.0`) and behind everything older than a
    month, which is the state of the board during a pass over all 49 units."""
    units = [{"unit": f"doc:{s}", "kind": "doc", "doc": s, "name": ""}
             for s in ("a", "b", "c")]
    state = {"doc:a": {"last_reviewed_at": _iso(31)},               # overdue by a day
             "doc:b": {"last_reviewed_at": _iso(0.1),               # refused 4 days ago
                       "due_again_at": _iso(0.1), "reject_streak": 1}}
    # `doc:c` has no row at all: never reviewed, and the head of the old order.
    got = A.pending_units(units, state, now=time.time(), interval_days=30,
                          retry_spacing=21600, max_attempts=3)
    assert [u["unit"] for u in got] == ["doc:b", "doc:c", "doc:a"]


# ── 7. the tick ──────────────────────────────────────────────────────────────


class _Queue:
    def __init__(self, depth=None):
        self.rows: list[dict] = []
        self._depth = depth or {}

    def depth_by_source(self):
        return self._depth

    def enqueue(self, *, source, kind, payload, priority, dedup_key):
        self.rows.append({"source": source, "kind": kind, "payload": payload,
                          "priority": priority, "dedup_key": dedup_key})
        return len(self.rows)


def _cfg(**over):
    cfg = {"groups": ["workers-jobs:Dispatch", "workers-jobs:Mining"], "batch": 2,
           "daily_max": 4, "max_open_items": 25, "review_interval_days": 30,
           "retry_spacing_seconds": 21600, "max_attempts": 3, "priority": 62}
    cfg.update(over)
    return cfg


async def test_the_tick_enqueues_the_oldest_units_up_to_batch(tree):
    q = _Queue()
    await A.enqueue_if_due(q, _cfg())
    assert len(q.rows) == 2, "`batch` bounds what sits in the queue at once"
    assert q.rows[0]["dedup_key"] == "arch-review:doc:memory"
    assert q.rows[0]["payload"]["kind"] == "doc"
    assert all(r["priority"] == 62 for r in q.rows)


async def test_a_group_carries_its_name_in_the_dedup_key(tree):
    A.save_state({f"doc:{s}": {"last_reviewed_at": _iso(0)} for s in
                  ("memory", "voice", "workers-jobs")})
    q = _Queue()
    await A.enqueue_if_due(q, _cfg())
    keys = [r["dedup_key"] for r in q.rows]
    assert keys == ["arch-review:group:workers-jobs:Dispatch",
                    "arch-review:group:workers-jobs:Mining"]
    assert q.rows[0]["payload"]["name"] == "Dispatch"


async def test_a_full_queue_enqueues_nothing(tree):
    q = _Queue(depth={"arch-review": {"queued": 2}})
    await A.enqueue_if_due(q, _cfg())
    assert q.rows == []


async def test_backpressure_stops_the_pass_when_its_own_findings_pile_up(tree):
    """The R > 1 lesson, applied before it can happen: a pass that files faster
    than the board closes does not need better verdicts, it needs an edge cut."""
    for i in range(4):
        _write_item(tree["backlog"], 900 + i, slug="memory")
    _write_item(tree["backlog"], 950, slug="workers-jobs", name="Dispatch")
    _write_item(tree["backlog"], 951, slug="memory", status="done")
    q = _Queue()
    await A.enqueue_if_due(q, _cfg(max_open_items=5))
    assert q.rows == [], "five open items of both kinds reach the bound"
    q2 = _Queue()
    await A.enqueue_if_due(q2, _cfg(max_open_items=6))
    assert q2.rows, "a closed item does not count against it"


async def test_daily_max_bounds_the_day(tree):
    from scripts.automod import state as S
    for _ in range(4):
        S.append_event({"event": "arch_review", "unit": "doc:x"})
    q = _Queue()
    await A.enqueue_if_due(q, _cfg())
    assert q.rows == []


async def test_the_tick_pays_a_deferred_commit_first(tree):
    doc = _doc(tree)
    doc.write_text(doc.read_text().replace("Body line 1.", "Body line one."))
    A.save_state({"doc:memory": {"last_reviewed_at": _iso(1), "pending_commit": {
        "rel": "architecture/memory.md", "message": "arch-review: doc:memory — current"}}})
    await A.enqueue_if_due(_Queue(), _cfg())
    assert _git(tree["repo"], "log", "-1", "--format=%s").strip() == \
        "arch-review: doc:memory — current"
    assert "pending_commit" not in A.load_state()["doc:memory"]


async def test_only_open_review_items_for_this_unit_reach_the_prompt(tree, monkeypatch):
    _write_item(tree["backlog"], 900, slug="memory", title="Mine")
    _write_item(tree["backlog"], 901, slug="voice", title="Someone elses")
    _write_item(tree["backlog"], 902, slug="memory", status="done", title="Closed one")
    run = _turn(_block())
    monkeypatch.setattr(A, "run_prompt_in_session", run)
    await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert "#900 Mine" in run.prompt
    assert "Someone elses" not in run.prompt and "Closed one" not in run.prompt


# ── the two rails the pass found wrong in its own first self-review ──────────


async def test_a_group_may_not_delete_its_own_section_wholesale(tree, monkeypatch):
    """#913. The shrink denominator is the UNIT, not the file.

    A group's section is a fraction of a jobs doc (43 lines of 824 at #913) — so
    measuring its deletions against the whole file let it delete itself
    entirely and score 5%. The section rail does not catch it either: a hunk
    that removes the whole section is, by construction, inside the section.
    """
    doc = tree["arch"] / "workers-jobs.md"
    start, end = _section(tree)
    lines = doc.read_text().splitlines(keepends=True)
    gutted = "".join(lines[:start] + lines[end:])   # heading kept, body removed
    out = await _run_group(tree, monkeypatch, lambda: doc.write_text(gutted))
    assert "its section" in out["meta"]["doc_update_rejected"]
    assert "cap 30%" in out["meta"]["doc_update_rejected"]
    assert "Dispatch body line one." in doc.read_text(), "the section is back"


async def test_a_small_edit_inside_a_section_still_passes_the_shrink_rail(tree, monkeypatch):
    """The other side of #913: narrowing the denominator must not make an
    ordinary one-line correction unlandable."""
    doc = tree["arch"] / "workers-jobs.md"
    out = await _run_group(tree, monkeypatch,
                           _edit(doc, "Dispatch body line two.\n", ""))
    assert out["meta"]["doc_update_rejected"] == ""


def test_a_doc_units_provenance_does_not_match_its_groups_findings(tree):
    """#914. `provenance_line(slug, "")` is a strict PREFIX of every group's
    line for the same doc, and both readers matched it as a substring — so the
    doc unit saw every one of its groups' findings as its own."""
    _write_item(tree["backlog"], 900, slug="workers-jobs", name="Dispatch", title="Group find")
    _write_item(tree["backlog"], 901, slug="workers-jobs", title="Doc find")

    doc_items = [i["id"] for i in A.open_review_items("workers-jobs", "")]
    grp_items = [i["id"] for i in A.open_review_items("workers-jobs", "Dispatch")]
    assert doc_items == [901], "the doc unit sees only its own"
    assert grp_items == [900], "and the group only its own"

    assert A._filed_item_exists(900, "workers-jobs", "Dispatch")
    assert not A._filed_item_exists(900, "workers-jobs", ""), (
        "a group's item is not proof of a doc unit's claim")
    assert A._filed_item_exists(901, "workers-jobs", "")
    assert not A._filed_item_exists(901, "workers-jobs", "Dispatch")


def test_provenance_matches_a_whole_line_only(tree):
    """Prose that merely quotes the line is not a filing."""
    _write_item(tree["backlog"], 902, slug="memory",
                provenance="See also: Found reviewing architecture/memory.md in the log")
    assert not A._filed_item_exists(902, "memory")
    _write_item(tree["backlog"], 903, slug="memory")
    assert A._filed_item_exists(903, "memory")


# ── #709 / #915: what the sweep can and cannot see ──────────────────────────


def test_the_toolbox_denies_the_memory_and_fact_writers(tree):
    """#709. `DISALLOWED` subtracts from the whole chat toolbox rather than
    granting from nothing, so everything not named here is live — and the
    memory and fact surfaces were."""
    # `fact_resolve_apply` is on this list because #1326 moved the marking out
    # of `fact_resolve`; `fact_resolve` itself is a read now and stays denied
    # only because a stale name here costs nothing.
    for name in ("memory_add", "memory_remove", "memory_replace",
                 "fact_add", "fact_relate", "fact_invalidate", "fact_resolve",
                 "fact_resolve_apply"):
        assert name in A.DISALLOWED, f"{name} can write outside the one doc"
    for name in ("memory_read", "fact_get", "vault_read",
                 "vault_search", "session_recall"):
        assert name not in A.DISALLOWED, f"{name} is a reader; a review legitimately reads"


def test_denying_the_fact_writers_is_the_only_defence_not_a_second_one(tree):
    """The fact tree lives under `_pipeline/`, which is gitignored — and
    `git status` does not report ignored paths at all, with or without
    `-uall`. So `revert_strays` is structurally incapable of seeing a fact
    write: the deny list is not belt-and-braces there, it is the belt.

    Pinned as behaviour rather than stated in a comment, because the day
    someone narrows the deny list on the theory that the sweep will catch it
    is the day this matters.
    """
    repo = tree["repo"]
    (repo / ".gitignore").write_text("/_pipeline/\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ignore the pipeline")
    before = A._porcelain(repo)

    facts = repo / "_pipeline" / "vault-derived" / "facts" / "Lloyd"
    facts.mkdir(parents=True)
    (facts / "Lloyd-state.md").write_text("- Lloyd believes something new.\n")

    after = A._porcelain(repo)
    assert after == before, "an ignored path is invisible to the sweep, by design"
    assert A.revert_strays(repo, before, after) == []
    assert (facts / "Lloyd-state.md").exists(), "so nothing reverts it"


def test_the_watch_covers_the_whole_vault_not_two_directories(tree, monkeypatch):
    """#709. It was an allowlist of the two directories the prompt mentions,
    which left `lloyd/MEMORY.md`, `knowledge/` and the rest unwatched. #5168
    changed what coverage BUYS — a watched vault path is now reported and left on
    disk rather than deleted — and not what narrowing it costs: a path outside
    the watch is not merely unreverted, it is unreported, and the two
    `knowledge/youtube/` digests nothing can re-derive are what that looks like.
    So the two areas the old allowlist forgot must still reach the stray list.
    """
    vault = tree["vault"]
    (vault / "lloyd").mkdir()
    (vault / "knowledge").mkdir()

    def edits():
        (vault / "lloyd" / "MEMORY.md").write_text("- a belief the review invented\n")
        (vault / "knowledge" / "note.md").write_text("# invented\n")
        (tree["backlog"] / "900-a-real-finding.md").write_text("---\nid: 900\n---\n# filed\n")
    monkeypatch.setattr(A, "run_prompt_in_session", _turn(_block(), edits=edits))
    out = await_sync(A.execute(_item(_payload("doc:memory", "doc", "memory"))))

    assert (vault / "lloyd" / "MEMORY.md").exists(), "watched and left alone, not swept"
    assert (vault / "knowledge" / "note.md").exists(), "watched and left alone, not swept"
    assert (tree["backlog"] / "900-a-real-finding.md").exists(), "backlog/ is the job"
    watched = {s["path"] for s in out["meta"]["stray_writes"]}
    assert watched == {"lloyd/MEMORY.md", "knowledge/note.md"}


def test_the_exempt_prefix_names_what_is_skipped_not_what_is_guarded(tree):
    """A directory added to the vault next month is swept by default rather
    than silently not being."""
    assert A.VAULT_UNSWEPT_PREFIXES == ("backlog/",)
    vault = tree["vault"]
    (vault / "brand-new-area").mkdir()
    (vault / "brand-new-area" / "x.md").write_text("new\n")
    assert "brand-new-area/x.md" in A.vault_dirty(vault)
    (tree["backlog"] / "1-x.md").write_text("filed\n")
    assert not any(p.startswith("backlog/") for p in A.vault_dirty(vault))


async def test_a_rewrite_of_an_already_dirty_path_is_reported_not_reverted(tree, monkeypatch):
    """#915. A path already dirty cannot appear in `after - before` however
    much the turn rewrote it, and the vault's `autonomy/*.md` files are dirty
    on nearly every run because the scheduler rewrites one each time.

    Reported, never reverted: somebody else is mid-edit on that path, and
    restoring it would destroy their uncommitted work to undo ours.
    """
    task = tree["vault"] / "autonomy" / "39-nightly.md"
    task.write_text("---\nstatus: up_next\n---\n# scheduled\n")   # dirty BEFORE the turn
    human = tree["repo"] / "README.md"
    human.write_text("a human is mid-edit\n")

    def edits():
        task.write_text("---\nstatus: paused\n---\n# the review edited this\n")
    monkeypatch.setattr(A, "run_prompt_in_session", _turn(_block(updated="no"), edits=edits))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))

    reported = {s["path"]: s["action"] for s in out["meta"]["stray_writes"]}
    assert "autonomy/39-nightly.md" in reported
    assert "already dirty" in reported["autonomy/39-nightly.md"]
    assert "the review edited this" in task.read_text(), "not reverted"
    assert human.read_text() == "a human is mid-edit\n", "and untouched paths are silent"
    assert "README.md" not in reported


async def test_an_untouched_dirty_path_is_not_reported(tree, monkeypatch):
    """The vault is never clean. Reporting every pre-existing dirty path would
    make the field noise and nobody would read it."""
    (tree["vault"] / "autonomy" / "39-nightly.md").write_text("---\nstatus: up_next\n---\n")
    (tree["repo"] / "README.md").write_text("mid-edit\n")
    monkeypatch.setattr(A, "run_prompt_in_session", _turn(_block(updated="no")))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["meta"]["stray_writes"] == []


def test_fingerprints_skips_what_it_cannot_read(tree):
    fp = A.fingerprints(tree["repo"], ["README.md", "does-not-exist.md", "../escape.md"])
    assert set(fp) == {"README.md"}


# ── 9. #1462: the turn edits a scratch checkout; only a commit reaches live ───
#
# Until 2026-09-25 the review turn edited `~/lloyd` in place: a half-rewritten
# doc sat live for the whole turn (21 edits, uncommitted 20+ minutes on
# `workers-jobs.md` on 09-24), a backend death stranded it, and a human who
# opened the doc mid-turn had their edits committed under `arch-review:`.


async def test_live_is_clean_for_the_whole_turn_and_the_doc_lands_by_commit(tree, monkeypatch):
    """Acceptance 1: the stand-in edits the doc; while the turn runs, live
    shows nothing, and the edit reaches live only as the commit."""
    run = _turn(_block(), edits=_edit(_doc(tree), "Body line 1.", "Body line one."))
    monkeypatch.setattr(A, "run_prompt_in_session", run)
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))

    assert run.worktree is not None and run.worktree != tree["repo"]
    assert str(run.worktree).startswith(str(tree["state"] / A.WORKTREE_DIRNAME)), (
        "under the automod state dir, never ~/lloyd-work where autocode counts rounds")
    assert run.live_status_during_turn == "", "nothing attributable to the review on live"
    assert f"Production itself is {tree['repo']}" in run.prompt
    assert "(this is PRODUCTION" not in run.prompt
    assert out["meta"]["commit"], out["meta"]
    assert "Body line one." in _doc(tree).read_text()
    assert _git(tree["repo"], "status", "--porcelain") == ""
    assert _git(tree["repo"], "show", "--name-only", "--format=", "HEAD").split() == \
        ["architecture/memory.md"]


async def test_the_checkout_is_removed_after_every_ending(tree, monkeypatch):
    """Success, a drain and a timeout all leave no checkout and no registration."""
    for turn in (_turn(_block()),
                 _turn("", raises=DrainActive("landing")),
                 _turn("", raises=TurnTimeout("exceeded"))):
        monkeypatch.setattr(A, "run_prompt_in_session", turn)
        await A.execute(_item(_payload("doc:memory", "doc", "memory")))
        assert turn.worktree is not None
        assert not turn.worktree.exists(), turn.worktree
        assert str(turn.worktree) not in _git(tree["repo"], "worktree", "list")
        assert not A._ACTIVE_WORKTREES


async def test_a_doc_changed_on_live_during_the_turn_is_not_overwritten(tree, monkeypatch):
    """Acceptance 2: a human (or a landing) edits the doc on live between the
    review's base and its commit. The review is refused as a conflict, live
    keeps the human's text, and the reviewed content is kept for reading."""
    doc = _doc(tree)

    def human():
        doc.write_text(doc.read_text().replace("Body line 5.", "A human's line."))
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(), edits=_edit(doc, "Body line 1.", "Body line one."),
                              live_edits=human))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))

    text = doc.read_text()
    assert "A human's line." in text and "Body line one." not in text, "not overwritten"
    assert out["meta"]["commit"] == ""
    assert "changed since the review's base" in out["meta"]["commit_conflict"]
    assert "Body line one." in Path(out["meta"]["conflict_kept"]).read_text()
    ev = _arch_events(tree)[0]
    assert ev["commit_conflict"] and ev["base_blob"]
    assert A.load_state()["doc:memory"]["commit_conflict"]
    assert "pending_commit" not in A.load_state()["doc:memory"]
    reported = {s["path"]: s["action"] for s in out["meta"]["stray_writes"]}
    assert "architecture/memory.md" in reported, "the live change is named, not reverted"
    assert "not reverted" in reported["architecture/memory.md"]


async def test_a_doc_committed_on_live_during_the_turn_is_a_conflict_too(tree, monkeypatch):
    """A landing that commits the doc moves HEAD's blob, with a clean tree."""
    doc = _doc(tree)

    def landing():
        doc.write_text(doc.read_text() + "\nLanded by a round.\n")
        _git(tree["repo"], "commit", "-qam", "a round touched the doc")
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(), edits=_edit(doc, "Body line 1.", "Body line one."),
                              live_edits=landing))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["meta"]["commit_conflict"]
    assert _git(tree["repo"], "log", "-1", "--format=%s").strip() == "a round touched the doc"
    assert "Body line one." not in doc.read_text()


async def test_live_head_moving_elsewhere_does_not_block_the_commit(tree, monkeypatch):
    """Only the doc's blob matters: a commit to another file during the turn
    (a nightly, a landing) is built on, not refused."""
    def nightly():
        (tree["repo"] / "README.md").write_text("nightly wrote this\n")
        _git(tree["repo"], "commit", "-qam", "nightly")
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(), edits=_edit(_doc(tree), "Body line 1.", "Body line one."),
                              live_edits=nightly))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert out["meta"]["commit"] and not out["meta"]["commit_conflict"]
    assert _git(tree["repo"], "log", "-2", "--format=%s").split("\n")[:2] == \
        ["arch-review: doc:memory — current", "nightly"]
    assert (tree["repo"] / "README.md").read_text() == "nightly wrote this\n"


def test_a_staged_change_to_the_live_doc_is_a_conflict(tree):
    """`git commit -- <doc>` commits the working tree whatever the index holds,
    so a human's staged edit would be swept into the review's commit by a
    HEAD-only check."""
    doc = _doc(tree)
    base = _git(tree["repo"], "rev-parse", "HEAD:architecture/memory.md").strip()
    original = doc.read_text()
    doc.write_text(original + "staged by a human\n")
    _git(tree["repo"], "add", "architecture/memory.md")
    doc.write_text(original)
    outcome, detail = A.commit_reviewed(tree["repo"], "architecture/memory.md",
                                        b"reviewed\n", base, "arch-review: x")
    assert outcome == "conflict" and "index" in detail, detail


def test_commit_reviewed_touches_nothing_else_and_noops_on_equal_content(tree):
    (tree["repo"] / "README.md").write_text("a human is mid-edit\n")
    rel = "architecture/memory.md"
    base = _git(tree["repo"], "rev-parse", f"HEAD:{rel}").strip()
    content = (tree["repo"] / rel).read_bytes().replace(b"Body line 2.", b"Body line two.")
    outcome, sha = A.commit_reviewed(tree["repo"], rel, content, base, "arch-review: t")
    assert outcome == "committed" and sha
    assert _git(tree["repo"], "show", "--name-only", "--format=", "HEAD").split() == [rel]
    assert (tree["repo"] / "README.md").read_text() == "a human is mid-edit\n"
    again = A.commit_reviewed(tree["repo"], rel, content, base, "arch-review: t")
    assert again[0] == "noop", again


async def test_a_deferred_commit_whose_doc_moved_is_a_conflict_on_the_next_tick(
        tree, monkeypatch):
    """Acceptance 3's other half: the stored content is committed on a later
    tick only while the live doc still holds the base blob."""
    from scripts.automod import state as S
    doc = _doc(tree)
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(), edits=_edit(doc, "Body line 1.", "Body line one.")))
    with S.Lock(owner="a round"):
        await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert _git(tree["repo"], "status", "--porcelain") == ""
    doc.write_text(doc.read_text() + "\nA human got there first.\n")
    _git(tree["repo"], "commit", "-qam", "human edit")

    state = A.load_state()
    done = A.commit_pending(state, tree["repo"])
    A.save_state(state)
    assert done and done[0]["conflict"], done
    assert "A human got there first." in doc.read_text()
    assert "Body line one." not in doc.read_text()
    assert _git(tree["repo"], "log", "-1", "--format=%s").strip() == "human edit"
    row = A.load_state()["doc:memory"]
    assert "pending_commit" not in row and row["commit_conflict"]


async def test_a_timed_out_turns_half_edit_is_never_committed(tree, monkeypatch):
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn("", edits=_edit(_doc(tree), "Body line 1.", "half an edit"),
                              raises=TurnTimeout("exceeded 3540s")))
    before = _git(tree["repo"], "rev-parse", "HEAD")
    await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert _git(tree["repo"], "rev-parse", "HEAD") == before
    assert "half an edit" not in _doc(tree).read_text()


async def test_a_stale_checkout_is_swept_by_the_tick_and_a_live_one_is_not(tree):
    """A backend killed mid-turn leaves its checkout behind; the next tick
    removes it. A checkout an `execute` in this process holds is left alone."""
    stale, _, err = A.cut_worktree(tree["repo"], "doc:memory")
    assert stale is not None, err
    held, _, err = A.cut_worktree(tree["repo"], "doc:voice")
    assert held is not None, err
    A._ACTIVE_WORKTREES.discard(str(stale))          # what a restart does to the set
    try:
        await A.enqueue_if_due(_Queue(), _cfg())
        assert not stale.exists()
        assert str(stale) not in _git(tree["repo"], "worktree", "list")
        assert held.exists(), "an in-flight review keeps its checkout"
    finally:
        A.remove_worktree(tree["repo"], held)
    assert len(_git(tree["repo"], "worktree", "list").splitlines()) == 1


def test_the_docstring_no_longer_says_every_review_edits_production():
    assert "Every review edits production" not in (A.__doc__ or "")
    assert "scratch checkout" in (A.__doc__ or "")


#: The module's own text, for the prose pins below. `inspect.getsource` rather than
#: a fixture tree because these assert about THIS checkout's module — the sentence
#: they refuse is false because of what git records here, and a fixture's copy of
#: the file would be a copy of the claim rather than the claim.
_MODULE_SRC = inspect.getsource(A)


def _module_prose() -> str:
    """Module docstring plus every comment and docstring, continuations unwrapped
    and whitespace folded to single spaces, so a sentence is matched as the sentence
    it is and not as whichever fragment its author happened to break the line at.
    BOTH wrap styles have to be unwrapped and only one of them is obvious: a `#:`
    comment breaks on a real newline, which `str.split()` sees, while a prompt
    literal breaks on a backslash continuation, which leaves a bare `\\` standing
    between the two halves. #4056's first attempt banned a sentence that the module
    writes only in the second style, and the ban passed over it; the node below
    carries the witness that keeps this true."""
    return " ".join(_MODULE_SRC.replace("\\\n", " ").split())


def _retirement_spans() -> dict[str, str]:
    """The two prose spans that explain the `.archive` filter — the `#:` comment
    above `EXCLUDED_DIRS` and `doc_slugs.__doc__` — each folded to one line and
    returned under its own name, so a node that checks them checks each on ITS text
    and a fix cannot satisfy one by leaving the other's claim standing (#4056's
    class). The `#:` markers are stripped before folding because they are
    line-wrapping: a check that saw `#: rglob` as one word would fail on a re-wrap
    of correct prose."""
    comment = ("#:" + _MODULE_SRC.split("#: Reviewed docs are the top-level ones only.")
               [1].split("EXCLUDED_DIRS = ")[0])
    return {
        "the EXCLUDED_DIRS comment": " ".join(
            " ".join(c.replace("#:", " ").split()) for c in comment.splitlines()),
        "the doc_slugs docstring": " ".join((A.doc_slugs.__doc__ or "").split()),
    }


def _archive_absent_in_this_checkout() -> None:
    """The fact the prose below has to match: nothing under `architecture/.archive/`
    is tracked in HEAD, and the directory is not on disk."""
    assert _git(A.repo_root(), "ls-tree", "--name-only", "HEAD",
                "architecture/.archive/").strip() == "", (
        "the archive is tracked in HEAD again, so the wording this node pins is "
        "back to being true — rewrite the node along with the prose, not the prose "
        "back to the old sentence")
    assert not (A.repo_root() / "architecture" / ".archive").exists()


def test_the_module_never_claims_the_archive_is_still_tracked():
    """Clauses 1 and 4: `f80c9d00` untracked the five retired copies, so "five are
    still tracked" has been false in this checkout for a month — and a false reason
    on a working rail is how the rail gets deleted by the next reader who checks it.
    The module also stops repeating the curation-era counts (22 docs, 17 retired,
    "three of the 22"), because a remembered number is read as current long after it
    stopped being one: the glob is the authority and `ARCH_DOC_SURFACE` pins it."""
    _archive_absent_in_this_checkout()
    prose = _module_prose()
    assert "still tracked" not in prose, "the false sentence is back"
    for stale in ("22 top-level docs", "17 retired", "of the 22"):
        assert stale not in prose, stale
    # The authority, not a bare absence of numbers: a docstring that states a
    # corpus size has to say where it came from.
    assert "ARCH_DOC_SURFACE" in prose and \
        "tests/test_architecture_coverage_doc_claims.py" in prose, (
        "nothing in the module names the authority for a corpus count, so the next "
        "author restores a remembered number")
    assert A.EXCLUDED_DIRS == (".archive",), "the filter is what the prose is about"


def test_the_archive_comment_states_the_future_rglob_reason_not_a_fake_one():
    """Clauses 2 and 3: the reason that survives is the recursive glob, and the
    comment and `doc_slugs` have to say all three true parts of it — the directory
    is absent and untracked **here**, `.gitignore`'s rule is what lets it come back,
    and a `rglob` would then offer a retired doc. Naming `.gitignore` is the load-
    bearing part: it is why the rail is not dead code in a tree that has none."""
    # Both spans, not one, and each on its own text — see `_retirement_spans()`.
    for name, span in _retirement_spans().items():
        assert span, f"{name} is empty"
        for must in ("absent", "f80c9d00", "/architecture/.archive/", ".gitignore",
                     "rglob"):
            assert must in span, f"{name} does not say {must!r}: {span[:200]}"
        assert "still tracked" not in span, f"{name} re-arms the false sentence"

    # The rule those spans name is in force, not merely named. Nothing else in the
    # suite reads `.gitignore` for it — `git grep -n "architecture/\\.archive" tests/`
    # lands on fixture paths and on quotations of the doc's own sentence, never on the
    # rule — so the surviving reason could rot the other way than this item found: not
    # "the docs are still tracked" but "the directory can never come back". Ask git,
    # which is the only reader of the rule that matters.
    probe = subprocess.run(
        ["git", "-C", str(A.repo_root()), "check-ignore", "-v", "--no-index",
         "architecture/.archive/probe.md"],
        capture_output=True, text=True)
    assert probe.returncode == 0, (
        "the comment's whole justification is that `.gitignore` lets the directory be "
        f"recreated, and git says it does not: {probe.stdout!r} {probe.stderr!r}")
    assert "/architecture/.archive/" in probe.stdout, probe.stdout
    # Control in the other direction: a doc that must be offered is not ignored. A
    # probe reading (rule, exit 0) with a matcher that answered "ignored" to anything
    # would satisfy the assert above; this is what makes it the rule being tested and
    # not the probe.
    control = subprocess.run(
        ["git", "-C", str(A.repo_root()), "check-ignore", "-v", "--no-index",
         "architecture/arch-review.md"],
        capture_output=True, text=True)
    assert control.returncode == 1, (
        "git reports a tracked architecture doc as ignored, so the probe above was not "
        f"answering this question: {control.stdout!r}")


# ── 9a2. #4056: the bound's prose about itself must not outlive the code ─────

#: The sentences this module may never say again (#4056). A tuple, so the loop and
#: the failure message read one list; matched against the folded module text, which
#: is what `_module_prose()` guarantees about the wrapping. Why each one died is the
#: ban node's own docstring, not a comment beside the constant.
_BANNED_BOUND_PROSE = (
    "seven groups",
    "throw the edit away",
    "the whole doc edit is thrown away",
    "throws the entire correction pass away",
)

#: A group count written into prose, however it is spelled. The count is the rot:
#: the rail's severity was argued from "seven", so a reader weighing whether the
#: section bound may be relaxed is handed a roster that stopped matching
#: `groups:` six weeks before they read it. `tests/test_autonomy_jobs_doc_claims.py`
#: derives the set from the doc's own headings through `find_section`/`heading_key`,
#: so prose has no business restating it — and no test here types the number either.
_TYPED_GROUP_COUNT = re.compile(
    r"\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
    r"fourteen|fifteen|\d+)\s+groups\b", re.IGNORECASE)


def test_the_module_never_claims_a_bound_throws_the_work_away_or_counts_the_groups():
    """Clause 4: the ban lives in ONE node, reading the module's own text through
    `_module_prose()` — `inspect.getsource`, so docstrings, `#:` comments and the
    prompt string literals are all in scope, and no count of the corpus or the
    roster is restated in prose. Three sentences about the doc bound fell behind
    the code and stayed there a month because nothing read them back, and the dates
    are the point: `f80c9d00` (2026-09-11) wrote all three; `c4547c74` (#2806,
    2026-10-16) named an eighth `autonomy-jobs:` unit in `groups:` — Ingest,
    Distil, Build the graph, Canonicalize, Queue the work, Bound entropy, Measure,
    Watch the machinery — which made `seven groups` false; `b377bea5` (#3338,
    2026-10-25) added `keep_rejected`, which keeps a bound-refused doc in the state
    dir and re-queues the unit on the shortened rest, which made every `thrown
    away` claim false, because what a bound refuses is the COMMIT. A false reason
    on a working rail is what makes the next reader weigh relaxing it (#2605's
    class), and it is why `test_the_module_never_claims_the_archive_is_still_tracked`
    next door holds the same kind of ban.

    The fold is part of the claim, not an implementation detail: this module writes
    its prompt literals with backslash continuations, so a ban that folded only
    real newlines passed over #4056's own example sentence — `the bound throws the
    entire correction \\` + newline + `pass away` — while reporting success. The
    two asserts marked WRAP CONTROL are what make that shape fail loudly here
    instead of silently."""
    prose = _module_prose()
    # WRAP CONTROL 1: the wrapped shape exists in the module at all, so control 2
    # is testing a live hazard and not a phrase nobody ever wrapped. (Deliberately
    # not "no backslash survives the fold": the module's regex literals are full of
    # legitimate escapes, and an instrument that fires on those is unread noise.)
    assert "\\\n" in _MODULE_SRC, (
        "nothing in this module is written across a continuation any more, so the "
        "witness below proves nothing — replace it with a phrase that is wrapped")
    # WRAP CONTROL 2: the witness is a live sentence this module writes ACROSS a
    # continuation (`... refuses the commit while your \\` then `filed items
    # survive ...`), so it is only findable because the unwrapping works — the
    # exact shape the ban has to survive.
    assert "a broken bound refuses the commit while your filed items survive" in prose, (
        "the fold no longer joins a prompt literal written across backslash "
        "continuations, so this ban could be dodged by re-wrapping the sentence")
    for banned in _BANNED_BOUND_PROSE:
        assert banned not in prose, (
            f"the module claims {banned!r} again. `keep_rejected` has kept every "
            "bound-refused doc in the state dir since #3338, and the group roster "
            "is derived from the doc's own headings by "
            "tests/test_autonomy_jobs_doc_claims.py, not from a remembered count")
    m = _TYPED_GROUP_COUNT.search(prose)
    assert m is None, (
        f"the module types a group count ({m.group(0)!r}) into prose again: "
        "`c4547c74` (#2806) made 'seven groups' false the day it named an eighth "
        "`autonomy-jobs:` unit and nothing noticed for a month")


def test_check_doc_bound_s_own_prose_names_the_keeper_and_not_a_count():
    """Clauses 1 and 2, read out of the function's live `__doc__` rather than a
    re-typed copy of it: the summary line has to say what a non-empty `reason`
    actually takes (the commit) and who keeps the work (`keep_rejected`), and the
    section rail has to be argued from the shared file rather than from a number
    of groups."""
    raw = A.check_doc_bound.__doc__ or ""
    # Scope the next three asserts to the summary paragraph by name, not by an
    # index that silently widens: `split("\n\n")[0]` becomes the WHOLE docstring
    # the day somebody deletes the blank line, and a body that merely mentions a
    # keeper would then satisfy a claim about the first line.
    head, sep, rest = raw.partition("\n\n")
    assert sep and rest.strip(), (
        "the docstring has no summary paragraph separated from its body, so a "
        f"summary assert here cannot be told from a body assert: {raw[:120]!r}")
    summary = " ".join(head.split())
    assert "keep_rejected" in summary, (
        f"the summary line does not name what keeps the edit: {summary!r}")
    assert "commit" in summary and "refus" in summary, (
        f"a non-empty `reason` refuses the commit, not the work: {summary!r}")
    assert "state dir" in summary, (
        f"and it has to say where the content goes instead: {summary!r}")
    body = " ".join(raw.split())
    assert ("the groups of one jobs doc share a file and must not re-open each "
            "other's text") in body, (
        "clause 1: the section rail is argued from the file the groups share")
    assert "tests/test_autonomy_jobs_doc_claims.py" in body, (
        "clause 1: and it names the pass that derives the group set, which is why "
        "no count belongs here")
    # The count that IS accurate stays: the function implements four rails (delta
    # cap, shrink cap, front-matter destruction, out-of-section hunk), and a
    # sweep that deleted this one would leave the paragraph with no shape at all.
    assert "Four bounds" in body, "the four rails are not a group count"


@pytest.mark.parametrize("shape", ["doc", "group"])
def test_every_prompt_shape_says_the_commit_is_refused_and_the_content_kept(tree, shape):
    """Clause 3: the two places the false claim reached a *model* — step 4's bound
    sentence, handed to every unit, and `_FM_RULE_GROUP`'s front-matter bullet,
    handed to every group. Both are built through `build_prompt`, the same call
    `execute` makes, so editing the docstring while leaving the shipped prompt
    lying cannot pass, and the bound's own interpolated terms have to survive the
    rewrite or the prompt stops describing the rail it is enforcing."""
    unit = "workers-jobs" if shape == "group" else "memory"
    p = _joined(_prompt_for(tree, unit, shape,
                            **({"name": "Dispatch"} if shape == "group" else {})))
    assert "a broken bound refuses the commit" in p, (
        "step 4 must say what the bound refuses, and it is the commit")
    assert "kept in the state dir" in p, (
        "and what becomes of the correction instead")
    assert "your filed items survive" in p, "the filing half of the sentence stands"
    assert "400 changed lines" in p, "`{max_delta_lines}` is still interpolated"
    assert "Stay well inside it." in p, "and the bound still asks for margin"
    if shape == "group":
        assert "any hunk outside your section" in p, "`{section_bound_hint}` for a group"
        assert "your section is lines" in p, "`{shrink_bound}` still quotes the base"
        assert "the bound refuses the whole commit" in p, (
            "_FM_RULE_GROUP says the same thing the rail does")
        assert "falls outside your lines" in p, (
            "#1686's bullet still names the consequence, or the instruction comes back")
    for banned in _BANNED_BOUND_PROSE:
        assert banned not in p, f"the shipped prompt still claims {banned!r}"


# ── 9b. the turn's OWN live writes are reverted, off its change ledger ───────

#: The session id the stand-in turn reports (see `_turn`).
_TURN_SID = "20260911_archrevi_ab12"


def _ledger_write(path: Path, content: str, *, session: str = _TURN_SID,
                  turn: str = "turn-1") -> None:
    """Write `path` the way the aggregator's Edit/Write does: through the
    per-turn change ledger, pre-image first, post-image hash after."""
    import os
    from agent_mcp import _change_ledger as CL
    real = os.path.realpath(path)
    pre = path.read_bytes() if path.exists() else None
    scope = (session, turn)
    entry = CL.begin(scope, real=real, path=str(path),
                     op="create" if pre is None else "edit")
    CL.snapshot_pre(scope, entry, pre)
    path.write_text(content)
    CL.commit(scope, entry, CL.sha256_file(real))


async def test_a_turns_own_ledgered_write_to_live_is_reverted(tree, monkeypatch):
    """Rail 1 kept whole: the turn writes into ~/lloyd by absolute path through
    Edit/Write, the ledger names it, and it is put back — edited file restored,
    created file removed — while the doc still lands by commit."""
    readme = tree["repo"] / "README.md"
    created = tree["repo"] / "model_made_this.py"

    def model_writes_live():
        _ledger_write(readme, "the model rewrote production\n")
        _ledger_write(created, "x = 1\n", turn="turn-2")
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(), edits=_edit(_doc(tree), "Body line 1.", "Body line one."),
                              live_edits=model_writes_live))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))

    assert readme.read_text() == "hello\n", "restored from the ledger's pre-image"
    assert not created.exists(), "a create is reverted by removing it"
    acts = {s["path"]: s["action"] for s in out["meta"]["stray_writes"]}
    assert acts["README.md"] == "reverted via change ledger (restored)", acts
    assert acts["model_made_this.py"] == "reverted via change ledger (deleted)", acts
    assert out["meta"]["commit"], "the doc still lands by commit"
    assert _git(tree["repo"], "status", "--porcelain") == ""


async def test_a_human_live_edit_outside_the_ledger_is_reported_not_reverted(
        tree, monkeypatch):
    readme = tree["repo"] / "README.md"
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(updated="no"),
                              live_edits=lambda: readme.write_text("a human typed this\n")))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert readme.read_text() == "a human typed this\n"
    acts = {s["path"]: s["action"] for s in out["meta"]["stray_writes"]}
    assert acts == {"README.md": "reported (changed on live during the turn; not reverted)"}


async def test_a_ledgered_write_that_moved_since_is_refused_and_reported(tree, monkeypatch):
    """The turn wrote README; a human wrote it again before the turn ended.
    The ledger refuses (the sha moved) and the human's text survives."""
    readme = tree["repo"] / "README.md"

    def turn_then_human():
        _ledger_write(readme, "the model rewrote production\n")
        readme.write_text("a human wrote after the turn\n")
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(updated="no"), live_edits=turn_then_human))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert readme.read_text() == "a human wrote after the turn\n", "never forced"
    acts = {s["path"]: s["action"] for s in out["meta"]["stray_writes"]}
    assert acts["README.md"].startswith("refused by change ledger: file changed since"), acts
    assert len([s for s in out["meta"]["stray_writes"] if s["path"] == "README.md"]) == 1


async def test_ledger_entries_of_another_session_or_the_checkout_are_left_alone(
        tree, monkeypatch):
    """Only this review's session is read, and its checkout edits are the
    review's work, not strays to revert."""
    readme = tree["repo"] / "README.md"
    run = _turn(_block(updated="no"),
                live_edits=lambda: _ledger_write(readme, "someone else's chat\n",
                                                 session="20260911_120000_chat"))
    monkeypatch.setattr(A, "run_prompt_in_session", run)
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert readme.read_text() == "someone else's chat\n"
    acts = {s["path"]: s["action"] for s in out["meta"]["stray_writes"]}
    assert "not reverted" in acts["README.md"]

    # A ledger entry under the checkout itself is skipped.
    wt = tree["state"] / "fake-checkout"
    wt.mkdir()
    (wt / "doc.md").write_text("pre\n")
    _ledger_write(wt / "doc.md", "post\n", turn="turn-9")
    assert A.revert_live_ledger_writes(_TURN_SID, tree["repo"], wt) == []
    assert (wt / "doc.md").read_text() == "post\n"


# ── #2604 clause 4: a commit on live is invisible to `git status`, so HEAD is ──
# ──    read directly at the end of the turn and named in the event             ──

def _commit_on_live(tree, rel: str, content: str):
    """A callback that does what the prompt forbids and the lane now blocks: edit
    the doc on production and `git commit` it there.

    The commit is the point. `execute` baselines live with
    `git status --porcelain --untracked-files=all` before the turn and again after
    it, and reports `after_live - before_live`; a commit folds the working-tree
    change into HEAD and leaves the tree clean, so the set difference is empty and
    the sweep reports nothing. `revert_live_ledger_writes` cannot see it either: it
    walks `agent_mcp/_change_ledger`, which only `Edit`/`Write` write to. The two
    baselines that rail 1 leans on are both blind here, which is what this node
    measures — the only witness left is HEAD itself.
    """
    import subprocess

    def go():
        live = tree["repo"]
        (live / rel).parent.mkdir(parents=True, exist_ok=True)
        (live / rel).write_text(content)
        subprocess.run(["git", "-C", str(live), "add", rel],
                       capture_output=True, check=True)
        r = subprocess.run(["git", "-C", str(live), "commit", "-q", "-m",
                            "arch-review: rogue commit"], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    return go


@pytest.mark.asyncio
async def test_a_turn_that_commits_on_live_is_reported_although_the_tree_is_clean(
        tree, monkeypatch):
    """Clause 4, and the acceptance check's second half: the source says so.

    Both ends of the entry are read from outside the run. `base` before
    `execute` is asked anything, `to` by a `rev-parse` after it returns — a
    `from` compared against the event's own `base` field would only be checking
    that one run copied one variable twice, which holds whatever the source
    measured. And the run's two ordinary report channels are asserted empty
    first: a commit folds the working-tree change into HEAD, so a clean tree and
    an empty `stray_writes` are the thing this node is about, and if either ever
    came back non-empty the entry would be decoration rather than the only
    witness."""
    import subprocess

    rel = "architecture/session-lifecycle.md"
    base_head = subprocess.run(["git", "-C", str(tree["repo"]), "rev-parse",
                                "HEAD"], capture_output=True, text=True,
                               check=True).stdout.strip()

    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(), live_edits=_commit_on_live(
                            tree, rel, "---\ntype: note\n---\n\n# Rewritten on live\n")))
    res = await A.execute(_item(_payload("doc:memory", "doc", "memory")))

    clean = subprocess.run(["git", "-C", str(tree["repo"]), "status", "--porcelain",
                            "--untracked-files=all"], capture_output=True,
                           text=True, check=True).stdout.strip()
    assert clean == "", (
        "the tree is dirty, so the ordinary sweep can see this write and the "
        "node is no longer about a commit that hides itself: " + clean)
    assert res["meta"]["stray_writes"] == [], res["meta"]["stray_writes"]

    moved = res["meta"].get("live_head_moved")
    assert moved, ("live HEAD moved during the turn and the event says nothing — "
                   "the porcelain baselines came out clean, as they must for a "
                   "commit, so this key is the only record that it happened")
    assert set(moved) == {"from", "to"}, moved
    assert moved["from"] == base_head, (
        "the entry does not name the HEAD that stood before the turn ran")
    head = subprocess.run(["git", "-C", str(tree["repo"]), "rev-parse", "HEAD"],
                          capture_output=True, text=True,
                          check=True).stdout.strip()
    assert moved["to"] == head, (
        "the entry does not name the HEAD the turn left behind")
    assert moved["from"] != moved["to"], moved
    assert res["meta"]["commit"] != head, (
        "the source's own commit sha was blamed for the move")


@pytest.mark.asyncio
async def test_the_sources_own_commit_is_not_reported_as_a_moved_head(tree, monkeypatch):
    """The other half of the clause: the key is a report, not an alarm.

    One ordinary green run commits the doc onto live, which moves HEAD by exactly
    one commit. If that read as a stray move, the entry would fire on every
    successful review and be switched off within a week — so `committed` is passed
    in, and the only sha it forgives is the one this run created.
    """
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(), edits=_edit(_doc(tree), "Body line 1.",
                                                    "Body line one.")))
    res = await A.execute(_item(_payload("doc:memory", "doc", "memory")))
    assert res["meta"]["commit"], "the fixture run did not commit, so it proves nothing"
    assert res["meta"]["live_head_moved"] == {}, res["meta"]["live_head_moved"]


# ── #4148: a retirement is a deletion ────────────────────────────────────────


def test_the_retirement_prompt_files_a_deletion_and_never_names_the_archive(tree):
    """Clause 1: the one retirement route this job puts in front of a turn ends in a
    deletion, not in a directory. `architecture/.archive/` is absent from this checkout
    and holds nothing tracked, and `.gitignore`'s `/architecture/.archive/` rule is
    precisely what lets it come back as an IGNORED path — which is the pair that made
    "move it into `.archive/`" a dead end wearing a destination's clothes: bytes there
    are outside every git ref and inside `git clean -fdx`'s reach. The prompt is the
    surface a turn actually reads, so the route has to die here and not only in the doc
    (`tests/test_architecture_coverage_doc_claims.py` pins the doc half)."""
    p = _prompt_for(tree, "memory", "doc")
    assert A.RETIREMENT_TITLE.replace("<slug>", "memory") in p, (
        "the prompt no longer tells the turn to file a retirement under the title "
        "`RETIREMENT_TITLE` carries, so that constant and the doc's quotation of it "
        "are claims about a prompt that no longer exists")
    assert ".archive/" not in p, (
        "the prompt again names a retirement destination — a directory this checkout "
        "does not have and git is told to ignore")
    assert "retire architecture/" not in p, "the old 'retire … → .archive/' title is back"
    assert "leave the doc exactly where it is" in p, (
        "the bullet now says 'delete' without saying whose commit does it: this turn "
        "may not write to git at all (#2604), so a retirement it is told to name has "
        "to be one it is told to leave alone")


def test_the_retirement_spans_call_a_retirement_a_deletion():
    """Clause 2: the two spans that explain the `.archive` filter keep the five tokens
    `test_the_archive_comment_states_the_future_rglob_reason_not_a_fake_one` pins, and
    now also say what a retirement IS. The comment used to open that
    "`architecture/.archive/` is where a retired doc goes" — present tense, in a
    checkout with no such directory — and a reader who believes that is a reader who
    moves a doc there instead of deleting it, which is the route #4148 exists to close.
    What is true, and what both spans now say, is that a retirement is a deletion whose
    archive is git history and that the filter guards a directory `.gitignore` lets
    come back — which is why the guard and its five tokens stay standing."""
    for name, span in _retirement_spans().items():
        for must in ("deletion", "git history", "recreated"):
            assert must in span, f"{name} does not say {must!r}: {span[:200]}"
    assert A.EXCLUDED_DIRS == (".archive",), (
        "the filter is what these spans are about. Retirement being a deletion does "
        "not retire it: `.gitignore` still lets a stray copy of that name exist, and a "
        "future `rglob` would offer it")


def test_the_title_the_prompt_emits_and_the_title_the_doc_quotes_are_one_string(tree):
    """Clause 4: the prompt and `architecture/arch-review.md` §3 are read by two
    different actors — the review turn, and whoever picks the filed item up — and the
    retirement has one name only while both print the same one. Before #4148 they did
    not: the module emitted `retire architecture/{slug}.md → .archive/` while the doc
    quoted "retire `architecture/<slug>.md` → `.archive/`", so the two already differed
    by the backticks before anyone edited either. `RETIREMENT_TITLE` is now the single
    source, so this node reads the module through the prompt that renders it AND reads
    the doc as text, and asks that both carry that one string."""
    doc = " ".join((Path(__file__).resolve().parent.parent / "architecture" /
                    "arch-review.md").read_text(encoding="utf-8").split())
    title = " ".join(A.RETIREMENT_TITLE.split())
    assert title in doc, (
        "architecture/arch-review.md §3 no longer quotes the title the module emits; "
        f"the module's is {title!r}")
    assert "→ .archive/" not in doc, "§3 quotes the old '→ .archive/' title again"
    p = _prompt_for(tree, "memory", "doc")
    assert A.RETIREMENT_TITLE.replace("<slug>", "memory") in p, (
        "the rendered prompt is not the constant with the slug filled in, so the doc "
        "quotes a string no turn is ever shown")


# ── 23. #5168: a unit may only undo the vault paths ITS OWN LEDGER NAMES ─────
#
# Three untracked research notes appeared in the vault during three arch-review
# units on 2026-12-13 and `revert_strays` unlinked all three at unit end —
# `stray_writes` rows with `"action":"unlink"` in
# `~/.local/state/lloyd-automod/promotions.jsonl`, each 0.6-1.4 s before the sync
# client's `Deleting remote file` for the same name. The same rows carry a
# `git checkout --` of `skills/intelligence-pipeline/SKILL.md`, a tracked vault
# file the unit also did not write. The four nodes below are the four clauses:
# an untracked vault path survives and is booked `reported…`, a tracked one is
# not checked out, the unit's own ledgered vault write IS still reverted, and
# every changed vault path is still booked and counted, because a report nobody
# reads is not a rail.

#: One string, shared with the module, so a re-wording that drops the marker is
#: caught rather than re-pinned by a literal copied into two places.
_REPORTED = A.REPORTED_VAULT_STRAY


async def test_an_untracked_vault_note_the_unit_did_not_write_survives(tree,
                                                                       monkeypatch):
    """Clause 1, and the exact loss the item files: a research note another writer
    settled mid-turn, untracked, appearing in `after - before` at unit end.

    On the base commit this is where `p.unlink()` ran and the row read `unlink`,
    which is git-traceless — `git log --all --diff-filter=D` returns 0 rows for
    `knowledge/research/` against 36 vault-wide, so the disappearance leaves no
    history at all. Now the file is on disk and the row's action begins
    `reported`, which is the only trace a git-traceless loss can have.
    """
    note = tree["vault"] / "knowledge" / "research" / "2026-12-13-a-lost-note.md"
    note.parent.mkdir(parents=True)

    def another_writer_settles_a_note():
        note.write_text("# unicode case folding versus naive lowercasing\n" * 40)
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(updated="no"), edits=another_writer_settles_a_note))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))

    assert note.is_file(), "the note is left on disk, not unlinked"
    assert len(note.read_bytes()) > 100, "and its content is the writer's, untouched"
    rows = {s["path"]: s["action"] for s in out["meta"]["stray_writes"]}
    assert rows == {"knowledge/research/2026-12-13-a-lost-note.md": _REPORTED}
    assert rows["knowledge/research/2026-12-13-a-lost-note.md"].startswith("reported")
    assert "unlink" not in str(out["meta"]["stray_writes"])


async def test_a_tracked_vault_file_the_unit_did_not_write_is_not_checked_out(
        tree, monkeypatch):
    """Clause 2. Tonight's second damage mode: the `doc:backlog` unit's row set
    booked `{"path":"skills/intelligence-pipeline/SKILL.md","action":"checkout"}`
    — an unrelated writer's uncommitted edit to a tracked vault file, reverted
    out from under it by a unit that never touched the path. It is the same
    path-diff, the tracked arm, and it is invisible in the client log as a
    re-upload 24 ms before the research deletion it also caused.
    """
    victim = tree["vault"] / "skills" / "intelligence-pipeline" / "SKILL.md"
    victim.parent.mkdir(parents=True)
    victim.write_text("---\nname: intelligence-pipeline\n---\n# as committed\n")
    _git(tree["vault"], "add", "-A")
    _git(tree["vault"], "commit", "-qm", "seed the skill file")
    assert _git(tree["vault"], "status", "--porcelain", "-uall").strip() == ""

    def another_writer_edits_it():
        victim.write_text("---\nname: intelligence-pipeline\n---\n# their edit\n")
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(updated="no"), edits=another_writer_edits_it))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))

    assert victim.read_text().endswith("# their edit\n"), (
        "the other writer's uncommitted bytes are still there; `git checkout --` "
        "would have put the committed blob back")
    rows = {s["path"]: s["action"] for s in out["meta"]["stray_writes"]}
    assert rows == {"skills/intelligence-pipeline/SKILL.md": _REPORTED}
    assert "checkout" not in str(out["meta"]["stray_writes"])
    assert "during the turn" in rows["skills/intelligence-pipeline/SKILL.md"], (
        "the row has to say when it changed, or a reader cannot tell it from a "
        "path that was dirty before the unit opened")


async def test_the_units_own_ledgered_vault_write_is_reverted_and_its_neighbours_are_not(
        tree, monkeypatch):
    """Clause 3. The exemption is scoped to the WRITER, not to a directory: a
    review session that really does `Edit` a vault file still has it put back,
    off the pre-image its own change ledger holds, while an untracked file in the
    same directory that no ledger entry names is left where it is.

    Without this half the fix would be 'the vault is never cleaned', which is
    defence against the wrong thing — the unit's own mess is the one thing it is
    allowed to clean up, and the ledger is what tells the two apart.
    """
    tracked = tree["vault"] / "skills" / "alpha.md"
    tracked.write_text("# committed alpha\n")
    _git(tree["vault"], "add", "-A")
    _git(tree["vault"], "commit", "-qm", "seed alpha")
    created = tree["vault"] / "skills" / "beta.md"
    neighbour = tree["vault"] / "skills" / "gamma.md"

    def the_unit_writes_two_vault_files():
        _ledger_write(tracked, "# alpha rewritten by the review\n")
        _ledger_write(created, "# beta created by the review\n", turn="turn-2")

    def another_writer_writes_a_third():
        neighbour.write_text("# gamma, somebody else's note\n")
    monkeypatch.setattr(A, "run_prompt_in_session",
                        _turn(_block(updated="no"), edits=the_unit_writes_two_vault_files,
                              live_edits=another_writer_writes_a_third))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))

    assert tracked.read_text() == "# committed alpha\n", "the unit's own edit is undone"
    assert not created.exists(), "and so is the file it created"
    assert neighbour.read_text() == "# gamma, somebody else's note\n", (
        "the neighbour with no ledger entry is not")
    rows = {s["path"]: s["action"] for s in out["meta"]["stray_writes"]}
    assert rows == {
        "skills/alpha.md": "reverted via change ledger (restored)",
        "skills/beta.md": "reverted via change ledger (deleted)",
        "skills/gamma.md": _REPORTED,
    }, rows
    assert all(not a.startswith("unlink") and "checkout" not in a
               for a in rows.values()), rows


async def test_every_vault_path_that_changed_during_the_unit_is_booked_and_counted(
        tree, monkeypatch):
    """Clause 4. Report-only is only a rail if the report is read, so a path the
    sweep now leaves alone must still reach `stray_writes` on the event AND the
    completion line's `N stray write(s)` — the two places the 2026-12-13 writer
    was finally named from (3 ledger rows, 3 `stray write(s)` lines in
    server.err at 17:22:13 / 19:21:51 / 21:16:39 PST).

    Two paths, one per arm, because the tracked arm used to be booked `checkout`
    and the untracked one `unlink`: if either silently dropped out of the count,
    'reported' would mean invisible and the next loss would have no witness.
    """
    note = tree["vault"] / "knowledge" / "research" / "2026-12-13-counted.md"
    note.parent.mkdir(parents=True)
    tracked = tree["vault"] / "skills" / "delta.md"
    tracked.write_text("# committed delta\n")
    _git(tree["vault"], "add", "-A")
    _git(tree["vault"], "commit", "-qm", "seed delta")

    def edits():
        _edit(_doc(tree), "Body line 1.", "Body line one.")()
        note.write_text("# a note another writer settled mid-turn\n")
        tracked.write_text("# delta, edited by somebody else\n")
    monkeypatch.setattr(A, "run_prompt_in_session", _turn(_block(), edits=edits))
    out = await A.execute(_item(_payload("doc:memory", "doc", "memory")))

    assert "doc committed" in out["summary"], (
        "the unit's own doc edit landed, so the count below is the completion line "
        "of a review that finished and committed, not the one a rejected edit or a "
        f"no-op doc diff produces: {out['summary']}")
    rows = {s["path"]: s["action"] for s in out["meta"]["stray_writes"]}
    assert set(rows) == {"knowledge/research/2026-12-13-counted.md", "skills/delta.md"}
    assert all(a == _REPORTED for a in rows.values()), rows
    assert {s["path"] for s in _arch_events(tree)[0]["stray_writes"]} == set(rows), (
        "the promotions ledger row and the completion record are the same set")
    assert len(rows) == 2
    assert "2 stray write(s)" in out["summary"], out["summary"]
